"""`POST media/status`: `create_status_router`'s contract (`estate:AD-21`),
served on Django over `StatusGate` with forms' upload edit rule.

Views are called through `RequestFactory`; `request.identity` and
`request.auth_context` stand in for pkg_auth's middleware, except in the
stale-token test, which runs the real identity middleware.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from django.test import RequestFactory
from django.urls import resolve
from pkg_media import BatchResolveResult, MediaLibraryError, NotFoundError
from pkg_media.service_uploads import UploadRecord as Record

from app.permissions import Permission
from media import views
from media.tests.test_views import ORG, OTHER_ORG, _AuthContext
from survey_collections.models import SurveyCollection
from surveys.models import Survey

EDITOR = (Permission.SURVEY_READ, Permission.SURVEY_UPDATE)


def _asset(asset_id: uuid.UUID, status: str, session_id: uuid.UUID | None = None) -> dict:
    return {
        "id": str(asset_id), "kind": "image", "originalFilename": "a.png", "mimeType": "image/png",
        "sizeBytes": 10, "hashSha256": "0" * 64, "status": status, "visibility": "restricted",
        "createdAt": "2026-11-29T00:00:00Z",
        "uploadSessionId": str(session_id) if session_id else None,
    }


class FakeMedia:
    """`assets.resolve` / `assets.get`, as the gRPC client the gate reads with."""

    tenant_id = None

    def __init__(self):
        self.assets_by_id: dict[uuid.UUID, dict] = {}
        self.resolved: list[list[uuid.UUID]] = []
        self.fail: Exception | None = None
        self.assets = SimpleNamespace(resolve=self._resolve, get=self._get)

    def add(self, asset_id, status="processing", session_id=None):
        self.assets_by_id[asset_id] = _asset(asset_id, status, session_id)
        return asset_id

    def _resolve(self, asset_ids):
        if self.fail is not None:
            raise self.fail
        self.resolved.append(list(asset_ids))
        return [
            BatchResolveResult.model_validate(
                {"assetId": str(a), "status": "ok", "asset": self.assets_by_id[a]}
                if a in self.assets_by_id else {"assetId": str(a), "status": "not_found"}
            )
            for a in asset_ids
        ]

    def _get(self, asset_id):
        raise NotFoundError("gone")


@pytest.fixture
def media(monkeypatch):
    fake = FakeMedia()
    monkeypatch.setattr(views, "build_client", lambda: fake)
    return fake


rf = RequestFactory()


def _post(body=None, *, user=None, auth=None, raw=None, **headers):
    data = raw if raw is not None else json.dumps(body)
    request = rf.post("/", data=data, content_type="application/json", **headers)
    request.identity = SimpleNamespace(subject_str=user) if user else None
    request.auth_context = auth
    return views.asset_status(request)


def _statuses(ids, **kwargs):
    response = _post({"assetIds": [str(a) for a in ids]}, **kwargs)
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    return [item["status"] for item in json.loads(response.content)["items"]]


# ── route ───────────────────────────────────────────────────────────────


def test_the_route_is_served_beside_the_media_router():
    assert resolve("/api/v1/forms/media/status").func is views.asset_status


def test_status_is_post_only(media):
    request = rf.get("/")
    assert views.asset_status(request).status_code == 405


# ── answer files ────────────────────────────────────────────────────────


@pytest.fixture
def attempt(survey, question, user):
    from surveys.models import Question
    from user_surveys.services import enroll_user_in_assessment

    Question.all_objects.filter(pk=question.pk).update(type=Question.QUESTION_TYPE_FILE)
    Survey.objects.filter(pk=survey.pk).update(status=Survey.STATUS_PUBLISHED)
    user_survey, _ = enroll_user_in_assessment(user, survey.id)
    return user_survey


@pytest.fixture
def answer_file(attempt, user):
    from user_surveys.models import UserAnswer, UserQuestion

    snapshot_q = UserQuestion.objects.get(user_survey=attempt, type=UserQuestion.TYPE_FILE)
    asset = uuid.uuid4()
    UserAnswer.objects.update_or_create(
        user_survey=attempt, question=snapshot_q, defaults={"user": user, "file_asset_id": str(asset)},
    )
    return asset


def test_a_respondent_reads_their_saved_answer_file(media, answer_file, user):
    media.add(answer_file, "processing")

    assert _statuses([answer_file], user=user.pk) == ["processing"]


def test_an_answer_file_of_a_submitted_attempt_is_forbidden(media, answer_file, attempt, user):
    media.add(answer_file, "ready")
    type(attempt).objects.filter(pk=attempt.pk).update(submitted_at=datetime.now(timezone.utc))

    assert _statuses([answer_file], user=user.pk) == ["forbidden"]


def test_the_uploader_of_a_submitted_answer_file_still_reads_it_through_their_session(
    media, answer_file, attempt, user, user2,
):
    """`estate:AD-21` admits the caller's own upload session whatever the
    attempt's state; the submitted rule above binds the answer row only."""
    session = uuid.uuid4()
    views.store.save(Record(session_id=session, owner=user.pk, profile="forms-answer-file", context={}))
    media.add(answer_file, "ready", session)
    type(attempt).objects.filter(pk=attempt.pk).update(submitted_at=datetime.now(timezone.utc))

    assert _statuses([answer_file], user=user.pk) == ["ready"]
    assert _statuses([answer_file], user=user2.pk) == ["forbidden"]


