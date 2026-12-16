"""Public API: score configs (annotation labels) with an API key.

``GET/POST /tracer/public/v1/score-configs/`` and
``GET /tracer/public/v1/score-configs/<label_id>/`` expose the organization's
annotation labels, the definitions the public scores refer to. A write creates
a label through the same serializer and model checks the app's
``annotations-labels/`` route uses, so the app and the key see the same labels
and refuse the same settings. There is no update or delete here.
"""

import base64
import json
import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.personal_keys import personal_key_for, session_client_for
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.constants.levels import Level
from tracer.models.project import Project
from tracer.tests.test_public_api_viewer_write import (  # noqa: F401
    _demote,
    _mint,
    _person,
    _post_score_config,
    member,
    viewer,
)

CONFIGS_URL = "/tracer/public/v1/score-configs/"
APP_LABELS_URL = "/model-hub/annotations-labels/"
NOT_FOUND_CODE = "not_found"
INVALID_CURSOR_CODE = "invalid_cursor"
CURSOR_MISMATCH_CODE = "cursor_mismatch"
PROJECT_NOT_FOUND = "Project not found."

FIELDS = {
    "id",
    "name",
    "type",
    "description",
    "settings",
    "allow_notes",
    "project_id",
    "created_at",
}

CATEGORICAL = {
    "rule_prompt": "",
    "multi_choice": False,
    "options": [{"label": "good"}, {"label": "bad"}],
    "auto_annotate": False,
    "strategy": None,
}
NUMERIC = {"min": 0, "max": 10, "step_size": 1, "display_type": "slider"}
TEXT = {"placeholder": "notes", "max_length": 200, "min_length": 0}
STAR = {"no_of_stars": 5}

pytestmark = pytest.mark.django_db


def _detail_url(label_id):
    return f"{CONFIGS_URL}{label_id}/"


def _key_client(user, organization, workspace, **fields):
    secret = f"secret_{uuid.uuid4().hex}"
    key = personal_key_for(
        user,
        organization,
        workspace=workspace,
        name=f"key {uuid.uuid4().hex[:8]}",
        api_key=f"sc_{uuid.uuid4().hex}",
        secret_key=secret,
        **fields,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


@pytest.fixture
def full_client(user, organization, workspace):
    return _key_client(user, organization, workspace)


@pytest.fixture
def read_client(user, organization, workspace):
    return _key_client(user, organization, workspace, scope="observe:read")


def _label(organization, workspace, name, label_type, settings=None, **kwargs):
    return AnnotationsLabels.objects.create(
        name=name,
        type=label_type,
        organization=organization,
        workspace=workspace,
        settings=settings or {},
        **kwargs,
    )


@pytest.fixture
def labels(organization, workspace):
    return {
        "categorical": _label(
            organization,
            workspace,
            "verdict",
            "categorical",
            CATEGORICAL,
            description="Overall verdict",
        ),
        "numeric": _label(organization, workspace, "score", "numeric", NUMERIC),
        "text": _label(organization, workspace, "notes", "text", TEXT),
        "star": _label(organization, workspace, "stars", "star", STAR),
        "thumbs": _label(organization, workspace, "thumb", "thumbs_up_down"),
    }


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _pinned_client(organization, workspace):
    """A full key of a Workspace Member of ``workspace``, pinned to it."""
    person = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)
    key = _mint(person, organization, workspace, workspace_id=str(workspace.id))
    assert key.row.workspace_id == workspace.id
    return key.client


def _project(organization, workspace, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def foreign_label():
    other = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:8]}")
    return AnnotationsLabels.objects.create(
        name="foreign",
        type="numeric",
        organization=other,
        settings=NUMERIC,
    )


def _body(name="quality", label_type="numeric", settings=None, **extra):
    return {
        "name": name,
        "type": label_type,
        "settings": NUMERIC if settings is None else settings,
        **extra,
    }


