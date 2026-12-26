"""A dataset's public link: who may make one, what it opens, and when it closes."""

import json
import uuid
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import SourceChoices
from model_hub.models.dataset_share import WorkspaceSharingPolicy
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.dataset_collab_tenants import make_client, make_tenant
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.shared_link import SharedLink

pytestmark = pytest.mark.django_db

LINKS = "/tracer/shared-links/"
SECRET = "sk-hidden-column-value"


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    clear_workspace_context()


def _cell(dataset, row, column, value, **extra):
    return Cell.no_workspace_objects.create(
        dataset=dataset, row=row, column=column, value=value, **extra
    )


@pytest.fixture
def dataset(workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Golden set",
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        dataset_config={"environment": {"env_vars": {"KEY": SECRET}}},
    )
    columns = {
        name: Column.no_workspace_objects.create(
            dataset=dataset,
            name=name,
            data_type="text",
            source=source,
            metadata={"run_prompt_config": SECRET},
        )
        for name, source in (
            ("answer", SourceChoices.RUN_PROMPT.value),
            ("question", SourceChoices.OTHERS.value),
            ("internal", SourceChoices.OTHERS.value),
            ("label", SourceChoices.ANNOTATION_LABEL.value),
            ("reason", SourceChoices.EVALUATION_REASON.value),
            ("removed", SourceChoices.OTHERS.value),
        )
    }
    dataset.column_order = [str(columns["question"].id), str(columns["answer"].id)]
    dataset.column_config = {
        str(columns["question"].id): {"is_visible": True, "is_frozen": None},
        str(columns["internal"].id): {"is_visible": False, "is_frozen": None},
    }
    dataset.save()
    for order in range(3):
        row = Row.no_workspace_objects.create(
            dataset=dataset,
            order=order,
            metadata={"status": "archived"} if order == 2 else {"note": SECRET},
        )
        for name, column in columns.items():
            value = SECRET if name not in ("question", "answer") else f"{name} {order}"
            _cell(
                dataset,
                row,
                column,
                value,
                value_infos=json.dumps({"reason": SECRET}),
                feedback_info={"by": "reviewer@futureagi.com"},
            )
    Column.no_workspace_objects.filter(name="removed", dataset=dataset).update(
        deleted=True
    )
    return dataset


@pytest.fixture
def policy(workspace):
    return WorkspaceSharingPolicy.objects.create(
        workspace=workspace, public_links=True, max_days=30
    )


def _ids(dataset, *names):
    return [
        str(pk)
        for pk in Column.all_objects.filter(
            dataset=dataset, name__in=names or ("question", "answer")
        ).values_list("pk", flat=True)
    ]


def _body(dataset, **over):
    return {
        "resource_type": "dataset",
        "resource_id": str(dataset.pk),
        "access_type": "public",
        "expires_in_days": 7,
        "column_ids": _ids(dataset),
        "version": "latest",
        "include": {"rows": True, "experiments": False, "feedback": False},
        **over,
    }


def _create(client, dataset, **over):
    return client.post(LINKS, _body(dataset, **over), format="json")


def _made(client, dataset, **over):
    response = _create(client, dataset, **over)
    assert response.status_code == 201, response.data
    return response.data["result"]


def _open(link, **params):
    return APIClient().get(f"/tracer/shared/{link['token']}/", params)


def _listed(client, dataset):
    response = client.get(
        LINKS, {"resource_type": "dataset", "resource_id": str(dataset.pk)}
    )
    assert response.status_code == 200, response.data
    return response.data["result"]


@pytest.fixture
def person(workspace):
    """A signed-in member of the workspace at a level, with its client."""
    clients = []

    def make(org_level, workspace_level, role):
        user = User.objects.create_user(
            email=f"person-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="person-test-password",
            name="Person",
            organization=workspace.organization,
        )
        membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
            user=user,
            organization=workspace.organization,
            defaults={"level": org_level, "role": role, "is_active": True},
        )
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "level": workspace_level,
                "role": f"workspace_{role.lower()}",
                "organization_membership": membership,
                "is_active": True,
            },
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.stop_workspace_injection()


# ---- what the page shows ----------------------------------------------------