def test_another_users_answer_file_is_forbidden(media, answer_file, user2):
    media.add(answer_file, "ready")

    assert _statuses([answer_file], user=user2.pk, auth=_AuthContext(ORG, *EDITOR)) == ["forbidden"]


# ── own uploads ─────────────────────────────────────────────────────────


def test_the_callers_own_unattached_upload_shows_its_real_state(media, user, user2):
    session = uuid.uuid4()
    views.store.save(Record(session_id=session, owner=user.pk, profile="forms-thumb", context={}))
    asset = media.add(uuid.uuid4(), "ready", session)

    assert _statuses([asset], user=user.pk) == ["ready"]
    assert _statuses([asset], user=user2.pk) == ["forbidden"]


# ── survey and collection editors ───────────────────────────────────────


@pytest.fixture
def survey_assets(survey, section, question, options):
    from surveys.models import Question, Section

    thumb, survey_cover, cover, option_image, legacy_cover = (uuid.uuid4() for _ in range(5))
    Survey.objects.filter(pk=survey.pk).update(thumb_id=str(thumb), cover_id=str(survey_cover))
    # Stored upper-case: clients write the columns.
    Section.objects.filter(pk=section.pk).update(cover_asset_id=str(cover).upper())
    type(options[0]).objects.filter(pk=options[0].pk).update(image_asset_id=str(option_image))
    # A legacy question belongs through its section (`forms:AD-23`).
    Question.all_objects.filter(pk=question.pk).update(survey=None, cover_asset_id=str(legacy_cover))
    return [thumb, survey_cover, cover, option_image, legacy_cover]


def test_a_survey_editor_reads_the_surveys_artwork(media, survey_assets, user):
    for asset in survey_assets:
        media.add(asset, "failed")

    assert _statuses(survey_assets, user=user.pk, auth=_AuthContext(ORG, *EDITOR)) == ["failed"] * len(survey_assets)


@pytest.mark.parametrize("auth", [
    None,
    _AuthContext(ORG, Permission.SURVEY_READ),
    _AuthContext(OTHER_ORG, *EDITOR),
])
def test_a_non_editor_is_forbidden(media, survey_assets, user, auth):
    for asset in survey_assets:
        media.add(asset, "ready")

    assert _statuses(survey_assets, user=user.pk, auth=auth) == ["forbidden"] * len(survey_assets)


def test_a_deleted_surveys_artwork_is_forbidden(media, survey_assets, survey, user):
    for asset in survey_assets:
        media.add(asset, "ready")
    Survey.objects.filter(pk=survey.pk).update(deleted_at=datetime.now(timezone.utc))

    assert _statuses(survey_assets, user=user.pk, auth=_AuthContext(ORG, *EDITOR)) == ["forbidden"] * len(survey_assets)


@pytest.fixture
def collection_art():
    thumb, cover = uuid.uuid4(), uuid.uuid4()
    SurveyCollection.objects.create(organization_id=ORG, thumb_id=str(thumb), cover_id=str(cover).upper())
    return [thumb, cover]


@pytest.mark.parametrize("auth,expected", [
    (_AuthContext(ORG, Permission.COLLECTION_UPDATE), "ready"),
    (_AuthContext(ORG, *EDITOR), "forbidden"),
    (_AuthContext(OTHER_ORG, Permission.COLLECTION_UPDATE), "forbidden"),
])
def test_collection_artwork_needs_collections_update_in_its_org(media, collection_art, user, auth, expected):
    for asset in collection_art:
        media.add(asset, "ready")

    assert _statuses(collection_art, user=user.pk, auth=auth) == [expected] * 2