def _count(organization):
    # Every row, in every workspace: a request moves the bound workspace.
    return AnnotationsLabels.all_objects.filter(organization=organization).count()


def _ids(client, **params):
    response = client.get(CONFIGS_URL, params)
    assert response.status_code == status.HTTP_200_OK, response.content
    return {row["id"] for row in response.json()["data"]}


def _first_page_cursor(client, **params):
    body = client.get(CONFIGS_URL, {"limit": 2, **params}).json()
    assert body["has_more"] is True, body
    assert body["next_cursor"], body
    return body["next_cursor"]


def _unsigned(value):
    """A cursor in the shape the route once minted: base64 of plain JSON."""
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


def _assert_project_not_found(response):
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert response.json().get("code") == NOT_FOUND_CODE, response.content
    assert PROJECT_NOT_FOUND in response.content.decode()


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def test_read_key_lists_labels_of_every_type_with_exact_fields(read_client, labels):
    response = read_client.get(CONFIGS_URL)
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["has_more"] is False
    assert body["next_cursor"] is None
    rows = {row["id"]: row for row in body["data"]}
    assert set(rows) == {str(label.id) for label in labels.values()}
    for row in rows.values():
        assert set(row) == FIELDS

    verdict = rows[str(labels["categorical"].id)]
    assert verdict["name"] == "verdict"
    assert verdict["type"] == "categorical"
    assert verdict["description"] == "Overall verdict"
    assert verdict["settings"] == CATEGORICAL
    assert verdict["allow_notes"] is False
    assert verdict["project_id"] is None
    assert rows[str(labels["numeric"].id)]["settings"] == NUMERIC
    assert rows[str(labels["text"].id)]["settings"] == TEXT
    assert rows[str(labels["star"].id)]["settings"] == STAR
    assert rows[str(labels["thumbs"].id)]["type"] == "thumbs_up_down"


def test_list_matches_the_apps_list(read_client, labels, user, organization, workspace):
    app = session_client_for(user, organization, workspace).get(APP_LABELS_URL)
    app_ids = {row["id"] for row in app.json()["results"]}
    public_ids = {row["id"] for row in read_client.get(CONFIGS_URL).json()["data"]}
    assert public_ids == app_ids == {str(label.id) for label in labels.values()}


def test_list_shows_only_the_callers_organization(read_client, labels, foreign_label):
    ids = {row["id"] for row in read_client.get(CONFIGS_URL).json()["data"]}
    assert str(foreign_label.id) not in ids
    assert len(ids) == len(labels)


def test_list_hides_archived_labels(read_client, labels):
    labels["text"].delete()
    ids = {row["id"] for row in read_client.get(CONFIGS_URL).json()["data"]}
    assert str(labels["text"].id) not in ids
    assert len(ids) == len(labels) - 1


def test_list_filters_by_type(read_client, labels):
    response = read_client.get(CONFIGS_URL, {"type": "numeric"})
    assert response.status_code == status.HTTP_200_OK, response.content
    assert [row["id"] for row in response.json()["data"]] == [str(labels["numeric"].id)]


def test_list_pages_with_a_cursor_and_loses_nothing(read_client, labels):
    seen, cursor = [], None
    for _ in range(10):
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        body = read_client.get(CONFIGS_URL, params).json()
        assert len(body["data"]) <= 2
        seen.extend(row["id"] for row in body["data"])
        cursor = body["next_cursor"]
        if not body["has_more"]:
            assert cursor is None
            break
    assert sorted(seen) == sorted(str(label.id) for label in labels.values())


