"""Tests for GraphQL queries via Django test client (POST to /api/v1/forms/graphql)."""
import json
import uuid

import pytest
from django.db import connection
from django.test import Client, RequestFactory

from surveys.models import (
    AnswerSchema,
    AnswerSchemaOption,
    Classification,
    Question,
    Section,
    Survey,
)
from survey_collections.models import SurveyCollection
from taxonomy.models import Category, CategoryTranslation
from user_surveys.models import UserAnswer, UserSurvey
from user_surveys.services import enroll_user_in_assessment

ORG = uuid.UUID("11111111-1111-1111-1111-111111111111")
PUBLISHED = Survey.STATUS_PUBLISHED

# These requests carry no auth context, so they read the public set only —
# published rows (ruled 2026-09-24, `app.platform.scope_listing_to_caller`
# and the `survey` detail resolver). Every row a test expects back is
# published for that reason.


@pytest.fixture
def published_survey(survey):
    survey.status = PUBLISHED
    survey.save(update_fields=["status"])
    return survey


def _gql(client, query, variables=None):
    """Helper: POST a GraphQL query and return parsed JSON."""
    payload = {"query": query}
    if variables:
        payload["variables"] = variables
    resp = client.post(
        "/api/v1/forms/graphql",
        data=json.dumps(payload),
        content_type="application/json",
    )
    return resp.status_code, resp.json()


# ── surveys query ──────────────────────────────────────────────
class TestSurveysQuery:
    def test_surveys_empty(self):
        client = Client()
        status, data = _gql(client, """
            query {
                surveys(surveysListInput: { limit: 10, offset: 0 }) {
                    total
                    items { id }
                }
            }
        """)
        assert status == 200
        assert data["data"]["surveys"]["total"] == 0
        assert data["data"]["surveys"]["items"] == []

    def test_surveys_returns_created(self, published_survey):
        client = Client()
        status, data = _gql(client, """
            query {
                surveys(surveysListInput: { limit: 10, offset: 0 }) {
                    total
                    items { id surveyType translations { title } }
                }
            }
        """)
        assert status == 200
        result = data["data"]["surveys"]
        assert result["total"] >= 1
        titles = [item["translations"][0]["title"] if item["translations"] else None for item in result["items"]]
        assert "Test Survey" in titles

    def test_surveys_pagination(self):
        for i in range(5):
            Survey.objects.create(organization_id=ORG, status=PUBLISHED)

        client = Client()
        status, data = _gql(client, """
            query {
                surveys(surveysListInput: { limit: 2, offset: 0 }) {
                    total
                    items { id }
                }
            }
        """)
        assert status == 200
        result = data["data"]["surveys"]
        assert result["total"] == 5
        assert len(result["items"]) == 2

    def test_surveys_offset(self):
        for i in range(5):
            Survey.objects.create(organization_id=ORG, status=PUBLISHED)

        client = Client()
        status, data = _gql(client, """
            query {
                surveys(surveysListInput: { limit: 10, offset: 3 }) {
                    total
                    items { id }
                }
            }
        """)
        assert status == 200
        assert len(data["data"]["surveys"]["items"]) == 2

    def test_surveys_with_facets(self, category):
        Survey.objects.create(organization_id=ORG, survey_type="survey", status="published", category=category)

        client = Client()
        status, data = _gql(client, """
            query {
                surveys(surveysListInput: { limit: 10, offset: 0 }) {
                    total
                    facets {
                        categories { id name count }
                    }
                }
            }
        """)
        assert status == 200
        facets = data["data"]["surveys"]["facets"]
        assert len(facets["categories"]) >= 1

    def test_surveys_category_tree_facet(self):
        root = Category.objects.create(tree_id=uuid.uuid4(), name="Psychology", path_text="Psychology")
        # Taxonomy joins ancestry with dots (`taxonomy.projection.PATH_SEP`).
        child = Category.objects.create(tree_id=root.tree_id, name="Clinical", path_text="Psychology.Clinical")
        CategoryTranslation.objects.create(category=root, language="ar", name="علم النفس", slug="psychology")
        CategoryTranslation.objects.create(category=child, language="ar", name="سريري", slug="clinical")

        Survey.objects.create(organization_id=ORG, survey_type="survey", status=PUBLISHED, category=child)
        Survey.objects.create(organization_id=ORG, survey_type="survey", status=PUBLISHED, category=root)

        client = Client()
        status, data = _gql(client, """
            query {
                surveys(surveysListInput: { limit: 10, offset: 0 }) {
                    total
                    facets {
                        categories {
                            id name count pathText
                            translations { language name slug }
                            children {
                                id name count pathText
                                translations { language name slug }
                                children { id name count }
                            }
                        }
                    }
                }
            }
        """)
        assert status == 200
        categories = data["data"]["surveys"]["facets"]["categories"]
        # All categories are returned (including ones with count=0)
        assert len(categories) >= 1
        # Find our root node by name
        root_node = next(c for c in categories if c["name"] == "Psychology")
        assert root_node["count"] == 2  # 1 direct + 1 bubbled from child
        assert len(root_node["translations"]) == 1
        assert root_node["translations"][0]["language"] == "ar"
        assert len(root_node["children"]) == 1
        assert root_node["children"][0]["name"] == "Clinical"
        assert root_node["children"][0]["count"] == 1

    @pytest.mark.skipif(
        connection.vendor != "postgresql", reason="needs Postgres full-text search"
    )
    def test_surveys_search(self):
        from surveys.models import SurveyTranslation
        s1 = Survey.objects.create(organization_id=ORG, status=PUBLISHED)
        SurveyTranslation.objects.create(survey=s1, language="en", title="Psychology Assessment")
        s2 = Survey.objects.create(organization_id=ORG, status=PUBLISHED)
        SurveyTranslation.objects.create(survey=s2, language="en", title="Math Exam")

        client = Client()
        status, data = _gql(client, """
            query {
                surveys(surveysListInput: {
                    limit: 10, offset: 0,
                    filters: { q: "psychology" }
                }) {
                    total
                    items { id translations { title } }
                }
            }
        """)
        assert status == 200
        result = data["data"]["surveys"]
        assert result["total"] == 1
        assert "Psychology" in result["items"][0]["translations"][0]["title"]

    def test_surveys_filter_by_type(self):
        Survey.objects.create(organization_id=ORG, survey_type="survey")
        Survey.objects.create(organization_id=ORG, survey_type="exam")
        client = Client()
        status, data = _gql(client, """
            query {
                surveys(surveysListInput: {
                    limit: 10, offset: 0,
                    filters: { surveyType: "exam" }
                }) {
                    total
                    items { surveyType }
                }
            }
        """)
        assert status == 200
        items = data["data"]["surveys"]["items"]
        assert all(item["surveyType"] == "exam" for item in items)