def test_anyone_opens_the_visible_columns_and_rows_and_nothing_else(
    auth_client, dataset, policy, user
):
    link = _made(auth_client, dataset)
    response = _open(link)

    assert response.status_code == 200, response.data
    assert response["Cache-Control"] == "private, no-store"
    assert set(response.data) == {"resource_type", "access_type", "data"}
    data = response.data["data"]
    assert set(data) - {"shared_by"} == {"name", "expires_at", "columns", "rows"}
    assert data["name"] == "Golden set"
    assert [column["name"] for column in data["columns"]] == ["question", "answer"]
    assert all(set(c) == {"id", "name", "data_type"} for c in data["columns"])
    question, answer = (column["id"] for column in data["columns"])
    rows = data["rows"]
    # The archived row is hidden in the grid too.
    assert (rows["total"], rows["page"], rows["page_size"]) == (2, 1, 50)
    assert [(item["n"], item["values"]) for item in rows["items"]] == [
        (1, {question: "question 0", answer: "answer 0"}),
        (2, {question: "question 1", answer: "answer 1"}),
    ]
    text = response.content.decode()
    for private in (SECRET, user.email, "@", str(dataset.pk), "metadata"):
        assert private not in text


def test_a_name_that_is_an_address_is_not_shown(auth_client, dataset, policy, user):
    link = _made(auth_client, dataset)
    User.objects.filter(pk=user.pk).update(name="someone@example.test")
    assert "shared_by" not in _open(link).data["data"]
    User.objects.filter(pk=user.pk).update(name="Maya Chen")
    assert _open(link).data["data"]["shared_by"] == {"name": "Maya Chen"}


def test_hiding_a_column_or_deleting_a_row_changes_the_open_link(
    auth_client, dataset, policy
):
    link = _made(auth_client, dataset)
    answer = dataset.column_set.get(name="answer")
    dataset.column_config = {**dataset.column_config, str(answer.id): {}}
    dataset.column_config[str(answer.id)]["is_visible"] = False
    dataset.save()
    Row.no_workspace_objects.filter(dataset=dataset, order=0).update(deleted=True)

    data = _open(link).data["data"]

    assert [column["name"] for column in data["columns"]] == ["question"]
    assert [item["n"] for item in data["rows"]["items"]] == [2]


def test_only_chosen_columns_are_published(auth_client, dataset, policy):
    # What one person hides in their own view never reaches the server.
    link = _made(auth_client, dataset, column_ids=_ids(dataset, "question"))
    assert link["column_names"] == ["question"]
    later = Column.no_workspace_objects.create(
        dataset=dataset, name="added later", data_type="text", source="OTHERS"
    )
    row = Row.no_workspace_objects.get(dataset=dataset, order=0)
    _cell(dataset, row, later, "not published")

    data = _open(link).data["data"]

    assert [column["name"] for column in data["columns"]] == ["question"]
    assert "not published" not in json.dumps(data)
    for search in ("answer 0", "not published"):
        assert _open(link, search=search).data["data"]["rows"]["total"] == 0


@pytest.mark.parametrize("name", ["internal", "label", "reason", "removed"])
def test_a_private_column_cannot_be_chosen(auth_client, dataset, policy, name):
    response = _create(auth_client, dataset, column_ids=_ids(dataset, "question", name))

    assert response.status_code == 400, response.data
    assert _listed(auth_client, dataset) == []


def test_a_column_of_another_dataset_cannot_be_chosen(auth_client, dataset, policy):
    other = make_tenant("columns")
    clear_workspace_context()
    response = _create(auth_client, dataset, column_ids=[str(other["column"].pk)])
    assert response.status_code == 400, response.data


def test_paging_and_search_cover_shown_cells_only(auth_client, dataset, policy):
    question = dataset.column_set.get(name="question")
    rows = Row.no_workspace_objects.bulk_create(
        [Row(dataset=dataset, order=order) for order in range(3, 63)]
    )
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(
                dataset=dataset, row=row, column=question, value=f"question {row.order}"
            )
            for row in rows
        ]
    )
    link = _made(auth_client, dataset)

    second = _open(link, page=2).data["data"]["rows"]
    assert (second["total"], second["page"], len(second["items"])) == (62, 2, 12)
    found = _open(link, search="QUESTION 62").data["data"]["rows"]
    assert [item["n"] for item in found["items"]] == [63]
    # A hidden value is not confirmed by a match either.
    assert _open(link, search=SECRET).data["data"]["rows"]["total"] == 0
    assert _open(link, page=9).data["data"]["rows"]["items"] == []
    assert _open(link, page=0).status_code == 400
    assert _open(link, page=10**9).status_code == 400
    assert _open(link, search="x" * 201).status_code == 400


