"""Forms' media endpoints for browsers, by hand on Django with the contract of
`pkg_media.integrations.fastapi` (which needs FastAPI):

- `POST media/resolve`, `GET media/<id>`: `create_media_router(...,
  thumbnails=False)` over `AccessGate` and `media.access.can_access`, on the
  gRPC client (`build_client`).
- `POST uploads`, `POST uploads/<id>/grant`, `POST uploads/<id>/attach`:
  `create_upload_router` with `media.profiles.UPLOAD_PROFILES`, the
  `UploadRecord` store and `claim_upload`.
- `POST media/status`: `create_status_router` over `StatusGate`, admitting
  what `can_edit` allows (the upload edit rule) or the caller's own uploads
  (`estate:AD-21`).

Bodies are camelCase JSON; errors are `{"detail": ...}`. Every failure talking
to media is 502 with a generic detail, so an expired service credential is not
mistaken for the caller's own 401. Served by the web role only (app/urls.py).
"""
from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional
from uuid import UUID

import httpx
from asgiref.sync import async_to_sync
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from pkg_auth.authorization import MissingPermission
from pkg_auth.integrations.django.auth_context_middleware import (
    ON_BEHALF_OF_HEADER,
    AuthContextMiddleware,
)
from pkg_media import (
    AccessGate,
    GrantScope,
    MediaLibraryError,
    NotFoundError,
    ResolveStatus,
    StatusGate,
    StatusRequestError,
    UploadProfile,
    UploadRejected,
    claim_upload,
    parse_status_request,
)
from pkg_media.service_uploads import UploadRecord as Record
from pydantic import BaseModel, Field
from pydantic import ValidationError as BodyError

from app.permissions import PERMISSION_MAP, Permission, get_permission_for_kind, holds
from app.platform import ensure_in_org
from media.access import Viewer, can_access, viewer_for
from media.client import build_client
from media.embedding import MEDIA_LINK_CACHE
from media.models import DjangoUploadStore
from media.profiles import FORMS_ANSWER_FILE, FORMS_ITEM_IMAGE, UPLOAD_PROFILES
from survey_collections.models import SurveyCollection
from surveys.models import AnswerSchemaOption, Question, Section, Survey
from user_surveys.models import UserAnswer, UserQuestion

logger = logging.getLogger(__name__)

# Same limit as media's POST /delivery/assets/resolve.
MAX_RESOLVE_IDS = 100

_REJECTED_STATUS = {UploadRejected.MIME_TYPE: 415, UploadRejected.TOO_LARGE: 413}
_ATTACH_REJECTED_STATUS = {
    UploadRejected.UNKNOWN_SESSION: 404,
    UploadRejected.CONTEXT_MISMATCH: 403,
    UploadRejected.PROFILE_MISMATCH: 409,
    UploadRejected.ALREADY_ATTACHED: 409,
}

store = DjangoUploadStore()


class ResolveRequest(BaseModel):
    asset_ids: List[UUID] = Field(..., alias="assetIds", min_length=1, max_length=MAX_RESOLVE_IDS)

    model_config = {"populate_by_name": True}


class StartUploadRequest(BaseModel):
    mime_type: str = Field(..., alias="mimeType", min_length=1, max_length=255)
    size_bytes: int = Field(..., alias="sizeBytes", ge=0)
    filename: Optional[str] = Field(None, max_length=255)
    profile: Optional[str] = Field(None, max_length=255)
    context: Dict[str, Any] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}


class AttachUploadRequest(BaseModel):
    asset_id: UUID = Field(..., alias="assetId")
    profile: Optional[str] = Field(None, max_length=255)

    model_config = {"populate_by_name": True}


class _Failed(Exception):
    def __init__(self, status: int, detail: Any, **extra: Any):
        self.response = JsonResponse({"detail": detail, **extra}, status=status)


# ── Shared pieces ───────────────────────────────────────────────────────

_gate_lock = threading.Lock()
_gate: Optional[AccessGate] = None
_gate_client: Any = None


