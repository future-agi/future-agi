"""Workspace leaderboards: route, persistence and live ranking contracts."""

import uuid
from unittest.mock import patch

import pytest
from django.urls import resolve

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Dataset
from model_hub.models.leaderboards import Leaderboard
from model_hub.tests.recorded_experiments import (
    make_code_eval,
    make_dataset,
    make_experiment,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
URL = "/model-hub/leaderboards/"
KEY = "eval:quality"


def detail(board):
    return f"{URL}{board['definition']['id']}/"


def test_leaderboard_routes_are_served():
    assert resolve(URL).func.view_class.__name__ == "LeaderboardsView"
    path = f"{URL}{uuid.uuid4()}/"
    assert resolve(path).func.view_class.__name__ == "LeaderboardDetailView"


@pytest.fixture
def source(organization, workspace, user):
    # Fail at BASE on the missing route, before importing any new module.
    resolve(URL)
    dataset = Dataset.no_workspace_objects.create(
        name="Examples", organization=organization, workspace=workspace, user=user
    )
    metric = {"key": KEY, "name": "Quality", "higher_is_better": True}

    def run(label, value, status="completed"):
        return {
            "run_id": str(uuid.uuid4()),
            "label": label,
            "name": "Candidate",
            "experiment_id": None,
            "experiment_name": None,
            "status": status,
            "created_at": "2026-01-01T00:00:00Z",
            "metrics": {KEY: {"value": value, "n": 2}},
        }

    runs = [run("#10", 0.8), run("#2", 0.8), run("#3", None), run("#4", 0.9, "running")]
    calls = []

    def catalog(request, dataset_id, query):
        assert str(dataset_id) == str(dataset.id)
        assert query["include"] == ["metrics", "config"]
        offset = query["offset"]
        calls.append(offset)
        page = runs[offset : offset + 2]
        more = offset + len(page) < len(runs)
        return {
            "results": page,
            "metric_defs": [metric],
            "count": len(runs),
            "has_more": more,
            "next": offset + len(page) if more else None,
            "baseline_run_id": None,
        }

    with patch("model_hub.services.leaderboards.list_results_runs", catalog):
        yield dataset, runs, calls


def create(client, source, **extra):
    body = {
        "name": "  Release  ",
        "dataset_ids": [str(source[0].id)],
        "columns": [{"key": KEY, "label": None}],
        "run_filter": "",
        **extra,
    }
    response = client.post(URL, body, format="json")
    assert response.status_code == 200, response.data
    return response.data["result"]


def test_create_ranks_all_source_pages_and_preserves_unranked(auth_client, source):
    board = create(auth_client, source)
    assert source[2] == [0, 2]
    assert board["definition"]["name"] == "Release"
    assert board["definition"]["created_by"] == "Test User"
    assert board["definition"]["sort"] == {"column": KEY, "dir": "desc"}
    assert board["datasets"] == [{"id": str(source[0].id), "name": "Examples"}]
    assert [(r["label"], r["rank"]) for r in board["rows"]] == [("#2", 1), ("#10", 1)]
    assert board["rows"][0] == {
        "rank": 1,
        "run_id": source[1][1]["run_id"],
        "label": "#2",
        "name": "Candidate",
        "experiment_id": None,
        "experiment_name": None,
        "dataset_id": str(source[0].id),
        "dataset": "Examples",
        "tags": [],
        "status": "completed",
        "created_at": "2026-01-01T00:00:00Z",
        "values": {KEY: 0.8},
        "n": {KEY: 2},
    }
    assert [(r["label"], r["rank"]) for r in board["unranked"]] == [("#3", None)]
    assert board["left_out"] == {
        "no_value": 1,
        "not_finished": 1,
        "failed": 0,
        "stopped": 0,
    }
    assert board["matched"] == 4
    assert board["filter_error"] is None
    assert board["count"] == 3
    assert board["next"] is None


def test_patch_readback_delete_and_live_refresh(auth_client, source):
    board = create(auth_client, source)
    path = detail(board)
    changed = auth_client.patch(
        path,
        {"name": "Renamed", "sort": {"column": KEY, "dir": "asc"}},
        format="json",
    )
    assert changed.status_code == 200, changed.data
    saved = auth_client.get(path).data["result"]
    assert saved["definition"]["name"] == "Renamed"
    assert saved["definition"]["sort"] == {"column": KEY, "dir": "asc"}
    source[1][0]["metrics"][KEY]["value"] = 0.1
    assert auth_client.get(path).data["result"]["rows"][0]["label"] == "#10"
    listed = auth_client.get(URL).data["result"]
    assert listed["count"] == 1
    assert listed["results"][0]["row_count"] == 3
    assert listed["results"][0]["name"] == "Renamed"
    deleted = auth_client.delete(path)
    assert deleted.status_code == 200
    assert deleted.data["result"] == {"deleted": board["definition"]["id"]}
    missing = auth_client.get(path)
    assert missing.status_code == 404
    assert missing.data["result"] == "Leaderboard not found"
    assert auth_client.get(URL).data["result"]["count"] == 0


def test_output_paging_keeps_global_ranks_and_totals(auth_client, source):
    board = create(auth_client, source)
    pages = [
        auth_client.get(detail(board), {"limit": 1, "offset": n}) for n in range(3)
    ]
    assert [p.status_code for p in pages] == [200, 200, 200]
    results = [p.data["result"] for p in pages]
    assert [p["next"] for p in results] == [1, 2, None]
    assert [p["count"] for p in results] == [3, 3, 3]
    assert results[1]["rows"][0]["rank"] == 1
    assert results[2]["rows"] == []
    assert results[2]["unranked"][0]["label"] == "#3"
    assert auth_client.get(detail(board), {"limit": 0}).status_code == 400
    assert auth_client.get(URL, {"offset": -1}).status_code == 400


@pytest.mark.parametrize("scope", ["workspace", "organization"])
def test_foreign_board_and_datasets_are_not_found(
    auth_client, source, organization, user, scope
):
    from model_hub.models.leaderboards import Leaderboard

    board = create(auth_client, source)
    org = (
        Organization.objects.create(name="Elsewhere")
        if scope == "organization"
        else organization
    )
    workspace = Workspace.objects.create(
        name="Elsewhere", organization=org, created_by=user, is_default=False
    )
    Leaderboard.objects.filter(pk=board["definition"]["id"]).update(
        organization=org, workspace=workspace
    )
    for response in (
        auth_client.get(detail(board)),
        auth_client.patch(detail(board), {"name": "Changed"}, format="json"),
        auth_client.delete(detail(board)),
    ):
        assert response.status_code == 404
        assert response.data["result"] == "Leaderboard not found"
    assert auth_client.get(URL).data["result"]["results"] == []
    Dataset.no_workspace_objects.filter(pk=source[0].id).update(
        organization=org, workspace=workspace
    )
    response = auth_client.post(
        URL,
        {
            "name": "Foreign",
            "dataset_ids": [str(source[0].id)],
            "columns": [{"key": KEY}],
        },
        format="json",
    )
    assert response.status_code == 404
    assert response.data["result"] == "Dataset not found"
    assert Leaderboard.objects.count() == 1


def test_read_only_member_cannot_mutate(auth_client, source, user):
    board = create(auth_client, source)
    with patch.object(type(user), "can_write_to_workspace", return_value=False):
        assert auth_client.get(detail(board)).status_code == 200
        for response in (
            auth_client.post(
                URL,
                {
                    "name": "Other",
                    "dataset_ids": [str(source[0].id)],
                    "columns": [{"key": KEY}],
                },
                format="json",
            ),
            auth_client.patch(detail(board), {"name": "Other"}, format="json"),
            auth_client.delete(detail(board)),
        ):
            assert response.status_code == 403
            assert response.data["result"] == "Workspace write access required"
    assert (
        auth_client.get(detail(board)).data["result"]["definition"]["name"] == "Release"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"name": ""},
        {"dataset_ids": []},
        {"columns": []},
        {"columns": [{"key": "missing"}]},
        {"sort": {"column": "missing", "dir": "desc"}},
        {"sort": {"column": KEY, "dir": "sideways"}},
        {"run_filter": "unknown_field = 1"},
        {"run_filter": "name ="},
        {"sort": {}},
        {"sort": {"dir": "asc"}},
        {"columns": [{}]},
        {"workspace_id": "foreign"},
        {"columns": [{"key": KEY, "extra": 1}]},
    ],
)
def test_invalid_patch_preserves_the_definition(auth_client, source, change):
    board = create(auth_client, source)
    response = auth_client.patch(detail(board), change, format="json")
    assert response.status_code == 400, response.data
    assert (
        auth_client.get(detail(board)).data["result"]["definition"]
        == board["definition"]
    )