def test_the_raw_error_of_a_failed_cell_is_not_published(auth_client, dataset, policy):
    # A failed prompt run stores what the provider answered as the cell's value.
    error = "AuthenticationError: Incorrect API key provided: sk-...9fQ2"
    question = dataset.column_set.get(name="question")
    answer = dataset.column_set.get(name="answer")
    failed = Cell.no_workspace_objects.filter(column=answer, row__order=0)
    failed.update(status="error", value=error)
    link = _made(auth_client, dataset)

    response = _open(link)

    assert "sk-...9fQ2" not in response.content.decode()
    assert "AuthenticationError" not in response.content.decode()
    rows = response.data["data"]["rows"]
    # The row itself and its other cells stay.
    assert rows["total"] == 2
    assert rows["items"][0]["values"] == {str(question.id): "question 0"}
    assert rows["items"][1]["values"][str(answer.id)] == "answer 1"
    assert _open(link, search="Incorrect").data["data"]["rows"]["total"] == 0
    assert _open(link, search="question 0").data["data"]["rows"]["total"] == 1


@pytest.mark.parametrize("copy", ["add-as-new/", "clone-dataset/{}/"])
def test_a_copied_dataset_does_not_publish_the_error_of_a_failed_cell(
    auth_client, dataset, policy, monkeypatch, copy
):
    views = "model_hub.views.develop_dataset"
    monkeypatch.setattr(f"{views}.log_and_deduct_cost_for_resource_request", None)
    monkeypatch.setattr(f"{views}.get_recommendations", lambda dataset: None)
    question = dataset.column_set.get(name="question")
    failed = Cell.no_workspace_objects.filter(column=question, row__order=0)
    failed.update(status="error", value="AuthenticationError: sk-...9fQ2")
    body = {
        "dataset_id": str(dataset.pk),
        "name": "Copy",
        "columns": {str(question.pk): "question"},
    }
    if copy.startswith("clone"):
        body = {"new_dataset_name": "Copy"}
    copied = auth_client.post(
        f"/model-hub/develops/{copy.format(dataset.pk)}", body, format="json"
    )
    assert copied.status_code == 200, copied.data
    target = Dataset.no_workspace_objects.get(pk=copied.data["result"]["dataset_id"])

    response = _open(
        _made(auth_client, target, column_ids=_ids(target, "question")), page=1
    )

    items = response.data["data"]["rows"]["items"]
    assert [list(item["values"].values()) for item in items[:2]] == [[], ["question 1"]]
    assert "AuthenticationError" not in response.content.decode()


@pytest.mark.parametrize("data_type, value", [("text", "fine"), ("integer", "7")])
def test_a_dataset_import_leaves_a_failed_cell_empty(
    auth_client, dataset, policy, monkeypatch, data_type, value
):
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    )
    answer = Column.no_workspace_objects.filter(dataset=dataset, name="answer")
    answer.update(data_type=data_type)
    cells = Cell.no_workspace_objects.filter(column__in=answer)
    cells.update(value=value)
    cells.filter(row__order=0).update(
        status="error", value="AuthenticationError: sk-...9fQ2"
    )
    imports = "/model-hub/datasets/imports/"
    body = {
        "source": {
            "kind": "dataset",
            "dataset_id": str(dataset.pk),
            "column_map": {"answer": "answer"},
        },
        "target": {"new": {"name": "Copy"}},
    }
    preview = auth_client.post(imports, {**body, "op": "preview"}, format="json")
    assert preview.status_code == 200, preview.data
    assert "AuthenticationError" not in preview.content.decode()
    commit = {
        **body,
        "op": "commit",
        "preview_id": preview.data["result"]["preview_id"],
        "idempotency_key": str(uuid.uuid4()),
    }
    done = auth_client.post(imports, commit, format="json")
    assert done.status_code == 202, done.data
    target = Dataset.no_workspace_objects.get(name="Copy")

    response = _open(_made(auth_client, target, column_ids=_ids(target, "answer")))

    items = response.data["data"]["rows"]["items"]
    assert [list(item["values"].values()) for item in items[:2]] == [[None], [value]]
    assert "AuthenticationError" not in response.content.decode()


