"""Assignment routes persist the dialog and pill contracts within one workspace."""

import uuid

import pytest
from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.experiments import ExperimentRun
from model_hub.services.experiment_run_writes import pin_run_plan
from model_hub.tests.test_dataset_stars import _login_client, _workspace_actor
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db
DUE = "2020-01-01T00:00:00Z"


def url(actor, assignment_id=None):
    base = f"/model-hub/datasets/{actor['dataset'].id}/assignments/"
    return base + (f"{assignment_id}/" if assignment_id else "")


def person(actor):
    return {"id": str(actor["user"].id), "name": actor["user"].name}


def records():
    return apps.get_model("model_hub", "DatasetCollabAssignment").objects


@pytest.fixture
def actors(settings):
    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
    ]
    owner, foreign = _tenant("assign-owner"), _tenant("assign-foreign")
    member = _workspace_actor(owner, OrganizationRoles.MEMBER, Level.MEMBER)
    viewer = _workspace_actor(owner, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER)
    people = {"owner": owner, "member": member, "viewer": viewer, "foreign": foreign}
    clients = {key: _login_client(value) for key, value in people.items()}
    yield people, clients
    clear_workspace_context()


def create(actor, client, **extra):
    body = {
        "row_ids": [str(actor["rows"][0].id)],
        "assignee_id": str(actor["user"].id),
        **extra,
    }
    response = client.post(url(actor), body, format="json")
    assert response.status_code == 201, response.content
    assert response.data["status"] is True
    return response.data["result"]


def read(actor, client, **params):
    response = client.get(url(actor), params)
    assert response.status_code == 200, response.content
    assert response.data["status"] is True
    return response.data["result"]


def patch(actor, client, record, body):
    response = client.patch(url(actor, record["id"]), body, format="json")
    assert response.status_code == 200, response.content
    return response.data["result"]


def test_list_empty_contract_and_members(actors):
    people, clients = actors
    owner = people["owner"]
    result = read(owner, clients["owner"])
    members = sorted(
        [
            {
                **person(people[key]),
                "email": people[key]["user"].email,
                "can_view": True,
            }
            for key in ("owner", "member", "viewer")
        ],
        key=lambda value: (value["name"], value["id"]),
    )
    assert result == {
        "assignments": [],
        "row_ids": [],
        "counts": {"open": 0, "overdue": 0, "done": 0, "unassigned": 2},
        "open_rows": 0,
        "people": [],
        "limits": {"max_rows": 500},
        "members": members,
        "me": {**person(owner), "perms": {"view": True, "edit": True}},
    }
    assert read(owner, clients["viewer"])["me"] == {
        **person(people["viewer"]),
        "perms": {"view": True, "edit": False},
    }


