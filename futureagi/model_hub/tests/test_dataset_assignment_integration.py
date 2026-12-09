"""Results identities and footer filters round-trip through real HTTP readers."""

import json
from datetime import datetime

import pytest
from django.utils import timezone

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Row
from model_hub.models.experiments import ExperimentRun
from model_hub.tests.test_dataset_collab_assignments import (
    actors as actors,
)
from model_hub.tests.test_dataset_collab_assignments import (
    create,
    patch,
    person,
    read,
    records,
    run_body,
    run_for,
    url,
)

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("native", [False, True], ids=["legacy", "native"])
def test_results_response_ids_assign_and_read_back_in_both_views(actors, native):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    read(owner, client)  # Tests-only RED reaches the missing assignment route.
    run = run_for(owner, native=native)
    results = client.get(
        f"/model-hub/datasets/{owner['dataset'].id}/results/",
        {"runs": str(run.id), "baseline": "none"},
    )
    assert results.status_code == 200, results.content
    example_ids = [r["example_id"] for r in results.data["result"]["rows"]]
    assert example_ids == run_body(run)["row_ids"]
    assert example_ids != [str(owner["rows"][0].id)]
    record = create(owner, client, row_ids=example_ids, run_id=str(run.id))[
        "assignments"
    ][0]
    assert record["example_id"] == example_ids[0]
    assert record["row_id"] == (None if native else str(owner["rows"][0].id))
    assert record["run_id"] == str(run.id)
    stored = records().get(pk=record["id"])
    assert str(stored.example_id) == example_ids[0]
    assert stored.row_id == (None if native else owner["rows"][0].id)
    scoped = read(owner, client, run_id=str(run.id), assignee="me")
    assert scoped["assignments"] == [record]
    assert scoped["row_ids"] == example_ids
    assert scoped["open_rows"] == 1
    assert scoped["counts"] == {
        "open": 1,
        "overdue": 0,
        "done": 0,
        "unassigned": 0,
    }
    # Dataset pills use the real Row ID, never the result example identity.
    dataset = read(owner, client)
    assert dataset["assignments"] == ([] if native else [record])
    assert dataset["row_ids"] == ([] if native else [str(owner["rows"][0].id)])
    assert dataset["counts"]["unassigned"] == (2 if native else 1)
    done = patch(owner, client, record, {"status": "done"})["assignment"]
    assert read(owner, client, run_id=str(run.id))["row_ids"] == []
    assert read(owner, client, run_id=str(run.id), status="done")["assignments"] == [
        done
    ]
    assert (
        read(owner, client, run_id=str(run.id), assignee="nobody")["row_ids"]
        == example_ids
    )
    member = people["member"]
    reassigned = patch(owner, client, record, {"assignee_id": str(member["user"].id)})
    assert reassigned["assignment"]["assignee"] == person(member)
    assert reassigned["assignment"]["example_id"] == example_ids[0]
    assert reassigned["assignment"]["done_at"] is None
    assert (
        read(owner, clients["member"], run_id=str(run.id), assignee="me")["row_ids"]
        == example_ids
    )
    patch(owner, client, record, {"unassign": True})
    assert read(owner, client, run_id=str(run.id))["assignments"] == []
    assert records().count() == 0


def result_example_ids(actor, client, run):
    response = client.get(
        f"/model-hub/datasets/{actor['dataset'].id}/results/",
        {"runs": str(run.id), "baseline": "none"},
    )
    assert response.status_code == 200, response.content
    return [row["example_id"] for row in response.data["result"]["rows"]]


