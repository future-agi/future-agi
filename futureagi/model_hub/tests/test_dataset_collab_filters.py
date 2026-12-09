"""Live footer filters agree with persisted collaboration actions and row reads.

Requires the comment and assignment model, migration and route patches. Model
lookups stay inside tests so BASE's missing routes fail as HTTP 404, not imports.
"""

import json
import uuid

import pytest
from django.apps import apps
from rest_framework.exceptions import ValidationError

from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Row
from model_hub.models.experiments import ExperimentRun
from model_hub.services.dataset_failed_filters import validate_read_columns
from model_hub.tests.test_dataset_stars import _login_client, _workspace_actor
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db
COMMENTS = "system:open_comments"
ASSIGNED = "system:assigned_to"


@pytest.fixture
def actors():
    owner, foreign = _tenant("filter-owner"), _tenant("filter-foreign")
    owner["rows"].append(
        Row.no_workspace_objects.create(dataset=owner["dataset"], order=2)
    )
    member = _workspace_actor(owner, OrganizationRoles.MEMBER, Level.MEMBER)
    viewer = _workspace_actor(owner, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER)
    people = {"owner": owner, "foreign": foreign, "member": member, "viewer": viewer}
    clients = {name: _login_client(actor) for name, actor in people.items()}
    yield people, clients
    clear_workspace_context()


def item(key, values, op="in", kind="categorical"):
    return {
        "column_id": key,
        "filter_config": {
            "filter_type": kind,
            "filter_op": op,
            "filter_value": values,
        },
    }


def root(actor):
    return f"/model-hub/develops/{actor['dataset'].id}"


def comments_url(actor, row, comment=None):
    path = f"/model-hub/datasets/{actor['dataset'].id}/rows/{row.id}/comments/"
    return path + (f"{comment['id']}/" if comment else "")


def assignments_url(actor, assignment=None):
    path = f"/model-hub/datasets/{actor['dataset'].id}/assignments/"
    return path + (f"{assignment['id']}/" if assignment else "")


def post_comment(actor, client, row, **data):
    response = client.post(
        comments_url(actor, row), {"body": "Review this", **data}, format="json"
    )
    assert response.status_code == 201, response.content
    assert response.json()["status"] is True
    return response.json()["result"]


def assign(actor, client, row, who, **data):
    row_id = row.id
    if data.get("run_id"):
        # Results assignments use the immutable example, not its legacy row ID.
        run = ExperimentRun.no_workspace_objects.get(pk=data["run_id"])
        row_id = DatasetVersionItem.no_workspace_objects.get(
            dataset_version_id=run.dataset_version_id,
            legacy_row=row,
        ).example_id
    response = client.post(
        assignments_url(actor),
        {"row_ids": [str(row_id)], "assignee_id": str(who["user"].id), **data},
        format="json",
    )
    assert response.status_code == 201, response.content
    assert response.json()["result"]["created"] == 1
    return response.json()["result"]["assignments"][0]


def run_for(actor, row):
    version = DatasetVersion.no_workspace_objects.create(
        dataset=actor["dataset"],
        organization=actor["org"],
        workspace=actor["workspace"],
    )
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        legacy_row=row,
    )
    return ExperimentRun.no_workspace_objects.create(dataset_version=version)