def test_create_exact_payload_deduplicates_and_moves_in_place(actors):
    people, clients = actors
    owner, member = people["owner"], people["member"]
    client = clients["owner"]
    row_id = str(owner["rows"][0].id)
    result = create(
        owner, client, row_ids=[row_id, row_id], note="  Review  ", due_at=DUE
    )
    record = result["assignments"][0]
    assert uuid.UUID(record["id"])
    assert result["batch_id"].startswith("asgb:")
    assert parse_datetime(record["created_at"]) is not None
    assert result == {
        "created": 1,
        "moved": [],
        "assignments": [record],
        "batch_id": record["batch_id"],
    }
    assert record == {
        "id": record["id"],
        "dataset_id": str(owner["dataset"].id),
        "row_id": row_id,
        "example_id": None,
        "run_id": None,
        "assignee": person(owner),
        "assigned_by": person(owner),
        "note": "Review",
        "due_at": DUE,
        "status": "open",
        "batch_id": result["batch_id"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "done_at": None,
        "done_by": None,
    }
    assert read(owner, client)["assignments"] == [record]
    stored = records().get(pk=record["id"])
    assert stored.note == "Review"
    assert stored.due_at == parse_datetime(DUE)
    moved = create(owner, client, assignee_id=str(member["user"].id))
    assert moved["created"] == 1
    assert moved["moved"] == [{"row_id": row_id, "from": person(owner)}]
    assert moved["assignments"][0]["id"] == record["id"]
    assert moved["assignments"][0]["assignee"] == person(member)
    assert records().count() == 1


def test_patch_status_due_reassign_and_unassign_persist(actors):
    people, clients = actors
    owner, member = people["owner"], people["member"]
    client = clients["owner"]
    record = create(owner, client)["assignments"][0]
    done = patch(owner, client, record, {"status": "done"})["assignment"]
    assert done["status"] == "done"
    assert done["done_by"] == person(owner)
    assert parse_datetime(done["done_at"]) is not None
    assert read(owner, client)["assignments"] == []
    assert read(owner, client, status="done")["assignments"] == [done]
    reopened = patch(owner, client, record, {"status": "open"})["assignment"]
    assert (reopened["status"], reopened["done_at"], reopened["done_by"]) == (
        "open",
        None,
        None,
    )
    due = patch(owner, client, record, {"due_at": DUE})["assignment"]
    assert due["due_at"] == DUE
    assert (
        patch(owner, client, record, {"due_at": None})["assignment"]["due_at"] is None
    )
    reassigned = patch(owner, client, record, {"assignee_id": str(member["user"].id)})
    assert reassigned["assignment"]["assignee"] == person(member)
    assert reassigned["reassigned"] == {
        **person(member),
        "email": member["user"].email,
        "can_view": True,
    }
    assert read(owner, client)["assignments"] == [reassigned["assignment"]]
    removed = patch(owner, client, record, {"unassign": True})
    assert removed == {
        "assignment": None,
        "unassigned": True,
        "removed": reassigned["assignment"],
    }
    assert read(owner, client)["assignments"] == []
    assert records().count() == 0


@pytest.mark.parametrize("dataset_scope", ["default", "legacy", "non_default"])
def test_mutations_lock_only_the_dataset_in_each_workspace_scope(actors, dataset_scope):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    workspace = owner["workspace"]
    if dataset_scope == "legacy":
        Dataset.no_workspace_objects.filter(pk=owner["dataset"].pk).update(
            workspace=None,
        )
    elif dataset_scope == "non_default":
        workspace = Workspace.no_workspace_objects.create(
            name="assignment-lock-workspace",
            organization=owner["org"],
            created_by=owner["user"],
            is_default=False,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=owner["user"],
            workspace=workspace,
            defaults={
                "role": "workspace_admin",
                "level": Level.OWNER,
                "is_active": True,
                "organization_membership": (
                    OrganizationMembership.no_workspace_objects.get(
                        user=owner["user"],
                        organization=owner["org"],
                    )
                ),
            },
        )
        Dataset.no_workspace_objects.filter(pk=owner["dataset"].pk).update(
            workspace=workspace,
        )
        client = _login_client({**owner, "workspace": workspace})
    assert workspace.is_default is (dataset_scope != "non_default")
    assert Dataset.no_workspace_objects.get(pk=owner["dataset"].pk).workspace_id == (
        None if dataset_scope == "legacy" else workspace.pk
    )
    # Execute real POST/PATCH SQL, including the default-workspace outer join.
    with CaptureQueriesContext(connection) as queries:
        record = create(owner, client)["assignments"][0]
        updated = patch(owner, client, record, {"due_at": DUE})["assignment"]
    # A later request resets Django's query log; retain the mutation SQL now.
    mutation_queries = list(queries.captured_queries)
    assert updated["id"] == record["id"]
    assert updated["due_at"] == DUE
    assert read(owner, client)["assignments"] == [updated]
    assert records().get(pk=record["id"]).due_at == parse_datetime(DUE)
    if connection.vendor == "postgresql":
        table = connection.ops.quote_name(Dataset._meta.db_table)
        locks = [
            q["sql"]
            for q in mutation_queries
            if "FOR UPDATE" in q["sql"] and f"FROM {table}" in q["sql"]
        ]
        assert len(locks) == 2
        assert [sql.partition(" FOR UPDATE OF ")[2] for sql in locks] == [table, table]
        if dataset_scope != "non_default":
            assert all("LEFT OUTER JOIN" in sql for sql in locks)


def run_for(actor, native=False):
    version = DatasetVersion.no_workspace_objects.create(dataset=actor["dataset"])
    example = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        legacy_row=None if native else actor["rows"][0],
        example_id=DatasetVersionItem.example_id_for_legacy_row(actor["rows"][0].id),
    )
    run = ExperimentRun.no_workspace_objects.create(dataset_version=version)
    pin_run_plan(
        run_id=run.id,
        organization_id=actor["org"].id,
        workspace_id=actor["workspace"].id,
        expected_items=[(example.example_id, 1)],
    )
    return run