def test_a_deleted_collections_artwork_is_forbidden(media, collection_art, user):
    for asset in collection_art:
        media.add(asset, "ready")
    SurveyCollection.objects.update(deleted_at=datetime.now(timezone.utc))

    assert _statuses(collection_art, user=user.pk, auth=_AuthContext(ORG, Permission.COLLECTION_UPDATE)) == [
        "forbidden"
    ] * 2


# ── answer shape ────────────────────────────────────────────────────────


def test_items_follow_request_order_and_echo_each_id_as_sent(media, survey_assets, user):
    thumb = survey_assets[0]
    media.add(thumb, "ready")
    missing = survey_assets[1]
    sent = [str(thumb).upper(), "{%s}" % missing, str(thumb), str(uuid.uuid4())]

    response = _post({"assetIds": sent}, user=user.pk, auth=_AuthContext(ORG, *EDITOR))

    assert json.loads(response.content) == {"items": [
        {"assetId": sent[0], "status": "ready"},
        {"assetId": sent[1], "status": "not_found"},
        {"assetId": sent[2], "status": "ready"},
        {"assetId": sent[3], "status": "forbidden"},
    ]}
    assert len(media.resolved) == 1 and len(media.resolved[0]) == 3


def test_an_anonymous_caller_gets_every_id_forbidden(media, survey_assets):
    for asset in survey_assets:
        media.add(asset, "ready")

    assert _statuses(survey_assets) == ["forbidden"] * len(survey_assets)
    assert media.resolved == []


def test_a_stale_token_reads_as_anonymous_never_401(media, survey_assets, monkeypatch):
    from pkg_auth.authentication import TokenExpiredError

    from app import auth

    def reject(token):
        raise TokenExpiredError("expired")

    registry = SimpleNamespace(cookie_name="access_token", authenticate=SimpleNamespace(execute=reject))
    monkeypatch.setattr(auth, "get_registry", lambda: registry)
    request = rf.post(
        "/", data=json.dumps({"assetIds": [str(survey_assets[0])]}),
        content_type="application/json", HTTP_AUTHORIZATION="Bearer stale",
    )
    request.auth_context = None
    response = auth.LoggingIdentityMiddleware(views.asset_status)(request)

    assert request.identity is None
    assert response.status_code == 200
    assert json.loads(response.content)["items"][0]["status"] == "forbidden"


@pytest.mark.parametrize("signed_in", [True, False], ids=["editor", "anonymous"])
def test_on_behalf_of_gets_pkg_auths_refusal(media, survey_assets, user, user2, signed_in):
    media.add(survey_assets[0], "ready")

    response = _post(
        {"assetIds": [str(survey_assets[0])]},
        user=user.pk if signed_in else None,
        auth=_AuthContext(ORG, *EDITOR) if signed_in else None,
        HTTP_X_ON_BEHALF_OF=str(user2.pk),
    )

    assert response.status_code == 403
    assert json.loads(response.content) == {"detail": "X-On-Behalf-Of is not accepted here"}
    assert response["Cache-Control"] == "no-store"
    assert media.resolved == []


@pytest.mark.parametrize("raw", [
    "not json",
    json.dumps([]),
    json.dumps({}),
    json.dumps({"assetIds": []}),
    json.dumps({"assetIds": [str(uuid.uuid4()) for _ in range(101)]}),
    json.dumps({"assetIds": ["asset-112"]}),
])
def test_a_bad_body_is_400_never_422(media, raw):
    response = _post(raw=raw)

    assert response.status_code == 400
    assert response["Cache-Control"] == "no-store"
    assert set(json.loads(response.content)) == {"detail"}


def test_media_down_is_502(media, survey_assets, user):
    media.fail = MediaLibraryError("down")

    response = _post({"assetIds": [str(survey_assets[0])]}, user=user.pk, auth=_AuthContext(ORG, *EDITOR))

    assert response.status_code == 502
    assert response["Cache-Control"] == "no-store"
    assert json.loads(response.content) == {"detail": "Media library request failed"}


def test_unconfigured_media_is_502_not_503(monkeypatch, user):
    monkeypatch.setattr(views, "build_client", lambda: None)

    response = _post({"assetIds": [str(uuid.uuid4())]}, user=user.pk)

    assert response.status_code == 502
    assert response["Cache-Control"] == "no-store"
    assert json.loads(response.content) == {"detail": "Media library request failed"}