def test_filter_uses_aggregate_values_and_boolean_groups(auth_client, source):
    board = create(
        auth_client, source, run_filter='Quality >= 0.8 and name = "Candidate"'
    )
    assert board["matched"] == 3
    assert board["left_out"] == {
        "no_value": 0,
        "not_finished": 1,
        "failed": 0,
        "stopped": 0,
    }
    assert [r["label"] for r in board["rows"]] == ["#2", "#10"]
    changed = auth_client.patch(
        detail(board),
        {"run_filter": 'not (label = "#10" or tags contains "baseline")'},
        format="json",
    )
    assert changed.status_code == 200, changed.data
    assert changed.data["result"]["matched"] == 3


def test_deleted_dataset_keeps_definition_readable_without_rows(auth_client, source):
    board = create(auth_client, source)
    Dataset.no_workspace_objects.filter(pk=source[0].id).update(deleted=True)
    response = auth_client.get(detail(board))
    assert response.status_code == 200
    read = response.data["result"]
    assert read["definition"] == {**board["definition"], "dataset_ids": []}
    assert read["datasets"] == read["rows"] == read["unranked"] == []
    assert read["unavailable_dataset_count"] == 1
    listed = auth_client.get(URL).data["result"]
    assert listed["results"][0]["id"] == board["definition"]["id"]
    assert listed["results"][0]["row_count"] == 0
    assert listed["results"][0]["unavailable_dataset_count"] == 1
    assert auth_client.delete(detail(board)).status_code == 200