def run_body(run):
    example = DatasetVersionItem.no_workspace_objects.get(
        dataset_version=run.dataset_version,
    )
    return {"run_id": str(run.id), "row_ids": [str(example.example_id)]}


def test_run_scope_and_summary_counts_distinguish_rows_from_assignments(actors):
    people, clients = actors
    owner = people["owner"]
    client = clients["owner"]
    run = run_for(owner)
    row = create(owner, client, due_at=DUE)["assignments"][0]
    result = create(owner, client, **run_body(run))["assignments"][0]
    summary = read(owner, client)
    assert summary["assignments"] == [row, result]
    assert summary["counts"] == {
        "open": 2,
        "overdue": 1,
        "done": 0,
        "unassigned": 1,
    }
    assert summary["open_rows"] == 1
    assert summary["row_ids"] == [row["row_id"]]
    assert summary["people"] == [{**person(owner), "open": 2, "rows": 1}]
    assert read(owner, client, run_id="")["assignments"] == [row]
    assert read(owner, client, run_id=str(run.id))["assignments"] == [result]
    assert read(owner, client, assignee="me")["assignments"] == [row, result]
    assert (
        read(owner, client, assignee=str(people["member"]["user"].id))["assignments"]
        == []
    )
    nobody = read(owner, client, assignee="nobody")
    assert nobody["assignments"] == []
    assert nobody["row_ids"] == [str(owner["rows"][1].id)]
    assert read(owner, client, status="unknown")["assignments"] == [row, result]


@pytest.mark.parametrize("method", ["get", "post", "patch"])
def test_other_tenant_and_missing_dataset_are_not_found(actors, method):
    people, clients = actors
    owner = people["owner"]
    record = create(owner, clients["owner"])["assignments"][0]
    endpoint = url(owner, record["id"] if method == "patch" else None)
    response = getattr(clients["foreign"], method)(
        endpoint,
        {"status": "done"} if method == "patch" else {},
        format="json",
    )
    assert response.status_code == 404, response.content
    assert response.data["result"] == "Dataset not found"
    assert read(owner, clients["owner"])["assignments"] == [record]


def test_sibling_workspace_and_foreign_assignment_are_not_found(actors):
    people, clients = actors
    owner = people["owner"]
    record = create(owner, clients["owner"])["assignments"][0]
    sibling = Workspace.no_workspace_objects.create(
        name="assignment-sibling",
        organization=owner["org"],
        created_by=owner["user"],
    )
    client = _login_client({**owner, "workspace": sibling})
    for method in ("get", "post", "patch"):
        response = getattr(client, method)(
            url(owner, record["id"] if method == "patch" else None),
            {"status": "done"} if method == "patch" else {},
            format="json",
        )
        assert response.status_code == 404
    response = clients["foreign"].patch(
        url(people["foreign"], record["id"]),
        {"status": "done"},
        format="json",
    )
    assert response.status_code == 404
    assert response.data["result"] == "Assignment not found"