def _get_gate() -> AccessGate:
    """One gate (and link cache) per process, rebuilt if the client changes."""
    global _gate, _gate_client
    client = build_client()
    if client is None:
        raise _Failed(503, "Media library is not configured")
    with _gate_lock:
        if _gate is None or _gate_client is not client:
            # resolve_denied=False: an id can_access refuses never reaches
            # media, so no other service's asset is resolved with forms' token.
            _gate = AccessGate(client, can_access, cache=MEDIA_LINK_CACHE, hide_missing=True, resolve_denied=False)
            _gate_client = client
        return _gate


def _client():
    client = build_client()
    if client is None:
        raise _Failed(503, "Media library is not configured")
    return client


def _viewer(request: HttpRequest) -> Optional[Viewer]:
    return viewer_for(request)


def _signed_in(request: HttpRequest) -> Viewer:
    viewer = _viewer(request)
    if viewer is None:
        raise _Failed(401, "Authentication required")
    return viewer


def _body(request: HttpRequest, model: type[BaseModel]) -> Any:
    try:
        raw = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise _Failed(422, "Body is not valid JSON")
    try:
        return model.model_validate(raw)
    except BodyError as exc:
        raise _Failed(422, json.loads(exc.json(include_url=False)))


@contextmanager
def _media_errors() -> Iterator[None]:
    try:
        yield
    except (MediaLibraryError, httpx.HTTPError) as exc:
        logger.warning("Media library request failed: %s: %s", type(exc).__name__, exc)
        raise _Failed(502, "Media library request failed") from exc


def _endpoint(method: str):
    def wrap(view):
        def handler(request: HttpRequest, *args, **kwargs):
            if request.method != method:
                return JsonResponse({"detail": "Method Not Allowed"}, status=405, headers={"Allow": method})
            try:
                return view(request, *args, **kwargs)
            except _Failed as failed:
                return failed.response

        return csrf_exempt(handler)

    return wrap


# ── Resolve ─────────────────────────────────────────────────────────────


@_endpoint("POST")
def resolve_assets(request: HttpRequest) -> JsonResponse:
    payload = _body(request, ResolveRequest)
    viewer = _viewer(request)
    gate = _get_gate()
    with _media_errors():
        results = gate.resolve(viewer, payload.asset_ids)
    return JsonResponse(AccessGate.to_payload(results))


@_endpoint("GET")
def get_asset(request: HttpRequest, asset_id: UUID) -> JsonResponse:
    viewer = _viewer(request)
    gate = _get_gate()
    with _media_errors():
        result = gate.resolve_one(viewer, asset_id)

    if result.status == ResolveStatus.OK and result.asset is not None:
        return JsonResponse(result.asset.model_dump(mode="json", by_alias=True))
    if result.status == ResolveStatus.NOT_FOUND:
        return JsonResponse({"detail": f"Asset {asset_id} not found"}, status=404)
    if result.status == ResolveStatus.FORBIDDEN:
        status, detail = 403, result.error or AccessGate.DENIED_ERROR
    else:
        status, detail = 502, result.error or "Could not resolve the asset's link"
    return JsonResponse({"detail": detail, "thumbnailUrl": result.thumbnail_url}, status=status)


# ── Uploads ─────────────────────────────────────────────────────────────


def may_answer_with_file(user_id: str, context: Dict[str, Any]) -> bool:
    """A respondent's answer file: `context` names a file question
    (`questionId`) of the caller's own attempt (`userSurveyId`) that is not
    submitted yet. No organization is needed."""
    try:
        return UserQuestion.objects.filter(
            pk=int(context.get("questionId")),
            type=UserQuestion.TYPE_FILE,
            user_survey_id=int(context.get("userSurveyId")),
            user_survey__user_id=user_id,
            user_survey__submitted_at__isnull=True,
        ).exists()
    except (TypeError, ValueError):
        return False


_CREATE_KEYS = tuple(actions["create"].value for actions in PERMISSION_MAP.values()) + (
    Permission.COLLECTION_CREATE.value,
)


def _require_survey_editor(survey: Survey, auth_ctx: Any) -> None:
    """Raise unless `auth_ctx` may edit the live `survey`: it is of the
    caller's organization (or the platform's) and the caller holds its kind's
    update permission."""
    ensure_in_org(survey, auth_ctx)
    auth_ctx.require(get_permission_for_kind(survey.survey_type, "update").value)