def assert_population(actor, client, filters, expected):
    for direction in ("ascending", "descending"):
        indices = expected if direction == "ascending" else list(reversed(expected))
        ids = [str(actor["rows"][index].id) for index in indices]
        sort = [{"column_id": "system:order", "type": direction}]
        response = client.get(
            f"{root(actor)}/get-dataset-table/",
            {"filters": json.dumps(filters), "sort": json.dumps(sort)},
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert [row["row_id"] for row in result["table"]] == ids
        assert result["metadata"]["total_rows"] == len(ids)
        assert result["metadata"]["has_more"] is False
        for offset, row_id in enumerate(ids):
            response = client.post(
                f"{root(actor)}/get-row-data/",
                {"row_id": row_id, "filters": filters, "sort": sort},
                format="json",
            )
            assert response.status_code == 200, response.content
            result = response.json()["result"]
            assert result["current"]["row_id"] == row_id
            assert result["next"]["row_id"] == ids[offset + 1 :]
        excluded = next((row for row in actor["rows"] if str(row.id) not in ids), None)
        if excluded is not None:
            response = client.post(
                f"{root(actor)}/get-row-data/",
                {"row_id": str(excluded.id), "filters": filters},
                format="json",
            )
            assert response.status_code == 404, response.content


def test_comment_footer_views_follow_posts_resolution_and_deletion(actors):
    people, clients = actors
    owner, member = people["owner"], people["member"]
    client = clients["owner"]
    first, second, third = owner["rows"]
    mention = f"@[Me](user:{owner['user'].id})"
    thread = post_comment(owner, client, first, body=mention)
    other = post_comment(owner, client, second)
    post_comment(
        owner,
        client,
        second,
        parent_id=other["id"],
        body=f"@[Member](user:{member['user'].id})",
    )
    run = run_for(owner, third)
    result_thread = post_comment(owner, client, third, run_id=str(run.id))
    assert_population(owner, client, [item(COMMENTS, ["open"])], [0, 1, 2])
    assert_population(owner, client, [item(COMMENTS, ["mentions_me"])], [0])
    assert_population(owner, clients["member"], [item(COMMENTS, ["mentions_me"])], [1])
    response = client.patch(
        comments_url(owner, first, thread), {"resolved": True}, format="json"
    )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["resolved"] is True
    assert_population(owner, client, [item(COMMENTS, ["open"])], [1, 2])
    assert_population(owner, client, [item(COMMENTS, ["mentions_me"])], [0])
    # The prototype gives mentions precedence when a panel names both values.
    assert_population(owner, client, [item(COMMENTS, ["open", "mentions_me"])], [0])
    response = client.delete(comments_url(owner, third, result_thread))
    assert response.status_code == 200, response.content
    assert_population(owner, client, [item(COMMENTS, ["open"])], [1])
    records = apps.get_model("model_hub", "DatasetRowComment").objects
    assert records.get(pk=thread["id"]).payload["resolved"] is True
    assert records.get(pk=result_thread["id"]).payload["deleted"] is True


def test_reply_mentions_survive_a_deleted_root_without_an_open_thread(actors):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    row = owner["rows"][0]
    thread = post_comment(owner, client, row)
    reply = post_comment(
        owner,
        client,
        row,
        parent_id=thread["id"],
        body=f"@[Me](user:{owner['user'].id})",
    )
    assert client.delete(comments_url(owner, row, thread)).status_code == 200
    assert_population(owner, client, [item(COMMENTS, ["open"])], [])
    assert_population(owner, client, [item(COMMENTS, ["mentions_me"])], [0])
    assert client.delete(comments_url(owner, row, reply)).status_code == 200
    assert_population(owner, client, [item(COMMENTS, ["mentions_me"])], [])


def test_assignment_footer_views_follow_assignment_changes(actors):
    people, clients = actors
    owner, member = people["owner"], people["member"]
    client = clients["owner"]
    first, second, third = owner["rows"]
    mine = assign(owner, client, first, owner)
    theirs = assign(owner, client, second, member)
    run = run_for(owner, third)
    result = assign(owner, client, third, owner, run_id=str(run.id))
    # Several assignments on one row must never duplicate rows or counts.
    assign(owner, client, third, owner)
    for who, expected in (("me", [0, 2]), ("anyone", [0, 1, 2]), ("nobody", [])):
        assert_population(owner, client, [item(ASSIGNED, [who])], expected)
    assert_population(owner, client, [item(ASSIGNED, [str(member["user"].id)])], [1])
    assert_population(owner, clients["member"], [item(ASSIGNED, ["me"])], [1])
    response = client.patch(
        assignments_url(owner, mine), {"status": "done"}, format="json"
    )
    assert response.status_code == 200, response.content
    assert_population(owner, client, [item(ASSIGNED, ["me"])], [2])
    assert_population(owner, client, [item(ASSIGNED, ["nobody"])], [0])
    assert_population(owner, client, [item(ASSIGNED, ["me", "nobody"])], [0, 2])
    assert_population(owner, client, [item(ASSIGNED, ["anyone", "nobody"])], [0, 1, 2])
    response = client.patch(
        assignments_url(owner, theirs),
        {"assignee_id": str(owner["user"].id)},
        format="json",
    )
    assert response.status_code == 200, response.content
    assert_population(owner, clients["member"], [item(ASSIGNED, ["me"])], [])
    assert_population(owner, client, [item(ASSIGNED, ["me"])], [1, 2])
    response = client.patch(
        assignments_url(owner, result), {"unassign": True}, format="json"
    )
    assert response.status_code == 200, response.content
    assert_population(owner, client, [item(ASSIGNED, ["me"])], [1, 2])
    records = apps.get_model("model_hub", "DatasetCollabAssignment").objects
    assert records.get(pk=mine["id"]).status == "done"
    assert records.get(pk=theirs["id"]).assignee["id"] == str(owner["user"].id)
    assert records.filter(pk=result["id"]).exists() is False


@pytest.mark.parametrize("key,values", [(COMMENTS, ["open"]), (ASSIGNED, ["me"])])
def test_filters_intersect_columns_and_paginate_after_matching(actors, key, values):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    for row in (owner["rows"][0], owner["rows"][2]):
        post_comment(owner, client, row)
        assign(owner, client, row, owner)
    filters = [item(key, values)]
    for page, index in enumerate((0, 2)):
        response = client.get(
            f"{root(owner)}/get-dataset-table/",
            {
                "filters": json.dumps(filters),
                "page_size": 1,
                "current_page_index": page,
            },
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert [row["row_id"] for row in result["table"]] == [
            str(owner["rows"][index].id)
        ]
        assert result["metadata"]["total_rows"] == 2
        assert result["metadata"]["has_more"] is (page == 0)
    column_filter = item(str(owner["column"].id), "a-value-0", "equals", "text")
    Cell.no_workspace_objects.filter(pk=owner["cells"][0].id).update(value="a-value-0")
    for combined in ([*filters, column_filter], [column_filter, *filters]):
        assert_population(owner, client, combined, [0])


@pytest.mark.parametrize("key,values", [(COMMENTS, ["open"]), (ASSIGNED, ["me"])])
@pytest.mark.parametrize(
    "op,kind",
    [
        ("in", "text"),
        ("not_in", "text"),
        ("equals", "text"),
        ("not_equals", "text"),
    ],
)
def test_panel_and_legacy_operators_keep_or_drop_the_same_rows(
    actors,
    key,
    values,
    op,
    kind,
):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    post_comment(owner, client, owner["rows"][0])
    assign(owner, client, owner["rows"][0], owner)
    value = values[0] if op in ("equals", "not_equals") else values
    expected = [1, 2] if op.startswith("not_") else [0]
    assert_population(owner, client, [item(key, value, op, kind)], expected)


def test_deleted_rows_and_foreign_records_never_enter_filter_results(actors):
    people, clients = actors
    owner, foreign = people["owner"], people["foreign"]
    client = clients["owner"]
    post_comment(owner, client, owner["rows"][0])
    assign(owner, client, owner["rows"][0], owner)
    post_comment(foreign, clients["foreign"], foreign["rows"][0])
    assign(foreign, clients["foreign"], foreign["rows"][0], foreign)
    # Corrupt links cannot borrow a row from a different dataset or tenant.
    records = apps.get_model("model_hub", "DatasetCollabAssignment").objects
    records.create(
        dataset=foreign["dataset"],
        row=owner["rows"][1],
        assignee={"id": str(owner["user"].id)},
        assigned_by={},
        batch_id="foreign",
    )
    Row.all_objects.filter(pk=owner["rows"][0].id).update(deleted=True)
    assert_population(owner, client, [item(COMMENTS, ["open"])], [])
    assert_population(owner, client, [item(ASSIGNED, ["anyone"])], [])
    assert_population(owner, client, [item(ASSIGNED, ["nobody"])], [1, 2])


@pytest.mark.parametrize("hidden_by", ["run", "version", "foreign"])
def test_assignment_filters_ignore_unavailable_result_runs(actors, hidden_by):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    row = owner["rows"][0]
    run = run_for(owner, row)
    assignment = assign(owner, client, row, owner, run_id=str(run.id))
    assert_population(owner, client, [item(ASSIGNED, ["me"])], [0])
    if hidden_by == "run":
        ExperimentRun.all_objects.filter(pk=run.pk).update(deleted=True)
    elif hidden_by == "version":
        DatasetVersion.all_objects.filter(pk=run.dataset_version_id).update(
            deleted=True
        )
    else:
        foreign_run = run_for(people["foreign"], people["foreign"]["rows"][0])
        apps.get_model("model_hub", "DatasetCollabAssignment").objects.filter(
            pk=assignment["id"]
        ).update(run=foreign_run)
    assert_population(owner, client, [item(ASSIGNED, ["me"])], [])
    assert_population(owner, client, [item(ASSIGNED, ["nobody"])], [0, 1, 2])


@pytest.mark.parametrize("hidden_by", ["organization", "workspace"])
def test_both_readers_refuse_inaccessible_datasets(actors, hidden_by):
    people, clients = actors
    owner = people["owner"]
    client = clients["foreign"]
    if hidden_by == "workspace":
        sibling = Workspace.no_workspace_objects.create(
            name="filter-sibling",
            organization=owner["org"],
            created_by=owner["user"],
        )
        client = _login_client({**owner, "workspace": sibling})
    filters = [item(COMMENTS, ["open"])]
    table = client.get(
        f"{root(owner)}/get-dataset-table/", {"filters": json.dumps(filters)}
    )
    assert table.status_code == 404, table.content
    detail = client.post(
        f"{root(owner)}/get-row-data/",
        {"row_id": str(owner["rows"][0].id), "filters": filters},
        format="json",
    )
    assert detail.status_code == 404, detail.content


def test_viewers_can_read_personal_filters_without_gaining_write_access(actors):
    people, clients = actors
    owner, viewer = people["owner"], people["viewer"]
    row = owner["rows"][0]
    post_comment(
        owner, clients["owner"], row, body=f"@[Viewer](user:{viewer['user'].id})"
    )
    assign(owner, clients["owner"], row, viewer)
    assert_population(owner, clients["viewer"], [item(COMMENTS, ["mentions_me"])], [0])
    assert_population(owner, clients["viewer"], [item(ASSIGNED, ["me"])], [0])
    response = clients["viewer"].post(
        assignments_url(owner),
        {"row_ids": [str(row.id)], "assignee_id": str(owner["user"].id)},
        format="json",
    )
    assert response.status_code == 403, response.content
    assert_population(owner, clients["viewer"], [item(ASSIGNED, ["me"])], [0])


@pytest.mark.parametrize(
    "key,values,op,kind",
    [
        (COMMENTS, ["resolved"], "in", "categorical"),
        (COMMENTS, ["open", 1], "in", "categorical"),
        (COMMENTS, ["open"], "contains", "text"),
        (COMMENTS, True, "equals", "boolean"),
        (COMMENTS, [], "in", "categorical"),
        (ASSIGNED, ["not-a-user"], "in", "categorical"),
        (ASSIGNED, [None], "in", "categorical"),
        (ASSIGNED, ["me"] * 101, "in", "categorical"),
    ],
)
def test_malformed_collaboration_filters_are_rejected(key, values, op, kind):
    with pytest.raises(ValidationError) as caught:
        validate_read_columns([item(key, values, op, kind)], [], {})
    assert caught.value.detail == {"filters": "Invalid dataset collaboration filter."}


def test_unknown_identities_match_nothing_without_exposing_membership(actors):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    assign(owner, client, owner["rows"][0], owner)
    for identity in (str(uuid.uuid4()), str(people["foreign"]["user"].id)):
        assert_population(owner, client, [item(ASSIGNED, [identity])], [])
    assert_population(owner, client, [item(ASSIGNED, ["nobody"], "not_in")], [0])


@pytest.mark.parametrize(
    "key,values",
    [
        (COMMENTS, ["resolved"]),
        (ASSIGNED, ["unknown-person"]),
    ],
)
def test_both_readers_refuse_invalid_collaboration_values(actors, key, values):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    filters = [item(key, values)]
    responses = [
        client.get(
            f"{root(owner)}/get-dataset-table/", {"filters": json.dumps(filters)}
        ),
        client.post(
            f"{root(owner)}/get-row-data/",
            {"row_id": str(owner["rows"][0].id), "filters": filters},
            format="json",
        ),
    ]
    for response in responses:
        assert response.status_code == 400, response.content
        assert response.json()["status"] is False
        assert response.json()["details"] == {
            "filters": ["Invalid dataset collaboration filter."]
        }


def test_collaboration_read_errors_are_not_swallowed(actors, monkeypatch):
    from django.db import DatabaseError

    from model_hub.views.develop_dataset import GetDatasetTableView

    people, _clients = actors
    owner = people["owner"]

    def unavailable(*args):
        raise DatabaseError("Collaboration read unavailable")

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.apply_collab_filter", unavailable
    )
    with pytest.raises(DatabaseError, match="Collaboration read unavailable"):
        GetDatasetTableView()._apply_filters(
            Cell.no_workspace_objects.filter(dataset=owner["dataset"]),
            Row.no_workspace_objects.filter(dataset=owner["dataset"]),
            [item(COMMENTS, ["open"])],
            [],
            {},
            dataset=owner["dataset"],
            user_id=owner["user"].id,
        )