def test_one_visitor_or_many_cannot_search_without_end(
    auth_client, dataset, policy, monkeypatch
):
    from model_hub.services import dataset_public_link

    monkeypatch.setattr(dataset_public_link, "VISITOR_SEARCHES", 2)
    monkeypatch.setattr(dataset_public_link, "LINK_SEARCHES", 3)
    link = _made(auth_client, dataset)

    def search(address):
        return APIClient().get(
            f"/tracer/shared/{link['token']}/",
            {"search": "question"},
            REMOTE_ADDR=address,
        )

    assert [search("198.51.100.1").status_code for _ in range(3)] == [200, 200, 429]
    # Another visitor still searches, until the link has had enough.
    assert [search("198.51.100.2").status_code for _ in range(2)] == [200, 429]
    refused = search("198.51.100.3")
    assert refused.status_code == 429
    assert 1 <= int(refused["Retry-After"]) <= 10
    # Reading the rows is not a search.
    assert _open(link).status_code == 200
    assert _open(link, page=1).status_code == 200


def test_the_page_is_read_only(auth_client, dataset, policy):
    link = _made(auth_client, dataset)
    url = f"/tracer/shared/{link['token']}/"
    for method in ("post", "put", "patch", "delete"):
        assert getattr(APIClient(), method)(url, {}, format="json").status_code in (
            401,
            403,
            405,
        )
    # It opens no other resource through the token either.
    assert APIClient().get(f"{url}traces/{uuid.uuid4()}/").status_code == 404
    assert (
        APIClient().get(f"{url}sidebar/", {"trace_id": str(uuid.uuid4())}).status_code
        == 404
    )


def test_openings_are_counted_once_per_visit(auth_client, dataset, policy):
    link = _made(auth_client, dataset)
    assert _listed(auth_client, dataset)[0]["views"] == 0
    _open(link)
    _open(link)
    _open(link, page=1)
    _open(link, search="question")

    listed = _listed(auth_client, dataset)[0]

    assert listed["views"] == 1
    assert listed["last_opened_at"]


@pytest.mark.parametrize(
    ("proxies", "views"),
    [
        # The proxy is not listed: its address is every visitor's.
        ("", 3),
        # It is listed: the visitor's address decides, whatever the browser says.
        ("10.0.0.0/8", 2),
    ],
)
def test_openings_of_several_visitors_behind_one_proxy(
    auth_client, dataset, policy, settings, proxies, views
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = proxies
    link = _made(auth_client, dataset)

    for address, browser in [
        ("198.51.100.1", "Firefox"),
        ("198.51.100.1", "Firefox"),
        ("198.51.100.1", "Chrome"),
        ("198.51.100.2", "Firefox"),
    ]:
        response = APIClient().get(
            f"/tracer/shared/{link['token']}/",
            REMOTE_ADDR="10.0.0.7",
            HTTP_X_FORWARDED_FOR=address,
            HTTP_USER_AGENT=browser,
        )
        assert response.status_code == 200

    assert _listed(auth_client, dataset)[0]["views"] == views


def test_made_up_headers_cannot_count_openings_without_end(
    auth_client, dataset, policy, settings, monkeypatch
):
    from model_hub.services import dataset_public_link

    monkeypatch.setattr(dataset_public_link, "LINK_OPENS_PER_MINUTE", 2)
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    link = _made(auth_client, dataset)

    for n in range(4):
        response = APIClient().get(
            f"/tracer/shared/{link['token']}/", HTTP_X_FORWARDED_FOR=f"made-up-{n}"
        )
        # The page itself still opens.
        assert response.status_code == 200

    assert _listed(auth_client, dataset)[0]["views"] == 2


# ---- when it closes ---------------------------------------------------------


def test_turning_a_link_off_closes_it_for_good(auth_client, dataset, policy):
    link = _made(auth_client, dataset)
    assert auth_client.delete(f"{LINKS}{link['id']}/").status_code == 200

    assert _open(link).status_code == 404
    listed = _listed(auth_client, dataset)[0]
    assert (listed["state"], listed["opens"]) == ("revoked", False)
    assert listed["revoked_at"]
    for change in (
        {"is_active": True},
        {"expires_at": None},
        {"access_type": "restricted"},
    ):
        response = auth_client.patch(f"{LINKS}{link['id']}/", change, format="json")
        assert response.status_code == 400, response.data
    assert _open(link).status_code == 404
    # A new link gets another address.
    assert _made(auth_client, dataset)["token"] != link["token"]


def test_a_live_link_cannot_be_changed_or_shared_by_email(auth_client, dataset, policy):
    link = _made(auth_client, dataset)
    response = auth_client.patch(
        f"{LINKS}{link['id']}/", {"expires_at": None}, format="json"
    )
    assert response.status_code == 400
    response = auth_client.post(
        f"{LINKS}{link['id']}/access/", {"emails": ["a@example.test"]}, format="json"
    )
    assert response.status_code == 400
    stored = SharedLink.no_workspace_objects.get(pk=link["id"])
    assert stored.expires_at is not None
    assert not stored.access_list.exists()


def test_a_deleted_dataset_or_workspace_answers_not_found(
    auth_client, dataset, policy, workspace
):
    link = _made(auth_client, dataset)
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(deleted=True)
    assert _open(link).status_code == 404
    Dataset.all_objects.filter(pk=dataset.pk).update(deleted=False)
    assert _open(link).status_code == 200
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)
    assert _open(link).status_code == 404