def test_viewer_can_only_complete_their_own_assignment(actors):
    people, clients = actors
    owner, viewer = people["owner"], people["viewer"]
    client = clients["viewer"]
    record = create(owner, clients["owner"], assignee_id=str(viewer["user"].id))[
        "assignments"
    ][0]
    refused = client.post(
        url(owner),
        {
            "row_ids": [str(owner["rows"][1].id)],
            "assignee_id": str(viewer["user"].id),
        },
        format="json",
    )
    assert refused.status_code == 403
    for body in (
        {"due_at": DUE},
        {"unassign": True},
        {"assignee_id": str(owner["user"].id)},
        {"status": "done", "due_at": DUE},
    ):
        response = client.patch(url(owner, record["id"]), body, format="json")
        assert response.status_code == 403, response.content
        assert response.data["result"] == (
            "You need edit access to this dataset to change assignments."
        )
    done = patch(owner, client, record, {"status": "done"})["assignment"]
    assert done["done_by"] == person(viewer)
    reopened = patch(owner, client, record, {"status": "open"})["assignment"]
    assert reopened["status"] == "open"
    other = create(owner, clients["owner"], row_ids=[str(owner["rows"][1].id)])[
        "assignments"
    ][0]
    denied = client.patch(url(owner, other["id"]), {"status": "done"}, format="json")
    assert denied.status_code == 403
    assert denied.data["result"] == (
        "Only the assignee or an editor can mark this done."
    )
    assert records().get(pk=other["id"]).status == "open"


@pytest.mark.parametrize(
    "body,message",
    [
        ({"row_ids": []}, "Pick at least one row."),
        (
            {"row_ids": [str(uuid.uuid4())]},
            "Some of those rows aren't in this dataset.",
        ),
        (
            {"row_ids": [str(uuid.uuid4()) for _ in range(501)]},
            "Assign up to 500 rows at a time.",
        ),
        ({"assignee_id": str(uuid.uuid4())}, "Pick a member of this workspace."),
        ({"due_at": "not-a-date"}, "That due date isn't a date."),
        ({"run_id": str(uuid.uuid4())}, "That run doesn't exist."),
        ({"unexpected": True}, "Unknown field."),
    ],
)
def test_invalid_create_is_atomic(actors, body, message):
    people, clients = actors
    owner = people["owner"]
    existing = create(owner, clients["owner"])["assignments"][0]
    response = clients["owner"].post(
        url(owner),
        {
            "row_ids": [str(owner["rows"][0].id)],
            "assignee_id": str(owner["user"].id),
            **body,
        },
        format="json",
    )
    assert response.status_code == 400, response.content
    assert response.data["result"] == message
    assert read(owner, clients["owner"])["assignments"] == [existing]


@pytest.mark.parametrize(
    "body,message",
    [
        ({}, "Nothing to change."),
        ({"unassign": False}, "Nothing to change."),
        ({"status": "invalid"}, "Unknown status."),
        ({"due_at": "invalid"}, "That due date isn't a date."),
        ({"assignee_id": str(uuid.uuid4())}, "Pick a member of this workspace."),
        ({"unexpected": True}, "Unknown field."),
    ],
)
def test_invalid_patch_is_atomic(actors, body, message):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    record = create(owner, client)["assignments"][0]
    response = client.patch(url(owner, record["id"]), body, format="json")
    assert response.status_code == 400, response.content
    assert response.data["result"] == message
    assert read(owner, client)["assignments"] == [record]