@pytest.mark.parametrize("created_before_deletion", [False, True])
def test_results_assignments_survive_legacy_row_deletion(
    actors,
    created_before_deletion,
):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    read(owner, client)  # Tests-only RED reaches the missing assignment route.
    run = run_for(owner)
    example_ids = result_example_ids(owner, client, run)
    assert example_ids == run_body(run)["row_ids"]
    dataset_record = create(owner, client)["assignments"][0]
    record = None
    if created_before_deletion:
        record = create(owner, client, row_ids=example_ids, run_id=str(run.id))[
            "assignments"
        ][0]
    Row.no_workspace_objects.filter(pk=owner["rows"][0].id).update(deleted=True)
    # The real Results reader still offers the same immutable example.
    after_ids = result_example_ids(owner, client, run)
    assert after_ids == example_ids
    if not created_before_deletion:
        record = create(owner, client, row_ids=after_ids, run_id=str(run.id))[
            "assignments"
        ][0]
    assert record["example_id"] == example_ids[0]
    assert record["row_id"] == str(owner["rows"][0].id)
    assert record["run_id"] == str(run.id)
    stored = records().get(pk=record["id"])
    assert str(stored.example_id) == example_ids[0]
    assert stored.row_id == owner["rows"][0].id
    scoped = read(owner, client, run_id=str(run.id), assignee="me")
    assert scoped["assignments"] == [record]
    assert scoped["row_ids"] == example_ids
    assert scoped["counts"] == {"open": 1, "overdue": 0, "done": 0, "unassigned": 0}
    assert scoped["open_rows"] == 1
    assert scoped["people"] == [{**person(owner), "open": 1, "rows": 1}]
    # Only current dataset rows contribute to grid summaries and dataset writes.
    for params in ({}, {"run_id": ""}):
        summary = read(owner, client, **params)
        assert summary["assignments"] == []
        assert summary["row_ids"] == []
        assert summary["counts"] == {
            "open": 0,
            "overdue": 0,
            "done": 0,
            "unassigned": 1,
        }
        assert summary["open_rows"] == 0
        assert summary["people"] == []
        assert read(owner, client, assignee="nobody", **params)["row_ids"] == [
            str(owner["rows"][1].id),
        ]
    refused = client.post(
        url(owner),
        {
            "row_ids": [record["row_id"]],
            "assignee_id": str(owner["user"].id),
        },
        format="json",
    )
    assert refused.status_code == 400
    assert refused.data["result"] == "Some of those rows aren't in this dataset."
    refused = client.patch(
        url(owner, dataset_record["id"]), {"status": "done"}, format="json"
    )
    assert refused.status_code == 404
    assert refused.data["result"] == "Assignment not found"
    assert records().get(pk=dataset_record["id"]).status == "open"
    done = patch(owner, client, record, {"status": "done"})["assignment"]
    assert done["status"] == "done"
    assert done["done_by"] == person(owner)
    assert read(owner, client, run_id=str(run.id), status="done")["assignments"] == [
        done
    ]
    assert (
        read(owner, client, run_id=str(run.id), assignee="nobody")["row_ids"]
        == example_ids
    )
    member = people["member"]
    reopened = patch(owner, client, record, {"assignee_id": str(member["user"].id)})[
        "assignment"
    ]
    assert reopened["status"] == "open"
    assert reopened["done_at"] is None
    assert reopened["done_by"] is None
    assert reopened["assignee"] == person(member)
    assert read(owner, clients["member"], run_id=str(run.id), assignee="me")[
        "assignments"
    ] == [reopened]
    moved = create(owner, client, row_ids=after_ids, run_id=str(run.id))
    assert moved["created"] == 1
    assert moved["moved"] == [{"row_id": example_ids[0], "from": person(member)}]
    assert moved["assignments"][0]["id"] == record["id"]
    assert records().filter(run=run).count() == 1
    assert patch(owner, client, record, {"unassign": True}) == {
        "assignment": None,
        "unassigned": True,
        "removed": moved["assignments"][0],
    }
    assert read(owner, client, run_id=str(run.id))["assignments"] == []
    assert (
        read(owner, client, run_id=str(run.id), assignee="nobody")["row_ids"]
        == example_ids
    )
    assert records().filter(run=run).count() == 0
    assert result_example_ids(owner, client, run) == example_ids