def test_the_workspace_policy_closes_and_reopens_links(auth_client, dataset, policy):
    link = _made(auth_client, dataset)
    url = f"/model-hub/workspaces/{policy.workspace_id}/sharing-policy/"
    held = auth_client.put(url, {"public_links": False}, format="json")

    assert held.json()["active_links"] == 1
    assert _open(link).status_code == 404
    assert _listed(auth_client, dataset)[0]["opens"] is False
    # A rename changes display_name only.
    Workspace.no_workspace_objects.filter(pk=policy.workspace_id).update(
        display_name="Renamed"
    )
    refused = _create(auth_client, dataset)
    assert refused.status_code == 403
    assert refused.data["error"] == "Public links are off for Renamed."

    auth_client.put(url, {"public_links": True}, format="json")
    assert _open(link).status_code == 200


def test_an_expired_link_says_so(auth_client, dataset, policy):
    link = _made(auth_client, dataset, expires_in_days=30)
    stored = SharedLink.no_workspace_objects.filter(pk=link["id"])
    stored.update(created_at=timezone.now() - timedelta(days=5))
    assert _open(link).status_code == 200

    # A lower longest time closes the links made before it sooner.
    WorkspaceSharingPolicy.objects.filter(pk=policy.pk).update(max_days=3)
    assert _open(link).status_code == 410
    listed = _listed(auth_client, dataset)[0]
    assert (listed["state"], listed["opens"]) == ("expired", False)
    assert listed["expires_at"] < listed["expires_at_requested"]

    WorkspaceSharingPolicy.objects.filter(pk=policy.pk).update(max_days=30)
    stored.update(expires_at=timezone.now() - timedelta(minutes=1))
    assert _open(link).status_code == 410
    # The dataset can be shared again.
    assert _made(auth_client, dataset)["state"] == "active"


# ---- who may make one -------------------------------------------------------


def test_the_new_link_has_the_fields_the_dialog_shows(auth_client, dataset, policy):
    link = _made(auth_client, dataset)

    assert link["url_path"] == f"/shared/{link['token']}"
    assert link["version"] == "latest"
    assert link["include"] == {"rows": True, "experiments": False, "feedback": False}
    assert (link["views"], link["revoked_at"], link["state"], link["opens"]) == (
        0,
        None,
        "active",
        True,
    )
    assert _listed(auth_client, dataset)[0]["url_path"] == link["url_path"]
    created = AuditLog.no_workspace_objects.get(action="dataset.public_link_created")
    assert created.target_id == dataset.pk
    assert link["token"] not in json.dumps(created.changes)


def test_a_dataset_has_one_open_link(auth_client, dataset, policy):
    _made(auth_client, dataset)
    second = _create(auth_client, dataset)

    assert second.status_code == 409
    assert "already has a public link" in second.data["error"]
    assert len(_listed(auth_client, dataset)) == 1