def test_list_refuses_a_bad_cursor_limit_and_unknown_parameter(read_client, labels):
    for params in (
        {"cursor": "not-a-cursor"},
        {"limit": 0},
        {"limit": 100000},
        {"type": "bogus"},
        {"nope": 1},
    ):
        response = read_client.get(CONFIGS_URL, params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, params


@pytest.mark.parametrize(
    "cursor",
    [
        pytest.param("not-a-cursor", id="garbage"),
        pytest.param(
            _unsigned(["2024-01-01T00:00:00+00:00", 123]), id="id-not-a-string"
        ),
        pytest.param(_unsigned([123, str(uuid.UUID(int=1))]), id="time-not-a-string"),
        pytest.param(_unsigned({"a": 1}), id="not-a-pair"),
        pytest.param(
            _unsigned(["2024-01-01T00:00:00+00:00", str(uuid.UUID(int=1))]),
            id="unsigned-pair",
        ),
    ],
)
def test_a_tampered_cursor_is_400_invalid_cursor(read_client, labels, cursor):
    response = read_client.get(CONFIGS_URL, {"limit": 2, "cursor": cursor})
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == INVALID_CURSOR_CODE


def test_a_cursor_of_another_key_is_refused(user, organization, workspace, labels):
    first = _key_client(user, organization, workspace, scope="observe:read")
    second = _key_client(user, organization, workspace, scope="observe:read")
    cursor = _first_page_cursor(first)

    response = second.get(CONFIGS_URL, {"limit": 2, "cursor": cursor})

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == CURSOR_MISMATCH_CODE
    # The key that minted it still pages with it.
    again = first.get(CONFIGS_URL, {"limit": 2, "cursor": cursor})
    assert again.status_code == status.HTTP_200_OK, again.content


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"type": "numeric"}, id="type-filter"),
        pytest.param({"limit": 3}, id="page-size"),
    ],
)
def test_a_cursor_is_bound_to_the_filter_and_page_size(read_client, labels, changed):
    cursor = _first_page_cursor(read_client)

    response = read_client.get(CONFIGS_URL, {"limit": 2, "cursor": cursor, **changed})

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == CURSOR_MISMATCH_CODE


def test_detail_returns_one_label(read_client, labels):
    label = labels["categorical"]
    response = read_client.get(_detail_url(label.id))
    assert response.status_code == status.HTTP_200_OK, response.content
    data = response.json()["data"]
    assert set(data) == FIELDS
    assert data["id"] == str(label.id)
    assert data["settings"] == CATEGORICAL


def test_another_organizations_label_is_404_like_a_missing_one(
    read_client, foreign_label
):
    response = read_client.get(_detail_url(foreign_label.id))
    missing = read_client.get(_detail_url(uuid.uuid4()))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == missing.json()
    assert NOT_FOUND_CODE in response.content.decode()


def test_archived_label_detail_is_404(read_client, labels):
    url = _detail_url(labels["star"].id)
    assert read_client.get(url).status_code == status.HTTP_200_OK

    labels["star"].delete()

    response = read_client.get(url)
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert response.json()["code"] == NOT_FOUND_CODE


def test_a_label_of_another_workspace_is_hidden_from_a_key_pinned_elsewhere(
    organization, workspace, other_workspace, labels
):
    hidden = _label(organization, other_workspace, "elsewhere", "numeric", NUMERIC)
    own = _pinned_client(organization, other_workspace)
    pinned = _pinned_client(organization, workspace)

    # The label's own workspace sees it, so the label is live and readable.
    assert _ids(own) == {str(hidden.id)}
    assert own.get(_detail_url(hidden.id)).status_code == status.HTTP_200_OK

    assert _ids(pinned) == {str(label.id) for label in labels.values()}
    response = pinned.get(_detail_url(hidden.id))
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert response.json()["code"] == NOT_FOUND_CODE


# ---------------------------------------------------------------------------
# write
# ---------------------------------------------------------------------------