def test_deleted_source_can_be_renamed_and_removed(auth_client, source):
    board = create(auth_client, source)
    Dataset.no_workspace_objects.filter(pk=source[0].id).update(deleted=True)

    renamed = auth_client.patch(
        detail(board), {"name": "Retired release"}, format="json"
    )
    assert renamed.status_code == 200, renamed.data
    assert renamed.data["result"]["definition"]["name"] == "Retired release"
    assert renamed.data["result"]["definition"]["dataset_ids"] == []
    assert renamed.data["result"]["unavailable_dataset_count"] == 1
    persisted = Leaderboard.objects.get(pk=board["definition"]["id"])
    persisted.refresh_from_db()
    assert persisted.definition["dataset_ids"] == [str(source[0].id)]

    # Removing the unavailable source is still a valid edit, even though the
    # source was the only one that advertised the board's ranking metric.
    replacement = Dataset.no_workspace_objects.create(
        name="Empty replacement",
        organization=source[0].organization,
        workspace=source[0].workspace,
        user=source[0].user,
    )
    with patch("model_hub.services.leaderboards.list_results_runs") as catalog:
        catalog.return_value = {
            "results": [],
            "metric_defs": [],
            "count": 0,
            "has_more": False,
            "next": None,
            "baseline_run_id": None,
        }
        removed = auth_client.patch(
            detail(board), {"dataset_ids": [str(replacement.id)]}, format="json"
        )
    assert removed.status_code == 200, removed.data
    assert removed.data["result"]["definition"]["dataset_ids"] == [str(replacement.id)]
    assert removed.data["result"]["unavailable_dataset_count"] == 0