@pytest.mark.parametrize(
    "over",
    [
        {"expires_in_days": 31},
        {"expires_in_days": 0},
        {"expires_in_days": None},
        {"access_type": "restricted"},
        {"column_ids": []},
        {"column_ids": None},
        {"version": "frozen"},
        {"include": {"rows": True, "experiments": True}},
        {"include": {"rows": True, "feedback": True}},
        {"include": {"rows": False}},
        {"expires_at": None},
        {"emails": ["a@example.test"]},
        {"resource_id": "not-an-id"},
    ],
)
def test_a_request_the_page_does_not_serve_is_refused(
    auth_client, dataset, policy, over
):
    response = _create(auth_client, dataset, **over)

    assert response.status_code == 400, response.data
    assert _listed(auth_client, dataset) == []


def test_a_link_with_more_columns_than_a_page_shows_is_refused(
    auth_client, dataset, policy
):
    from model_hub.services.dataset_public_link import MAX_COLUMNS

    wide = Column.no_workspace_objects.bulk_create(
        [
            Column(dataset=dataset, name=f"c{n}", data_type="text", source="OTHERS")
            for n in range(MAX_COLUMNS + 1)
        ]
    )
    ids = [str(column.pk) for column in wide]

    refused = _create(auth_client, dataset, column_ids=ids)
    assert refused.status_code == 400, refused.data
    assert f"at most {MAX_COLUMNS} columns" in refused.data["error"]
    assert _listed(auth_client, dataset) == []

    # The widest link that is made also opens.
    opened = _open(_made(auth_client, dataset, column_ids=ids[1:]))
    assert opened.status_code == 200, opened.data
    assert len(opened.data["data"]["columns"]) == MAX_COLUMNS


def test_a_link_cannot_outlast_the_policy(auth_client, dataset, policy):
    WorkspaceSharingPolicy.objects.filter(pk=policy.pk).update(max_days=3)

    assert _create(auth_client, dataset, expires_in_days=7).status_code == 400
    assert _create(auth_client, dataset, expires_in_days=3).status_code == 201


def test_without_a_policy_no_link_is_made(auth_client, dataset):
    assert _create(auth_client, dataset).status_code == 403


@pytest.mark.parametrize(
    ("org_level", "workspace_level", "role"),
    [
        (Level.MEMBER, Level.WORKSPACE_MEMBER, "Member"),
        (Level.OPERATOR, Level.WORKSPACE_OPERATOR, "Operator"),
        (Level.VIEWER, Level.WORKSPACE_VIEWER, "Viewer"),
    ],
)
def test_other_members_neither_make_nor_see_links(
    auth_client, person, dataset, policy, org_level, workspace_level, role
):
    client = person(org_level, workspace_level, role)
    assert _create(client, dataset).status_code == 403
    link = _made(auth_client, dataset)

    # The address opens rows that the dataset's own access may deny them.
    assert _listed(client, dataset) == []
    assert client.get(f"{LINKS}{link['id']}/").status_code == 404
    assert client.delete(f"{LINKS}{link['id']}/").status_code in (403, 404)
    assert _open(link).status_code == 200


def test_a_workspace_admin_may_make_one(person, dataset, policy):
    client = person(Level.MEMBER, Level.WORKSPACE_ADMIN, "Admin")
    assert _create(client, dataset).status_code == 201


def test_an_api_key_cannot_make_one(dataset, policy, user, workspace):
    key = OrgApiKey.no_workspace_objects.create(
        name="Loader",
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    assert _create(client, dataset).status_code in (401, 403)
    assert not SharedLink.no_workspace_objects.filter(resource_type="dataset").exists()


def test_another_tenant_or_workspace_is_not_found(auth_client, policy, workspace, user):
    other = make_tenant("public-link")
    assert _create(auth_client, other["dataset"]).status_code == 404

    second = Workspace.no_workspace_objects.create(
        name="Second", organization=workspace.organization, created_by=user
    )
    hidden = Dataset.no_workspace_objects.create(
        name="Elsewhere", organization=workspace.organization, workspace=second
    )
    refused = _create(auth_client, hidden, column_ids=[str(uuid.uuid4())])
    assert refused.status_code == 404

    WorkspaceSharingPolicy.objects.create(
        workspace=other["workspace"], public_links=True
    )
    foreign = make_client(other)
    link = _made(foreign, other["dataset"])
    assert auth_client.get(f"{LINKS}{link['id']}/").status_code == 404
    assert auth_client.delete(f"{LINKS}{link['id']}/").status_code == 404


def test_a_dataset_without_a_workspace_is_shared_from_the_default_one(
    auth_client, dataset, policy
):
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(workspace=None)

    assert _open(_made(auth_client, dataset)).status_code == 200