def test_full_key_creates_categorical_and_numeric_labels_the_app_lists(
    full_client, user, organization, workspace
):
    categorical = full_client.post(
        CONFIGS_URL,
        _body("tone", "categorical", CATEGORICAL, description="Tone of voice"),
        format="json",
    )
    numeric = full_client.post(CONFIGS_URL, _body("accuracy"), format="json")
    assert categorical.status_code == status.HTTP_201_CREATED, categorical.content
    assert numeric.status_code == status.HTTP_201_CREATED, numeric.content

    created = categorical.json()["data"]
    assert set(created) == FIELDS
    assert created["name"] == "tone"
    assert created["type"] == "categorical"
    assert created["description"] == "Tone of voice"
    assert created["settings"] == CATEGORICAL

    stored = AnnotationsLabels.objects.get(pk=created["id"])
    assert stored.organization_id == organization.id
    assert stored.workspace_id == workspace.id

    app = session_client_for(user, organization, workspace).get(APP_LABELS_URL)
    app_names = {row["name"] for row in app.json()["results"]}
    assert {"tone", "accuracy"} <= app_names
    public = full_client.get(CONFIGS_URL).json()["data"]
    assert {row["name"] for row in public} == {"tone", "accuracy"}


def test_write_adds_exactly_one_row_and_detail_reads_it_back(full_client, organization):
    before = _count(organization)
    response = full_client.post(
        CONFIGS_URL, _body("rating", "star", STAR), format="json"
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert _count(organization) == before + 1
    label_id = response.json()["data"]["id"]
    again = full_client.get(_detail_url(label_id))
    assert again.json()["data"] == response.json()["data"]


def test_write_refuses_a_duplicate_name_and_type_with_the_apps_message(
    full_client, labels, organization
):
    before = _count(organization)
    response = full_client.post(
        CONFIGS_URL, _body("SCORE", "numeric", NUMERIC), format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    text = response.content.decode()
    assert "A label with this name and type already exists" in text
    assert _count(organization) == before


@pytest.mark.parametrize(
    "label_type, settings, message",
    [
        (
            "categorical",
            {**CATEGORICAL, "options": []},
            "There must be at least two options",
        ),
        (
            "categorical",
            {**CATEGORICAL, "options": [{"label": "a"}, {"label": "A"}]},
            "Categorical option labels must be unique",
        ),
        ("numeric", {**NUMERIC, "min": 5, "max": 2}, "min must be less than max"),
        ("numeric", {"min": 0, "max": 5}, "Numeric type requires"),
        ("star", {"no_of_stars": 0}, "no_of_stars must be greater than 0"),
        ("text", {**TEXT, "min_length": 9, "max_length": 3}, "min_length must be less"),
    ],
)
def test_invalid_settings_are_400_with_the_apps_message(
    full_client, organization, label_type, settings, message
):
    before = _count(organization)
    response = full_client.post(
        CONFIGS_URL, _body("bad", label_type, settings), format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert message in response.content.decode()
    assert _count(organization) == before


def test_invalid_settings_get_the_same_message_in_the_app(
    full_client, user, organization, workspace
):
    body = _body("bad", "numeric", {**NUMERIC, "min": 5, "max": 2})
    public = full_client.post(CONFIGS_URL, body, format="json")
    app = session_client_for(user, organization, workspace).post(
        APP_LABELS_URL, body, format="json"
    )
    assert app.status_code == status.HTTP_400_BAD_REQUEST
    assert "min must be less than max" in public.content.decode()
    assert "min must be less than max" in app.content.decode()


def test_unknown_type_is_400(full_client, organization):
    before = _count(organization)
    response = full_client.post(CONFIGS_URL, _body("x", "emoji", {}), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert _count(organization) == before


@pytest.mark.parametrize("missing", ["name", "type"])
def test_missing_required_fields_are_400(full_client, organization, missing):
    body = _body()
    del body[missing]
    before = _count(organization)
    response = full_client.post(CONFIGS_URL, body, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert missing in response.content.decode()
    assert _count(organization) == before


def test_unknown_body_fields_are_refused(full_client, organization):
    before = _count(organization)
    response = full_client.post(
        CONFIGS_URL, _body(organization=str(uuid.uuid4())), format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert _count(organization) == before


def test_read_only_key_is_refused_on_writes(read_client, organization):
    before = _count(organization)
    response = read_client.post(CONFIGS_URL, _body(), format="json")
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert _count(organization) == before


def test_key_of_a_workspace_viewer_is_refused_on_writes(
    viewer,  # noqa: F811
    organization,
    workspace,
):
    client = _mint(viewer, organization, workspace).client
    assert client.get(CONFIGS_URL).status_code == status.HTTP_200_OK
    before = _count(organization)
    response = client.post(CONFIGS_URL, _body(), format="json")
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert _count(organization) == before


def test_a_project_of_another_organization_is_refused(full_client, organization):
    other = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:8]}")
    project = _project(other, None, "theirs")
    before = _count(organization)
    response = full_client.post(
        CONFIGS_URL, _body(project=str(project.id)), format="json"
    )
    # The route's own not-found answer, as for a label that is not there.
    _assert_project_not_found(response)
    assert _count(organization) == before


def test_a_project_of_another_workspace_is_404_and_writes_nothing(
    organization, workspace, other_workspace
):
    project = _project(organization, other_workspace, "elsewhere")
    pinned = _pinned_client(organization, workspace)
    body = _body("elsewhere-label", project=str(project.id))
    before = _count(organization)

    response = pinned.post(CONFIGS_URL, body, format="json")

    _assert_project_not_found(response)
    assert _count(organization) == before
    assert not AnnotationsLabels.all_objects.filter(name="elsewhere-label").exists()

    # A key of the project's own workspace may name it.
    own = _pinned_client(organization, other_workspace)
    created = own.post(CONFIGS_URL, body, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    assert created.json()["data"]["project_id"] == str(project.id)


def test_creation_writes_no_audit_log_row_for_the_label(full_client, organization):
    """The app's create route records nothing but the label, so neither does this."""
    before = AuditLog.all_objects.filter(organization=organization).count()

    response = full_client.post(CONFIGS_URL, _body("once"), format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    label_id = response.json()["data"]["id"]
    assert not AuditLog.all_objects.filter(target_id=label_id).exists()
    assert AuditLog.all_objects.filter(organization=organization).count() == before
    created = AnnotationsLabels.all_objects.filter(organization=organization)
    assert created.filter(name="once").count() == 1


def _any_label_rows(organization):
    """Rows the shared write-route case (``_post_score_config``) would create."""
    return AnnotationsLabels.all_objects.filter(
        organization=organization, name="any-label"
    )


def test_shared_write_route_case_of_a_viewer_key_creates_no_label(
    viewer,  # noqa: F811
    organization,
    workspace,
):
    key = _mint(viewer, organization, workspace)

    response = _post_score_config(key.client, None, None)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert not _any_label_rows(organization).exists()


def test_shared_write_route_case_of_a_demoted_key_creates_no_label(
    member,  # noqa: F811
    user,
    organization,
    workspace,
):
    key = _mint(member, organization, workspace)
    # Before the demotion the same request creates the row the check looks for.
    first = _post_score_config(key.client, None, None)
    assert first.status_code == status.HTTP_201_CREATED, first.content
    assert _any_label_rows(organization).count() == 1

    _demote(user, organization, member, Level.VIEWER)

    response = _post_score_config(key.client, None, None)
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert _any_label_rows(organization).count() == 1


def test_there_is_no_update_or_delete(full_client, labels):
    url = _detail_url(labels["numeric"].id)
    assert full_client.delete(url).status_code == status.HTTP_405_METHOD_NOT_ALLOWED
    assert (
        full_client.patch(url, {"name": "x"}, format="json").status_code
        == status.HTTP_405_METHOD_NOT_ALLOWED
    )
    assert AnnotationsLabels.objects.filter(pk=labels["numeric"].pk).exists()