# ── survey (single) query ──────────────────────────────────────
class TestSurveyQuery:
    def test_survey_by_id(self, published_survey):
        survey = published_survey
        client = Client()
        status, data = _gql(client, """
            query($id: ID!) {
                survey(id: $id) {
                    id
                    surveyType
                    displayOption
                    translations { title description }
                }
            }
        """, {"id": survey.pk})
        assert status == 200
        result = data["data"]["survey"]
        assert result["translations"][0]["title"] == "Test Survey"
        assert result["surveyType"] == "survey"

    def test_survey_not_found(self):
        client = Client()
        status, data = _gql(client, """
            query { survey(id: 999999) { id } }
        """)
        assert status == 200
        assert data["data"]["survey"] is None

    def test_survey_with_sections(self, published_survey, section):
        survey = published_survey
        client = Client()
        status, data = _gql(client, """
            query($id: ID!) {
                survey(id: $id) {
                    id
                    sections { id title order }
                }
            }
        """, {"id": survey.pk})
        assert status == 200
        sections = data["data"]["survey"]["sections"]
        assert len(sections) == 1
        assert sections[0]["title"] == "Section 1"


# ── question/questions queries (require auth, tested via unauthenticated rejection) ──
class TestQuestionQuery:
    def test_question_requires_auth(self):
        """The question query requires authentication."""
        client = Client()
        status, data = _gql(client, """
            query {
                question(userSurveyId: 1) {
                    id
                    title
                }
            }
        """)
        assert status == 200
        # Should have an error (auth required)
        assert data.get("errors") is not None or data["data"]["question"] is None

    def test_questions_requires_auth(self):
        """The questions query requires authentication."""
        client = Client()
        status, data = _gql(client, """
            query {
                questions(userSurveyId: 1) {
                    total
                    items { id }
                }
            }
        """)
        assert status == 200
        assert data.get("errors") is not None


# ── collections query ──────────────────────────────────────────
class TestCollectionsQuery:
    def test_collections_empty(self):
        client = Client()
        status, data = _gql(client, """
            query {
                collections(collectionsListInput: { limit: 10, offset: 0 }) {
                    total
                    items { id }
                }
            }
        """)
        assert status == 200
        assert data["data"]["collections"]["total"] == 0

    def test_collections_returns_created(self, collection):
        client = Client()
        status, data = _gql(client, """
            query {
                collections(collectionsListInput: { limit: 10, offset: 0 }) {
                    total
                    items { id status translations { title } }
                }
            }
        """)
        assert status == 200
        result = data["data"]["collections"]
        assert result["total"] >= 1

    def test_collections_pagination(self):
        from survey_collections.models import SurveyCollectionTranslation
        for i in range(5):
            c = SurveyCollection.objects.create(
                organization_id=ORG, status=SurveyCollection.STATUS_PUBLISHED,
            )
            SurveyCollectionTranslation.objects.create(
                collection=c, language="en", title=f"Collection {i}",
            )
        client = Client()
        status, data = _gql(client, """
            query {
                collections(collectionsListInput: { limit: 2, offset: 0 }) {
                    total
                    items { id }
                }
            }
        """)
        assert status == 200
        assert data["data"]["collections"]["total"] == 5
        assert len(data["data"]["collections"]["items"]) == 2


# ── Health endpoints ────────────────────────────────────────────
class TestHealthEndpoints:
    def test_healthz(self):
        client = Client()
        resp = client.get("/healthz/")
        assert resp.status_code == 200

    def test_readyz(self):
        client = Client()
        resp = client.get("/readyz/")
        assert resp.status_code == 200

    def test_startupz(self):
        client = Client()
        resp = client.get("/startupz/")
        assert resp.status_code == 200


# ── Schema introspection ───────────────────────────────────────
class TestSchemaIntrospection:
    def test_introspection_query(self):
        client = Client()
        status, data = _gql(client, """
            query {
                __schema {
                    queryType { name }
                    mutationType { name }
                }
            }
        """)
        assert status == 200
        schema = data["data"]["__schema"]
        assert schema["queryType"]["name"] == "Query"
        assert schema["mutationType"]["name"] == "Mutation"

    def test_surveys_type_exists(self):
        client = Client()
        status, data = _gql(client, """
            query {
                __type(name: "SurveyType") {
                    name
                    fields { name }
                }
            }
        """)
        assert status == 200
        survey_type = data["data"]["__type"]
        assert survey_type is not None
        field_names = [f["name"] for f in survey_type["fields"]]
        assert "translations" in field_names
        assert "surveyType" in field_names