@pytest.mark.parametrize(
    "invalid_identity",
    [
        "foreign_mapping",
        "deleted_example",
        "deleted_version",
        "deleted_run",
    ],
)
def test_run_assignment_access_requires_live_owned_identity(actors, invalid_identity):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    read(owner, client)
    run = run_for(owner)
    example_ids = result_example_ids(owner, client, run)
    record = create(owner, client, row_ids=example_ids, run_id=str(run.id))[
        "assignments"
    ][0]
    Row.no_workspace_objects.filter(pk=owner["rows"][0].id).update(deleted=True)
    items = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version=run.dataset_version,
    )
    if invalid_identity == "foreign_mapping":
        # Simulate an invalid legacy mapping without bypassing request scoping.
        items.update(legacy_row=people["foreign"]["rows"][0])
    elif invalid_identity == "deleted_example":
        items.update(deleted=True)
    elif invalid_identity == "deleted_version":
        DatasetVersion.no_workspace_objects.filter(pk=run.dataset_version_id).update(
            deleted=True,
        )
    else:
        ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(deleted=True)
    if invalid_identity in ("foreign_mapping", "deleted_example"):
        assert read(owner, client, run_id=str(run.id))["assignments"] == []
        message = "Some of those rows aren't in this dataset."
    else:
        response = client.get(url(owner), {"run_id": str(run.id)})
        assert response.status_code == 400
        assert response.data["result"] == "That run doesn't exist."
        message = "That run doesn't exist."
    response = client.post(
        url(owner),
        {
            "row_ids": example_ids,
            "run_id": str(run.id),
            "assignee_id": str(owner["user"].id),
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.data["result"] == message
    response = client.patch(url(owner, record["id"]), {"status": "done"}, format="json")
    assert response.status_code == 404
    assert response.data["result"] == "Assignment not found"
    assert records().get(pk=record["id"]).status == "open"


def test_run_assignments_refuse_legacy_ids_and_foreign_example_ids(actors):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    read(owner, client)
    run, foreign_run = run_for(owner), run_for(people["foreign"])
    for row_ids in ([str(owner["rows"][0].id)], run_body(foreign_run)["row_ids"]):
        response = client.post(
            url(owner),
            {
                "row_ids": row_ids,
                "run_id": str(run.id),
                "assignee_id": str(owner["user"].id),
            },
            format="json",
        )
        assert response.status_code == 400
        assert response.data["result"] == "Some of those rows aren't in this dataset."
    assert records().count() == 0
    assert create(owner, client, **run_body(run))["created"] == 1


@pytest.mark.parametrize(
    "zone,due,now,overdue",
    [
        ("UTC", "2026-10-22T01:00:00Z", "2026-10-22T16:00:00Z", 0),
        ("UTC", "2026-10-23T01:00:00Z", "2026-10-22T16:00:00Z", 0),
        ("UTC", "2026-10-22T01:00:00Z", "2026-10-23T00:00:00Z", 1),
        ("America/Los_Angeles", "2026-10-22T08:00:00Z", "2026-10-22T16:00:00Z", 0),
        ("Asia/Tokyo", "2026-10-22T08:00:00Z", "2026-10-22T16:00:00Z", 1),
        ("Asia/Tokyo", "2026-10-22T15:15:00Z", "2026-10-22T16:00:00Z", 0),
        # The fall-back due day lasts 25 hours; midnight, not a fixed 24h, ends it.
        ("America/Los_Angeles", "2026-11-01T07:00:00Z", "2026-11-02T07:30:00Z", 0),
        ("America/Los_Angeles", "2026-11-01T07:00:00Z", "2026-11-02T08:00:00Z", 1),
    ],
)
def test_overdue_waits_for_viewer_calendar_day_end(
    actors, monkeypatch, zone, due, now, overdue
):
    people, clients = actors
    owner, client = people["owner"], clients["owner"]
    clock = datetime.fromisoformat(now.replace("Z", "+00:00"))
    monkeypatch.setattr(timezone, "now", lambda: clock)
    record = create(owner, client, due_at=due)["assignments"][0]
    assert record["due_at"] == due
    assert read(owner, client, timezone=zone)["counts"] == {
        "open": 1,
        "overdue": overdue,
        "done": 0,
        "unassigned": 1,
    }
    patch(owner, client, record, {"status": "done"})
    assert read(owner, client, timezone=zone)["counts"]["overdue"] == 0


def test_invalid_time_zone_is_refused(actors):
    people, clients = actors
    response = clients["owner"].get(url(people["owner"]), {"timezone": "Unknown/Zone"})
    assert response.status_code == 400
    assert response.data["result"] == "Unknown time zone."


def grid_rows(actor, client, who):
    # Exactly collabViewFilter(setCollabView(...)) from the footer click.
    filters = [
        {
            "column_id": "system:assigned_to",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": [who],
            },
        }
    ]
    response = client.get(
        f"/model-hub/develops/{actor['dataset'].id}/get-dataset-table/",
        {"filters": json.dumps(filters), "page_size": 10, "current_page_index": 0},
    )
    assert response.status_code == 200, response.content
    return [row["row_id"] for row in response.data["result"]["table"]]


def test_footer_live_filter_reads_assignment_store_after_each_mutation(actors):
    # COLLAB-FILTERS owns the read-path implementation. This is the composed
    # contract, not a replacement filter or a mocked summary-only assertion.
    people, clients = actors
    owner, member = people["owner"], people["member"]
    client = clients["owner"]
    first = create(owner, client)["assignments"][0]
    second = create(
        owner,
        client,
        row_ids=[str(owner["rows"][1].id)],
        assignee_id=str(member["user"].id),
    )["assignments"][0]
    first_id, second_id = first["row_id"], second["row_id"]
    assert grid_rows(owner, client, "me") == [first_id]
    assert grid_rows(owner, clients["member"], "me") == [second_id]
    assert grid_rows(owner, client, str(member["user"].id)) == [second_id]
    assert grid_rows(owner, client, "anyone") == [first_id, second_id]
    assert grid_rows(owner, client, "nobody") == []
    patch(owner, client, first, {"status": "done"})
    assert grid_rows(owner, client, "me") == []
    assert grid_rows(owner, client, "nobody") == [first_id]
    patch(owner, client, second, {"assignee_id": str(owner["user"].id)})
    assert grid_rows(owner, client, "me") == [second_id]
    assert grid_rows(owner, clients["member"], "me") == []
    patch(owner, client, second, {"unassign": True})
    assert grid_rows(owner, client, "anyone") == []
    assert grid_rows(owner, client, "nobody") == [first_id, second_id]
    run = run_for(owner)
    create(owner, client, **run_body(run))
    assert grid_rows(owner, client, "me") == [first_id]
    assert read(owner, client, assignee="me")["row_ids"] == [first_id]
    assert grid_rows(people["foreign"], clients["foreign"], "anyone") == []