def test_duplicate_leaderboard_columns_are_rejected(auth_client, source):
    response = auth_client.post(
        URL,
        {
            "name": "Duplicate columns",
            "dataset_ids": [str(source[0].id)],
            "columns": [{"key": KEY}, {"key": KEY}],
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert "columns" in response.data["result"]["errors"]


def test_delete_rejects_unknown_query_fields(auth_client, source):
    board = create(auth_client, source)
    response = auth_client.delete(f"{detail(board)}?bogus=1")
    assert response.status_code == 400, response.data


def test_unauthenticated_requests_are_refused(api_client):
    assert api_client.get(URL).status_code in {401, 403}


@pytest.mark.parametrize("values,expected", [([0, 1], 0.5), ([0, 0], 0.0)])
def test_persisted_assessments_are_ranked_without_catalog_mocks(
    auth_client, organization, workspace, user, values, expected
):
    resolve(URL)
    from model_hub.tests.test_results_launch_reads import (
        pinned_run,
        score_record,
        seed,
    )

    dataset, version, examples = seed(organization, workspace, user, 2)
    run, binding = pinned_run(version, examples, user)
    for example, value in zip(examples, values, strict=True):
        score_record(run, example, binding, value)
    catalog = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/runs/", {"include": "metrics"}
    )
    assert catalog.status_code == 200, catalog.data
    key = catalog.data["result"]["metric_defs"][0]["key"]
    board = create(auth_client, (dataset,), columns=[{"key": key}])
    assert board["rows"][0]["run_id"] == str(run.id)
    assert board["rows"][0]["values"] == {key: expected}
    assert board["rows"][0]["n"] == {key: 2}
    assert board["rows"][0]["rank"] == 1
    assert board["unranked"] == []
    assert board["left_out"] == {
        "no_value": 0,
        "not_finished": 0,
        "failed": 0,
        "stopped": 0,
    }


def test_list_pages_are_disjoint_and_keep_total(auth_client, source):
    older = create(auth_client, source)
    newer = create(auth_client, source, name="Latest")
    first = auth_client.get(URL, {"limit": 1}).data["result"]
    second = auth_client.get(URL, {"limit": 1, "offset": 1}).data["result"]
    assert first["count"] == second["count"] == 2
    assert first["next"] == 1
    assert second["next"] is None
    assert [r["id"] for r in first["results"]] == [newer["definition"]["id"]]
    assert [r["id"] for r in second["results"]] == [older["definition"]["id"]]


def test_repeated_source_page_is_refused_without_writing(auth_client, source):
    from model_hub.models.leaderboards import Leaderboard

    with patch("model_hub.services.leaderboards.list_results_runs") as catalog:
        catalog.return_value = {
            "count": 4,
            "results": source[1][:2],
            "has_more": True,
            "next": 2,
            "metric_defs": [{"key": KEY, "name": "Quality"}],
        }
        response = auth_client.post(
            URL,
            {
                "name": "Unstable",
                "dataset_ids": [str(source[0].id)],
                "columns": [{"key": KEY}],
            },
            format="json",
        )
    assert response.status_code == 409
    assert response.data["result"] == "Runs changed while loading; retry"
    assert Leaderboard.objects.count() == 0


def test_all_error_terminal_run_is_not_ranked(auth_client, source):
    source[1][0]["progress"] = {"done": 2, "total": 2, "errors": 2}
    board = create(auth_client, source)
    assert [r["label"] for r in board["rows"]] == ["#2"]
    assert board["left_out"] == {
        "no_value": 1,
        "not_finished": 1,
        "failed": 1,
        "stopped": 0,
    }
    assert board["matched"] == 4


def test_cancelled_run_is_stopped_not_not_finished(auth_client, source):
    source[1][3]["status"] = "cancelled"

    board = create(auth_client, source)

    assert board["left_out"]["stopped"] == 1
    assert board["left_out"]["not_finished"] == 0


@pytest.mark.parametrize(
    "expression,matched",
    [
        ('label in ("#2", "#3")', 2),
        ('label not in ("#2", "#3")', 2),
        ('name CONTAINS "cAND" AND label startswith "#1"', 1),
        ('name not contains "candidate"', 0),
        ('name not startswith "base"', 4),
        ("Quality is empty", 1),
        ("Quality is not empty", 3),
        ("Quality != null", 0),
        ("Quality + .2 >= 1e0", 3),
        ("(Quality * 10 - 1) / 7 >= 1", 3),
        ("Quality / 0 is empty", 4),
        ("round(abs(-Quality), 1) = .8", 2),
        ("min(Quality, .5) = max(.5, 0)", 4),
        ("coalesce(Quality, 0) = 0", 1),
        ('upper(name) = "CANDIDATE" and len(lower(name)) = 9', 4),
        ("label == '#2' OR label ≠ “#10”", 3),
        ("Quality ≥ .8 AND Quality ≤ .8", 2),
        ('status in ("Completed", "Running")', 4),
        ('config_key = "prompt|Candidate|"', 4),
        ("cost_usd is empty and latency_p50 is empty", 4),
        ('metadata.missing not contains "x"', 0),
        ('metadata.missing not in ("x")', 0),
        ('name = "(" or name = "-"', 0),
        ("true and not false", 4),
    ],
)
def test_filter_language_matches_runs_catalog(auth_client, source, expression, matched):
    board = create(auth_client, source, run_filter=expression)
    assert board["matched"] == matched
    assert board["filter_error"] is None


def test_metadata_paths_and_catalog_fields_are_read(auth_client, source):
    source[0].metadata = {"domain": {"language": "es"}}
    source[0].save(update_fields=["metadata"])
    source[1][0].update(
        metadata={"build name": "Candidate", "items": [{"score": 2}]},
        dataset_version={"number": 3},
        created_by={"name": "Reviewer"},
        target_type="prompt",
        target={"model": "small"},
        config={"prompt": {"id": "p1"}, "model": {"id": "m1"}},
    )
    board = create(
        auth_client,
        source,
        run_filter=(
            'metadata.`build name` = "Candidate" and metadata.items.0.score = 2 '
            'and dataset_metadata.domain.language = "es" and dataset_version = 3 '
            'and created_by = "Reviewer" and kind in (prompt, agent) '
            'and model = "small" and config_key = "prompt|p1|m1"'
        ),
    )
    assert board["matched"] == 1
    assert [r["label"] for r in board["rows"]] == ["#10"]


def test_changed_rank_continuation_is_refused(auth_client, source):
    board = create(auth_client, source)
    first = auth_client.get(detail(board), {"limit": 1}).data["result"]
    query = {"limit": 1, "offset": 1, "snapshot": first["snapshot"]}
    stable = auth_client.get(detail(board), query)
    assert stable.status_code == 200
    assert stable.data["result"]["rows"][0]["label"] == "#10"
    source[1][0]["metrics"][KEY]["value"] = 1
    changed = auth_client.get(detail(board), query)
    assert changed.status_code == 409
    assert changed.data["result"] == "Leaderboard changed while loading; retry"


def test_unavailable_source_can_be_replaced(auth_client, source, organization, user):
    board = create(auth_client, source)
    elsewhere = Workspace.objects.create(
        name="Elsewhere", organization=organization, created_by=user, is_default=False
    )
    Dataset.no_workspace_objects.filter(pk=source[0].id).update(workspace=elsewhere)
    read = auth_client.get(detail(board))
    assert read.status_code == 200
    assert read.data["result"]["rows"] == []
    assert read.data["result"]["datasets"] == []
    assert read.data["result"]["unavailable_dataset_count"] == 1
    replacement = Dataset.no_workspace_objects.create(
        name="Replacement",
        organization=organization,
        workspace=source[0].workspace,
        user=user,
    )
    with patch("model_hub.services.leaderboards.list_results_runs") as catalog:
        catalog.return_value = {
            "count": 0,
            "results": [],
            "has_more": False,
            "next": None,
            "metric_defs": [{"key": KEY, "name": "Quality"}],
        }
        saved = auth_client.patch(
            detail(board),
            {
                "dataset_ids": [str(replacement.id)],
            },
            format="json",
        )
    assert saved.status_code == 200, saved.data
    assert saved.data["result"]["definition"]["dataset_ids"] == [str(replacement.id)]
    assert saved.data["result"]["unavailable_dataset_count"] == 0
    assert saved.data["result"]["datasets"] == [
        {"id": str(replacement.id), "name": "Replacement"}
    ]


def test_persisted_operational_aggregates_and_public_metadata(
    auth_client, organization, workspace, user
):
    resolve(URL)
    from model_hub.tests.test_results_launch_reads import pinned_run, score_record, seed

    dataset, version, examples = seed(organization, workspace, user, 2)
    run, binding = pinned_run(version, examples, user)
    run.metadata["team"] = {"name": "release"}
    run.save(update_fields=["metadata"])
    for example, value, latency in zip(examples, [0, 1], [100, 300], strict=True):
        score_record(
            run,
            example,
            binding,
            1,
            cost=value,
            latency_ms=latency,
            token_usage={"total_tokens": 10},
        )
    board = create(
        auth_client,
        (dataset,),
        columns=[{"key": "ops:cost"}],
        run_filter="cost_usd < 1 and latency_p50 = 200 "
        'and metadata.team.name = "release" '
        "and metadata._futureagi_run_write is empty "
        'and created_by = "Test User"',
    )
    assert board["matched"] == 1
    assert board["definition"]["sort"] == {"column": "ops:cost", "dir": "asc"}
    assert board["rows"][0]["values"] == {"ops:cost": 0.5}
    assert board["rows"][0]["n"] == {"ops:cost": 2}


@pytest.mark.parametrize(
    "expression",
    [
        "unknown = 1",
        "len()",
        "round(1, 2, 3)",
        "name in (unquoted)",
        "metadata.",
        "name is null",
        "missing_function(name)",
        "name =",
        "not " * 34 + "true",
        "(" * 34 + "true" + ")" * 34,
    ],
)
def test_invalid_expressions_never_persist(auth_client, source, expression):
    from model_hub.models.leaderboards import Leaderboard

    response = auth_client.post(
        URL,
        {
            "name": "Invalid",
            "dataset_ids": [str(source[0].id)],
            "columns": [{"key": KEY}],
            "run_filter": expression,
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert "run_filter" in response.data["result"]["errors"]
    assert Leaderboard.objects.count() == 0


@pytest.mark.parametrize("scope", ["workspace", "organization"])
def test_foreign_source_update_is_refused_without_mutation(
    auth_client, source, organization, user, scope
):
    board = create(auth_client, source)
    foreign_org = (
        Organization.objects.create(name="Other organization")
        if scope == "organization"
        else organization
    )
    elsewhere = Workspace.objects.create(
        name="Elsewhere", organization=foreign_org, created_by=user, is_default=False
    )
    foreign = Dataset.no_workspace_objects.create(
        name="Private", organization=foreign_org, workspace=elsewhere, user=user
    )
    response = auth_client.patch(
        detail(board),
        {
            "dataset_ids": [str(foreign.id)],
        },
        format="json",
    )
    assert response.status_code == 404
    assert response.data["result"] == "Dataset not found"
    assert (
        auth_client.get(detail(board)).data["result"]["definition"]
        == (board["definition"])
    )


def test_workspace_nonmember_cannot_read_or_write(auth_client, source):
    board = create(auth_client, source)
    with patch(
        "model_hub.views.leaderboards.get_effective_workspace_level", return_value=None
    ):
        assert auth_client.get(URL).status_code == 403
        assert auth_client.get(detail(board)).status_code == 403
        assert (
            auth_client.patch(
                detail(board), {"name": "Other"}, format="json"
            ).status_code
            == 403
        )
        assert auth_client.delete(detail(board)).status_code == 403
    assert (
        auth_client.get(detail(board)).data["result"]["definition"]
        == (board["definition"])
    )


def test_zero_value_and_custom_label_survive_readback(auth_client, source):
    source[1][0]["metrics"][KEY]["value"] = 0
    board = create(
        auth_client,
        source,
        columns=[{"key": KEY, "label": "Release quality"}],
        sort={"column": KEY, "dir": "asc"},
    )
    read = auth_client.get(detail(board)).data["result"]
    assert read["columns"][0]["label"] == "Release quality"
    assert read["rows"][0]["run_id"] == source[1][0]["run_id"]
    assert read["rows"][0]["experiment_id"] is None
    assert read["rows"][0]["values"] == {KEY: 0.0}
    assert read["rows"][0]["n"] == {KEY: 2}
    assert read["rows"][0]["rank"] == 1
    assert read["definition"] == board["definition"]


@pytest.mark.parametrize("query", [{"limit": 501}, {"unexpected": "field"}])
def test_invalid_read_query_is_refused(auth_client, source, query):
    board = create(auth_client, source)
    assert auth_client.get(URL, query).status_code == 400
    assert auth_client.get(detail(board), query).status_code == 400
    assert (
        auth_client.get(detail(board)).data["result"]["definition"]
        == (board["definition"])
    )


def test_definition_change_invalidates_list_continuation(auth_client, source):
    create(auth_client, source)
    newest = create(auth_client, source, name="Latest")
    first = auth_client.get(URL, {"limit": 1}).data["result"]
    auth_client.delete(detail(newest))
    response = auth_client.get(
        URL,
        {
            "limit": 1,
            "offset": 1,
            "snapshot": first["snapshot"],
        },
    )
    assert response.status_code == 409
    assert response.data["result"] == "Leaderboard changed while loading; retry"


def test_unreadable_board_keeps_the_list_and_stays_deletable(
    auth_client, source, organization, workspace, user
):
    from model_hub.services import leaderboards as service
    from model_hub.services.results_catalog import ResultsReadError

    readable = create(auth_client, source)
    grown = Dataset.no_workspace_objects.create(
        name="Grown", organization=organization, workspace=workspace, user=user
    )
    base, state = service.list_results_runs, {"over": False}

    def catalog(request, dataset_id, query):
        if str(dataset_id) != str(grown.id):
            return base(request, dataset_id, query)
        if state["over"]:
            raise ResultsReadError("Leaderboard exceeds 10000 runs", 409)
        return {
            "results": [],
            "metric_defs": [{"key": KEY, "name": "Quality", "higher_is_better": True}],
            "count": 0,
            "has_more": False,
            "next": None,
            "baseline_run_id": None,
        }

    with patch("model_hub.services.leaderboards.list_results_runs", catalog):
        stranded = create(
            auth_client, source, name="Grown board", dataset_ids=[str(grown.id)]
        )
        state["over"] = True
        listed = auth_client.get(URL)
        assert listed.status_code == 200, listed.data
        result = listed.data["result"]
        assert result["count"] == 2
        by_id = {str(b["id"]): b for b in result["results"]}
        ok = by_id[readable["definition"]["id"]]
        assert ok["row_count"] == 3
        assert ok["read_error"] is None
        bad = by_id[stranded["definition"]["id"]]
        assert bad["name"] == "Grown board"
        assert bad["row_count"] is None
        assert bad["read_error"] == "Leaderboard exceeds 10000 runs"
        assert bad["datasets"] == [{"id": str(grown.id), "name": "Grown"}]
        assert bad["unavailable_dataset_count"] == 0
        assert auth_client.get(detail(stranded)).status_code == 409
        deleted = auth_client.delete(detail(stranded))
        assert deleted.status_code == 200, deleted.data
        after = auth_client.get(URL).data["result"]
        assert [str(b["id"]) for b in after["results"]] == [
            readable["definition"]["id"]
        ]


def test_stale_edit_is_refused_without_reverting_a_newer_save(auth_client, source):
    board = create(auth_client, source)
    path = detail(board)
    loaded = board["definition"]["updated_at"]
    newer = auth_client.patch(
        path,
        {"run_filter": 'label = "#2"', "updated_at": loaded},
        format="json",
    )
    assert newer.status_code == 200, newer.data
    saved = newer.data["result"]["definition"]
    assert saved["updated_at"] != loaded
    stale = auth_client.patch(
        path, {"name": "Renamed", "updated_at": loaded}, format="json"
    )
    assert stale.status_code == 409, stale.data
    assert stale.data["result"] == (
        "This leaderboard was changed by someone else. "
        "Reload it to see the changes, then edit again."
    )
    after = auth_client.get(path).data["result"]["definition"]
    assert after == saved
    assert after["name"] == "Release"
    assert after["run_filter"] == 'label = "#2"'
    fresh = auth_client.patch(
        path, {"name": "Renamed", "updated_at": saved["updated_at"]}, format="json"
    )
    assert fresh.status_code == 200, fresh.data
    assert fresh.data["result"]["definition"]["name"] == "Renamed"
    assert fresh.data["result"]["definition"]["run_filter"] == 'label = "#2"'


def test_edit_precondition_must_be_a_timestamp(auth_client, source):
    board = create(auth_client, source)
    response = auth_client.patch(
        detail(board), {"name": "Renamed", "updated_at": "yesterday"}, format="json"
    )
    assert response.status_code == 400, response.data
    read = auth_client.get(detail(board)).data["result"]["definition"]
    assert read["name"] == "Release"


def test_a_board_with_a_deleted_source_can_still_be_sorted(
    auth_client, source, organization, workspace, user
):
    from model_hub.services import leaderboards as service

    other = Dataset.no_workspace_objects.create(
        name="Retired", organization=organization, workspace=workspace, user=user
    )
    base = service.list_results_runs

    def catalog(request, dataset_id, query):
        if str(dataset_id) != str(other.id):
            return base(request, dataset_id, query)
        return {
            "results": [],
            "metric_defs": [{"key": KEY, "name": "Quality", "higher_is_better": True}],
            "count": 0,
            "has_more": False,
            "next": None,
            "baseline_run_id": None,
        }

    with patch("model_hub.services.leaderboards.list_results_runs", catalog):
        board = create(
            auth_client, source, dataset_ids=[str(source[0].id), str(other.id)]
        )
    Dataset.no_workspace_objects.filter(pk=other.pk).update(deleted=True)
    response = auth_client.patch(
        detail(board), {"sort": {"column": KEY, "dir": "asc"}}, format="json"
    )
    assert response.status_code == 200, response.data
    assert response.data["result"]["definition"]["sort"] == {
        "column": KEY,
        "dir": "asc",
    }
    assert response.data["result"]["unavailable_dataset_count"] == 1


def test_a_sort_must_name_one_of_the_board_columns(auth_client, source):
    board = create(auth_client, source)
    response = auth_client.patch(
        detail(board), {"sort": {"column": "eval:absent", "dir": "asc"}}, format="json"
    )
    assert response.status_code == 400, response.data


def test_tied_runs_use_competition_ranking_1_1_3_desc_and_asc(auth_client, source):
    # source starts with #10 (0.8) and #2 (0.8); add a third scored run at 0.6
    # and a fourth at 0.6 so competition ranks are 1, 1, 3, 3 (desc) and 1, 1, 3, 3 (asc).
    third = {
        "run_id": str(uuid.uuid4()),
        "label": "#5",
        "name": "Third",
        "experiment_id": None,
        "experiment_name": None,
        "status": "completed",
        "created_at": "2026-01-01T00:00:00Z",
        "metrics": {KEY: {"value": 0.6, "n": 2}},
    }
    fourth = {
        "run_id": str(uuid.uuid4()),
        "label": "#12",
        "name": "Fourth",
        "experiment_id": None,
        "experiment_name": None,
        "status": "completed",
        "created_at": "2026-01-01T00:00:00Z",
        "metrics": {KEY: {"value": 0.6, "n": 2}},
    }
    source[1].extend([third, fourth])

    board = create(auth_client, source)
    assert [(r["label"], r["rank"]) for r in board["rows"]] == [
        ("#2", 1),
        ("#10", 1),
        ("#5", 3),
        ("#12", 3),
    ]

    # Global competition rank 3 is preserved on later pages.
    page_three = auth_client.get(detail(board), {"limit": 1, "offset": 2})
    assert page_three.status_code == 200
    assert [(r["label"], r["rank"]) for r in page_three.data["result"]["rows"]] == [
        ("#5", 3)
    ]

    # Ascending sort also applies competition ranking (1, 1, 3, 3).
    asc = auth_client.patch(
        detail(board), {"sort": {"column": KEY, "dir": "asc"}}, format="json"
    )
    assert asc.status_code == 200, asc.data
    assert [(r["label"], r["rank"]) for r in asc.data["result"]["rows"]] == [
        ("#5", 1),
        ("#12", 1),
        ("#2", 3),
        ("#10", 3),
    ]


def test_a_column_mapped_eval_of_two_experiments_is_one_board_column(
    auth_client, organization, workspace, user, prompt_version
):
    """Each experiment maps ``expected`` to its own copy of the dataset's column."""
    dataset = make_dataset(organization, workspace, user)
    template = make_code_eval(organization, workspace)
    runs = []
    for name, scores in (("first", [0.2, 0.4]), ("second", [0.8, 1.0])):
        world = make_experiment(dataset, user, prompt_version, name=name)
        metric = world.attach_eval(template)
        runs.append(world.record_run([f"{name} 1", f"{name} 2"], scores=scores))
        assert metric.config["mapping"]["expected"] == str(world.columns["expected"].id)
    assert runs[0].dataset_version_id != runs[1].dataset_version_id

    catalog = auth_client.get(f"/model-hub/datasets/{dataset.id}/runs/?include=metrics")
    assert catalog.status_code == 200, catalog.data
    catalog = catalog.data["result"]
    (column,) = catalog["metric_defs"]
    assert sorted(column["runs"]) == sorted(str(run.id) for run in runs)
    # Compare offers the two runs as one comparable pair, on the same evaluator.
    assert len({run["comparison_group"] for run in catalog["results"]}) == 1

    board = auth_client.post(
        URL,
        {
            "name": "Expected match",
            "dataset_ids": [str(dataset.id)],
            "columns": [{"key": column["key"]}],
            "sort": {"column": column["key"], "dir": "desc"},
        },
        format="json",
    )
    assert board.status_code == 200, board.data
    board = board.data["result"]
    assert [
        (row["run_id"], row["rank"], row["values"][column["key"]])
        for row in board["rows"]
    ] == [
        (str(runs[1].id), 1, pytest.approx(0.9)),
        (str(runs[0].id), 2, pytest.approx(0.3)),
    ]
    assert board["unranked"] == []
    assert board["left_out"] == {
        "no_value": 0,
        "not_finished": 0,
        "failed": 0,
        "stopped": 0,
    }