def _require_collection_editor(collection: SurveyCollection, auth_ctx: Any) -> None:
    """Raise unless `auth_ctx` may edit the live `collection`: it is of the
    caller's organization (or the platform's) and the caller holds
    `collections:update`."""
    ensure_in_org(collection, auth_ctx)
    auth_ctx.require(Permission.COLLECTION_UPDATE.value)


def _passes(check, row: Any, auth_ctx: Any) -> bool:
    try:
        check(row, auth_ctx)
    except (TypeError, ValueError, PermissionError, MissingPermission):
        return False
    return True


def _may_edit(viewer: Viewer, context: Dict[str, Any], profile: UploadProfile) -> bool:
    """Forms' rule for starting (and attaching) an upload: an answer file
    goes by `may_answer_with_file`; anything else needs a member of an
    organization; for a survey named in `context["surveyId"]`, one of that
    organization holding the survey kind's update permission; for a
    collection (`collectionId`), one of its organization holding
    `collections:update`. Item images belong to a survey, so they need
    `surveyId`. With neither id, the artwork is for a row not created yet, so
    the caller must hold some forms create key: a context alone is not staff,
    since every user is a roleless member (`estate:AD-29`)."""
    if profile.name == FORMS_ANSWER_FILE.name:
        return may_answer_with_file(viewer.user_id, context)
    auth_ctx = viewer.auth_context
    if auth_ctx is None:
        return False
    survey_id = context.get("surveyId")
    collection_id = context.get("collectionId")
    if profile.name == FORMS_ITEM_IMAGE.name and survey_id is None:
        return False
    try:
        if survey_id is None and collection_id is None:
            if not any(holds(auth_ctx, key) for key in _CREATE_KEYS):
                raise PermissionError("Upload needs a forms create permission")
        if survey_id is not None:
            survey = Survey.objects.filter(pk=int(survey_id), deleted_at__isnull=True).first()
            if survey is None:
                return False
            _require_survey_editor(survey, auth_ctx)
        if collection_id is not None:
            collection = SurveyCollection.objects.filter(pk=int(collection_id), deleted_at__isnull=True).first()
            if collection is None:
                return False
            _require_collection_editor(collection, auth_ctx)
    except (TypeError, ValueError, PermissionError, MissingPermission) as exc:
        logger.info("Upload refused for %s: %s: %s", viewer.user_id, type(exc).__name__, exc)
        return False
    return True


def _profile_named(name: Optional[str]) -> UploadProfile:
    if name is None:
        raise _Failed(422, "profile is required")
    profile = UPLOAD_PROFILES.get(name)
    if profile is None:
        raise _Failed(422, f"Unknown upload profile {name!r}")
    return profile


def _abort_quietly(client: Any, session_id: Any) -> None:
    try:
        client.uploads.abort(session_id)
    except Exception as exc:
        logger.warning("Could not abort upload session %s: %s", session_id, exc)


@_endpoint("POST")
def start_upload(request: HttpRequest) -> JsonResponse:
    viewer = _signed_in(request)
    payload = _body(request, StartUploadRequest)
    profile = _profile_named(payload.profile)
    try:
        profile.validate_file(payload.mime_type, payload.size_bytes)
    except UploadRejected as exc:
        raise _Failed(_REJECTED_STATUS.get(exc.reason, 422), str(exc), reason=exc.reason)
    if not _may_edit(viewer, payload.context, profile):
        raise _Failed(403, "Not allowed")

    client = _client()
    with _media_errors():
        opened = client.uploads.open_session(
            mime_type=payload.mime_type,
            profile=profile,
            original_filename=payload.filename,
            expected_size_bytes=payload.size_bytes,
            subject=viewer.user_id,
            validate=False,
        )
    session = opened.session
    try:
        store.save(Record(
            session_id=session.id,
            owner=viewer.user_id,
            profile=profile.name,
            context=dict(payload.context),
        ))
    except Exception:
        _abort_quietly(client, session.id)
        raise
    return JsonResponse(
        {
            "sessionId": str(session.id),
            **opened.grant.to_payload(),
            "partSizeBytes": session.part_size_bytes,
        },
        status=201,
    )