def test_membership_and_row_run_provenance_are_checked(actors):
    people, clients = actors
    owner, member, foreign = people["owner"], people["member"], people["foreign"]
    client = clients["owner"]
    create(owner, client)
    local_run, foreign_run = run_for(owner), run_for(foreign)
    invalid = [
        (
            {"row_ids": [str(foreign["rows"][0].id)]},
            "Some of those rows aren't in this dataset.",
        ),
        ({"assignee_id": str(foreign["user"].id)}, "Pick a member of this workspace."),
        ({"run_id": str(foreign_run.id)}, "That run doesn't exist."),
        (
            {"run_id": str(local_run.id), "row_ids": [str(owner["rows"][1].id)]},
            "Some of those rows aren't in this dataset.",
        ),
    ]
    WorkspaceMembership.no_workspace_objects.filter(
        user=member["user"],
        workspace=owner["workspace"],
    ).update(is_active=False)
    invalid.append(
        (
            {"assignee_id": str(member["user"].id)},
            f"{member['user'].name} can't view this dataset.",
        )
    )
    for body, message in invalid:
        response = client.post(
            url(owner),
            {
                "row_ids": [str(owner["rows"][0].id)],
                "assignee_id": str(owner["user"].id),
                **body,
            },
            format="json",
        )
        assert response.status_code == 400, response.content
        assert response.data["result"] == message
    OrganizationMembership.no_workspace_objects.filter(
        user=member["user"],
        organization=owner["org"],
    ).update(is_active=False)
    assert str(member["user"].id) not in {
        value["id"] for value in read(owner, client)["members"]
    }
    assert records().count() == 1


def test_reopen_conflict_preserves_completed_history(actors):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    first = create(owner, client)["assignments"][0]
    done = patch(owner, client, first, {"status": "done"})["assignment"]
    second = create(owner, client)["assignments"][0]
    assert second["id"] != first["id"]
    response = client.patch(url(owner, first["id"]), {"status": "open"}, format="json")
    assert response.status_code == 409
    assert response.data["result"] == "This row already has an open assignment."
    assert read(owner, client, status="all")["assignments"] == [done, second]


def test_deleted_rows_and_datasets_disappear_and_anonymous_is_refused(actors):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    create(owner, client)
    Row.no_workspace_objects.filter(pk=owner["rows"][0].id).update(deleted=True)
    assert read(owner, client)["assignments"] == []
    Dataset.no_workspace_objects.filter(pk=owner["dataset"].id).update(deleted=True)
    assert client.get(url(owner)).status_code == 404
    assert APIClient().get(url(owner)).status_code == 401


@pytest.mark.parametrize("on_run", [False, True])
def test_open_assignment_uniqueness_is_enforced_by_storage(actors, on_run):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    extra = run_body(run_for(owner)) if on_run else {}
    record = create(owner, client, **extra)["assignments"][0]
    stored = records().get(pk=record["id"])
    with pytest.raises(IntegrityError), transaction.atomic():
        records().create(
            dataset=stored.dataset,
            row=stored.row,
            run=stored.run,
            example_id=stored.example_id,
            assignee=stored.assignee,
            assigned_by=stored.assigned_by,
            batch_id=stored.batch_id,
        )
    assert records().count() == 1
    assert read(owner, client)["assignments"] == [record]


def test_member_can_assign_and_batch_refusal_changes_nothing(actors):
    people, clients = actors
    owner, member, client = people["owner"], people["member"], clients["member"]
    first = create(owner, client, assignee_id=str(member["user"].id))["assignments"][0]
    assert first["assigned_by"] == person(member)
    before = read(owner, client)["assignments"]
    response = client.post(
        url(owner),
        {
            "row_ids": [first["row_id"], str(uuid.uuid4())],
            "assignee_id": str(owner["user"].id),
            "note": "must not persist",
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.data["result"] == "Some of those rows aren't in this dataset."
    assert read(owner, client)["assignments"] == before
    for query in ({"unknown": "value"}, {"run_id": "not-a-uuid"}):
        response = client.get(url(owner), query)
        assert response.status_code == 400
        expected = "Unknown field." if "unknown" in query else "That run doesn't exist."
        assert response.data["result"] == expected


def test_deleted_run_is_hidden_and_cannot_be_assigned(actors):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    run = run_for(owner)
    create(owner, client, **run_body(run))
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(deleted=True)
    assert read(owner, client)["assignments"] == []
    response = client.post(
        url(owner),
        {
            "row_ids": [str(owner["rows"][0].id)],
            "assignee_id": str(owner["user"].id),
            "run_id": str(run.id),
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.data["result"] == "That run doesn't exist."
    assert records().count() == 1