def _own_record(viewer: Viewer, session_id: UUID) -> Record:
    record = store.get(session_id)
    if record is None or record.owner != viewer.user_id:
        raise _Failed(404, f"Upload session {session_id} not found")
    return record


@_endpoint("POST")
def refresh_grant(request: HttpRequest, session_id: UUID) -> JsonResponse:
    viewer = _signed_in(request)
    record = _own_record(viewer, session_id)
    if record.attached_asset_id is not None:
        raise _Failed(409, "Upload session is already attached")
    client = _client()
    with _media_errors():
        grant = client.grants.issue([GrantScope.UPLOAD], session_ids=[session_id], subject=viewer.user_id)
    return JsonResponse({"sessionId": str(session_id), **grant.to_payload()})


@_endpoint("POST")
def attach_upload(request: HttpRequest, session_id: UUID) -> JsonResponse:
    """Claim a finalized upload so its asset id may be written to a forms
    row (`media.claims`). The GraphQL mutation then takes the id."""
    viewer = _signed_in(request)
    payload = _body(request, AttachUploadRequest)
    record = _own_record(viewer, session_id)
    profile = UPLOAD_PROFILES.get(payload.profile or record.profile)
    if profile is None:
        raise _Failed(422, f"Unknown upload profile {payload.profile!r}")
    client = _client()
    with _media_errors():
        try:
            with transaction.atomic():
                claimed = claim_upload(
                    client, store, session_id, payload.asset_id,
                    owner=viewer.user_id,
                    profile=profile,
                    check_record=lambda r: _may_edit(viewer, r.context, profile),
                )
        except UploadRejected as exc:
            raise _Failed(_ATTACH_REJECTED_STATUS.get(exc.reason, 422), str(exc), reason=exc.reason)
        except NotFoundError:
            raise _Failed(404, "Upload session or asset not found")
    return JsonResponse({"sessionId": str(session_id), "assetId": str(claimed.asset.id)})


# ── Processing status ───────────────────────────────────────────────────

_NO_STORE = {"Cache-Control": "no-store"}


def _editable_survey_assets(candidates: List[str], auth_ctx: Any) -> set[str]:
    """Ids among `candidates` held by a live survey (artwork) or a live
    section, question or option of one, that `auth_ctx` may edit. A legacy
    question has no `survey_id` and belongs through its section."""
    held: Dict[int, set[str]] = {}

    def hold(survey_id: Optional[int], asset_id: Optional[str]) -> None:
        if survey_id is not None and asset_id:
            held.setdefault(survey_id, set()).add(asset_id)

    for pk, thumb, cover in Survey.objects.filter(
        Q(thumb_id__in=candidates) | Q(cover_id__in=candidates), deleted_at__isnull=True,
    ).values_list("pk", "thumb_id", "cover_id"):
        hold(pk, thumb)
        hold(pk, cover)
    for survey_id, asset_id in Section.objects.filter(cover_asset_id__in=candidates).values_list(
        "survey_id", "cover_asset_id"
    ):
        hold(survey_id, asset_id)
    for survey_id, section_survey_id, asset_id in Question.objects.filter(
        cover_asset_id__in=candidates
    ).values_list("survey_id", "section__survey_id", "cover_asset_id"):
        hold(survey_id if survey_id is not None else section_survey_id, asset_id)
    for survey_id, asset_id in AnswerSchemaOption.objects.filter(image_asset_id__in=candidates).values_list(
        "survey_id", "image_asset_id"
    ):
        hold(survey_id, asset_id)
    if not held:
        return set()

    editable: set[str] = set()
    for survey in Survey.objects.filter(pk__in=held, deleted_at__isnull=True):
        if _passes(_require_survey_editor, survey, auth_ctx):
            editable |= held[survey.pk]
    return editable


def _editable_collection_assets(candidates: List[str], auth_ctx: Any) -> set[str]:
    """Ids among `candidates` that are the artwork of a live collection
    `auth_ctx` may edit."""
    editable: set[str] = set()
    for collection in SurveyCollection.objects.filter(
        Q(thumb_id__in=candidates) | Q(cover_id__in=candidates), deleted_at__isnull=True,
    ):
        if _passes(_require_collection_editor, collection, auth_ctx):
            editable.update(a for a in (collection.thumb_id, collection.cover_id) if a)
    return editable


def _own_answer_files(candidates: List[str], viewer: Viewer) -> set[str]:
    """Ids among `candidates` held by an answer the viewer may still answer
    with a file (`may_answer_with_file`): their own unsubmitted attempt."""
    rows = UserAnswer.objects.filter(
        file_asset_id__in=candidates, user_survey__user_id=viewer.user_id,
    ).values_list(
        "file_asset_id", "user_survey_id", "question_id"
    )
    return {
        asset_id
        for asset_id, user_survey_id, question_id in rows
        if may_answer_with_file(viewer.user_id, {"userSurveyId": user_survey_id, "questionId": question_id})
    }


def can_edit(viewer: Viewer, asset_ids: List[UUID]) -> set[str]:
    """The ids in `asset_ids` held by a forms record `viewer` may edit, by
    the rule `_may_edit` applies to uploads, lower-cased: survey, section,
    question and option artwork for the survey kind's `update` in its
    organization, collection artwork for `collections:update` in its
    organization, and an answer file of the caller's own unsubmitted attempt.
    Learner snapshot copies are never editable."""
    wanted = {str(a).lower() for a in asset_ids}
    if not wanted:
        return set()
    # The columns are strings written by clients; match either case.
    candidates = sorted(wanted | {a.upper() for a in wanted})

    found = _own_answer_files(candidates, viewer)
    auth_ctx = viewer.auth_context
    if auth_ctx is not None:
        found |= _editable_survey_assets(candidates, auth_ctx)
        found |= _editable_collection_assets(candidates, auth_ctx)
    return {a.lower() for a in found} & wanted


def _session_owner(viewer: Viewer) -> str:
    # What `start_upload` stores as the record's owner.
    return viewer.user_id


def _status_answer(body: Dict[str, Any], status: int = 200) -> JsonResponse:
    # Per user, so never cached.
    return JsonResponse(body, status=status, headers=_NO_STORE)


async def _delegation_accepted(request: HttpRequest) -> HttpResponse:
    return HttpResponse(status=204)


def _on_behalf_of_refusal(request: HttpRequest) -> Optional[JsonResponse]:
    """pkg_auth's own answer to a request carrying `X-On-Behalf-Of`, or None
    when there is no such header or pkg_auth lets it through. Decided by
    running pkg_auth's Django `AuthContextMiddleware` on the request, which
    refuses the header whatever its value (`auth:AD-1`); the value is never
    read here (`estate:AD-27`)."""
    if request.headers.get(ON_BEHALF_OF_HEADER) is None:
        return None
    answer = async_to_sync(AuthContextMiddleware(_delegation_accepted))(request)
    if answer.status_code == 204:
        return None
    return _status_answer(json.loads(answer.content), answer.status_code)


@_endpoint("POST")
def asset_status(request: HttpRequest) -> JsonResponse:
    """`create_status_router`'s contract: each id's overall processing state,
    `forbidden` unless `can_edit` admits it or it is the caller's own upload.
    Without `X-On-Behalf-Of`, never 401 or 403: a missing or stale token is
    anonymous. A request carrying that header is pkg_auth's to decide
    (`estate:AD-21`): its refusal is answered unchanged, status and `detail`
    (today 403 "X-On-Behalf-Of is not accepted here"), never as the token's
    own subject or as anonymous."""
    refusal = _on_behalf_of_refusal(request)
    if refusal is not None:
        return refusal
    try:
        ids = parse_status_request(request.body)
    except StatusRequestError as exc:
        return _status_answer({"detail": str(exc)}, 400)
    client = build_client()
    if client is None:
        logger.warning("Media library request failed: the media library is not configured")
        return _status_answer({"detail": "Media library request failed"}, 502)
    gate = StatusGate(client, can_edit, store=store, get_owner=_session_owner)
    try:
        items = gate.status(_viewer(request), ids)
    except MediaLibraryError as exc:
        logger.warning("Media library request failed: %s: %s", type(exc).__name__, exc)
        return _status_answer({"detail": "Media library request failed"}, 502)
    return _status_answer(StatusGate.to_payload(items))
