"""What the dataset list shows, filters and saves, through the real routes.

Signs in with a real token: the workspace write check runs in authentication,
which ``force_authenticate`` skips.
"""

import json
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from agent_playground.models.graph import Graph
from model_hub.models.choices import DataTypeChoices, SourceChoices, StatusType
from model_hub.models.dataset_folders import DatasetFolder
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.dataset_stars import DatasetStar
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.dataset_query import DatasetQueryResponseSerializer
from model_hub.serializers.dataset_views import (
    DatasetViewListResponseSerializer,
    DatasetViewResponseSerializer,
)
from model_hub.services import dataset_query
from model_hub.tasks import develop_dataset as synthetic_tasks
from model_hub.tests.test_dataset_creation_import_api import (
    _patch_hf_preview,
    _patch_hf_start_activity,
    _patch_usage,
)
from model_hub.tests.test_datasets_list_query_folders_stars import (
    _create_user_with_membership,
    _jwt_client,
    _make_dataset,
    _setup_multi_tenant_env,
)
from model_hub.tests.test_results_launch_reads import (
    pinned_run,
    record,
    run_for,
    score_record,
    seed,
)
from model_hub.views.datasets.create import file_upload
from model_hub.views.utils import utils as view_utils
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.saved_view import SavedView

pytestmark = pytest.mark.django_db

QUERY_URL = "/model-hub/datasets/query/"
VIEWS_URL = "/model-hub/r3/saved-views/"


@pytest.fixture
def env(db):
    env = _setup_multi_tenant_env()
    org, workspace, admin = env["org_a"], env["ws_a1"], env["admin_a1"]
    return SimpleNamespace(
        **env,
        org=org,
        workspace=workspace,
        admin=admin,
        client=_jwt_client(admin, org, workspace),
        viewer=_jwt_client(env["viewer_a1"], org, workspace),
    )


def _graph(env, name, workspace=None, **fields):
    return Graph.no_workspace_objects.create(
        organization=env.org,
        workspace=workspace or env.workspace,
        name=name,
        created_by=env.admin,
        **fields,
    )


def _save(client, dataset, **body):
    return client.put(
        f"/model-hub/develops/{dataset.id}/edit_dataset_behavior/", body, format="json"
    )


def _query(client, *conditions, **params):
    if conditions:
        params["filters"] = json.dumps(
            [
                {
                    "column_id": column,
                    "filter_config": {"filter_op": op, "filter_value": value},
                }
                for column, op, value in conditions
            ]
        )
    response = client.get(QUERY_URL, params)
    assert response.status_code == status.HTTP_200_OK, response.json()
    DatasetQueryResponseSerializer(data=response.json()).is_valid(raise_exception=True)
    return response.json()["result"]


def _names(result):
    return [row["name"] for row in result["datasets"]]


# ------------------------------------------------------------ metadata saves


def test_metadata_is_merged_saved_and_shown_in_the_list(env):
    dataset = _make_dataset(
        env.org, env.workspace, env.admin, "Tickets", metadata={"tier": 1, "old": "x"}
    )

    saved = _save(
        env.client, dataset, metadata={"domain": "billing", "tier": 2, "old": None}
    )

    assert saved.status_code == status.HTTP_200_OK, saved.json()
    dataset.refresh_from_db()
    assert dataset.metadata == {"tier": 2, "domain": "billing"}
    (row,) = _query(env.client, include_facets="false")["datasets"]
    assert row["metadata"] == {"tier": 2, "domain": "billing"}
    found = _query(env.client, ("metadata.domain", "in", ["billing"]))
    assert _names(found) == ["Tickets"]


@pytest.mark.parametrize(
    ("metadata", "sentence"),
    [
        ({"Bad Key": "x"}, "must start with a lowercase letter"),
        ({"domain": ["a"]}, "not a list"),
        ({"domain": "x" * 201}, "longer than 200 characters"),
        ({"domain": "a\x00b"}, "cannot be stored"),
        ({f"k{i}": i for i in range(31)}, "up to 30 metadata keys"),
        ({"kind": "rows"}, "can't be changed"),
        ({"kind": None}, "can't be changed"),
        ("text", "key: value pairs"),
        (None, "may not be null"),
    ],
)
def test_refused_metadata_says_why_and_keeps_what_was_stored(env, metadata, sentence):
    stored = {"kind": "task_suite", "tier": 1}
    dataset = _make_dataset(
        env.org, env.workspace, env.admin, "Suite", metadata=dict(stored)
    )

    refused = _save(env.client, dataset, metadata=metadata, description="new")

    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
    assert sentence in refused.json()["result"]
    dataset.refresh_from_db()
    assert dataset.metadata == stored
    assert dataset.description == ""


def test_half_a_character_in_metadata_is_refused(env):
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Tickets")
    refused = env.client.put(
        f"/model-hub/develops/{dataset.id}/edit_dataset_behavior/",
        r'{"metadata": {"domain": "\ud800"}}',
        content_type="application/json",
    )
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    assert "cannot be stored" in refused.json()["result"]


def test_a_save_without_metadata_or_agents_keeps_both(env):
    graph = _graph(env, "Support Bot")
    dataset = _make_dataset(
        env.org,
        env.workspace,
        env.admin,
        "Tickets",
        metadata={"tier": 1},
        agent_ids=[graph.id],
    )

    assert _save(env.client, dataset, dataset_name="Renamed").status_code == 200

    dataset.refresh_from_db()
    assert dataset.metadata == {"tier": 1}
    assert dataset.dataset_config == {"agent_ids": [str(graph.id)]}


# -------------------------------------------------------------- agent saves


def test_agents_are_attached_detached_shown_and_filtered(env):
    kept, dropped = _graph(env, "Support Bot"), _graph(env, "Billing Bot")
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Tickets")
    _make_dataset(env.org, env.workspace, env.admin, "Unattached")
    # Older datasets hold no configuration at all.
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(dataset_config=None)

    saved = _save(env.client, dataset, attach_agent_ids=[str(kept.id), str(dropped.id)])
    assert saved.status_code == status.HTTP_200_OK, saved.json()
    rows = {r["name"]: r for r in _query(env.client)["datasets"]}
    assert rows["Tickets"]["agents"] == [
        {"id": str(kept.id), "name": "Support Bot"},
        {"id": str(dropped.id), "name": "Billing Bot"},
    ]
    found = _query(env.client, ("agent", "in", [str(dropped.id)]))
    assert _names(found) == ["Tickets"]

    saved = _save(env.client, dataset, detach_agent_ids=[str(dropped.id)])
    assert saved.status_code == status.HTTP_200_OK, saved.json()
    dataset.refresh_from_db()
    assert dataset.dataset_config == {"agent_ids": [str(kept.id)]}
    assert _query(env.client, ("agent", "in", [str(dropped.id)]))["total_count"] == 0


def test_agents_keep_the_other_settings_and_other_workspaces_attachments(env):
    foreign = _graph(env, "Other workspace bot", env.ws_a2)
    deleted = _graph(env, "Deleted bot", deleted=True)
    graph = _graph(env, "Support Bot")
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Copy")
    dataset.dataset_config = {
        "environment_labels": ["canary"],
        "agent_ids": [str(foreign.id), str(deleted.id)],
    }
    dataset.save()

    # A graph this workspace cannot see is not detached, and nobody learns of it.
    saved = _save(
        env.client,
        dataset,
        attach_agent_ids=[str(graph.id)],
        detach_agent_ids=[str(foreign.id)],
    )

    assert saved.status_code == status.HTTP_200_OK, saved.json()
    dataset.refresh_from_db()
    assert dataset.dataset_config == {
        "environment_labels": ["canary"],
        "agent_ids": [str(foreign.id), str(graph.id)],
    }


def test_an_agent_of_another_workspace_or_too_many_agents_are_refused(env):
    foreign = _graph(env, "Other workspace bot", env.ws_a2)
    many = [_graph(env, f"Bot {i}") for i in range(21)]
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Tickets")

    outside = _save(env.client, dataset, attach_agent_ids=[str(foreign.id)])
    assert outside.status_code == status.HTTP_400_BAD_REQUEST
    assert outside.json()["result"] == (
        f"Agent {foreign.id} doesn't exist in this workspace."
    )
    over = _save(env.client, dataset, attach_agent_ids=[str(g.id) for g in many])
    assert over.status_code == status.HTTP_400_BAD_REQUEST
    assert over.json()["result"] == "A dataset can be attached to up to 20 agents."
    dataset.refresh_from_db()
    assert dataset.dataset_config == {}


def test_only_people_who_can_edit_save_metadata_and_agents(env):
    graph = _graph(env, "Support Bot")
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Tickets")
    operator = _create_user_with_membership(
        env.org,
        env.workspace,
        org_role=OrganizationRoles.OPERATOR,
        org_level=Level.OPERATOR,
        ws_role=OrganizationRoles.WORKSPACE_OPERATOR,
        ws_level=Level.WORKSPACE_OPERATOR,
        prefix="operator",
    )
    other_workspace = _jwt_client(env.admin_a2, env.org, env.ws_a2)

    bodies = ({"metadata": {"a": 1}}, {"attach_agent_ids": [str(graph.id)]})
    for body in bodies:
        for client in (env.viewer, _jwt_client(operator, env.org, env.workspace)):
            assert _save(client, dataset, **body).status_code == 403
        assert _save(other_workspace, dataset, **body).status_code == 404
    dataset.refresh_from_db()
    assert (dataset.metadata, dataset.dataset_config) == ({}, {})


# --------------------------------------------------------------- list reads


def _shelf(env):
    folder = DatasetFolder.objects.create(
        organization=env.org, workspace=env.workspace, path="support/billing"
    )
    graph = _graph(env, "Support Bot")
    first = _make_dataset(
        env.org,
        env.workspace,
        env.admin,
        "alpha Tickets",
        description="Refund transcripts",
        tags=["billing", "p0"],
        metadata={"tier": 1, "active": True},
        folder=folder,
        agent_ids=[graph.id],
    )
    second = _make_dataset(
        env.org, env.workspace, env.viewer_a1, "Beta 100% sure", tags=["eval"]
    )
    third = _make_dataset(env.org, env.workspace, None, "Gamma", source="observe")
    Column.objects.create(
        dataset=third,
        name="refund_reason",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    Row.objects.create(dataset=second, order=0)
    DatasetStar.objects.create(dataset=second, user=env.admin)
    DatasetStar.objects.create(dataset=first, user=env.viewer_a1)
    return first, second, third


def test_the_plain_page_carries_every_field_the_list_shows_and_edits(env):
    first, _, _ = _shelf(env)

    result = _query(env.client, include_facets="false")

    assert result["facets"] == {}
    assert result["total_count"] == 3
    # The person's own starred dataset leads, then the newest.
    assert _names(result) == ["Beta 100% sure", "Gamma", "alpha Tickets"]
    rows = {row["name"]: row for row in result["datasets"]}
    assert rows["Beta 100% sure"]["starred"] is True
    assert rows["Beta 100% sure"]["number_of_datapoints"] == 1
    alpha = rows["alpha Tickets"]
    assert alpha["id"] == str(first.id)
    assert alpha["starred"] is False
    assert alpha["folder"] == "support/billing"
    assert alpha["created_by_name"] == env.admin.name
    assert alpha["metadata"] == {"tier": 1, "active": True}
    assert [agent["name"] for agent in alpha["agents"]] == ["Support Bot"]
    # A dataset without an owner says so.
    assert rows["Gamma"]["created_by_name"] is None


def test_the_plain_page_reads_only_the_shown_datasets(env, monkeypatch):
    for index in range(7):
        _make_dataset(env.org, env.workspace, env.admin, f"Dataset {index}")

    def read_all(*args, **kwargs):
        raise AssertionError("the plain page must not read every dataset")

    monkeypatch.setattr(dataset_query, "_entries", read_all)
    seen = []
    for page in range(4):
        with CaptureQueriesContext(connection) as queries:
            result = _query(
                env.client, include_facets="false", page=page, page_size=2, sort="[]"
            )
        assert result["total_count"] == 7
        assert result["total_pages"] == 4
        assert len(queries) < 40
        seen += _names(result)
    assert seen == [f"Dataset {index}" for index in reversed(range(7))]


@pytest.mark.parametrize("starred", [True, False])
def test_starred_and_folder_pages_read_only_their_datasets(env, monkeypatch, starred):
    _shelf(env)
    monkeypatch.setattr(dataset_query, "_entries", lambda *a, **k: pytest.fail("all"))
    condition = (
        ("starred", "equals", True) if starred else ("folder", "starts_with", "support")
    )
    result = _query(env.client, condition, include_facets="false")
    assert _names(result) == (["Beta 100% sure"] if starred else ["alpha Tickets"])


def test_the_value_lists_come_from_every_dataset(env):
    _shelf(env)

    facets = _query(env.client, page_size=1)["facets"]

    assert [v["value"] for v in facets["source"]] == ["build", "observe"]
    assert {v["value"] for v in facets["owner"]} == {env.admin.name, "viewer-a1"}
    assert {v["value"] for v in facets["tag"]} == {"billing", "p0", "eval"}
    assert [v["label"] for v in facets["agent"]] == ["Support Bot"]
    assert list(facets["metadata"]) == ["active", "tier"]


@pytest.mark.parametrize(
    ("search", "names"),
    [
        ("REFUND", ["Gamma", "alpha Tickets"]),
        ("P0", ["alpha Tickets"]),
        ("0% s", ["Beta 100% sure"]),
        # Never a match across two tags or on how the tags are stored.
        ('", "', []),
        ("billingp0", []),
    ],
)
def test_search_reads_names_descriptions_tags_and_columns(env, search, names):
    _shelf(env)
    for facets in ("true", "false"):
        result = _query(env.client, search_text=search, include_facets=facets)
        assert _names(result) == names


# Conditions the database answers give what the Python rules give.
@pytest.mark.parametrize(
    "condition",
    [
        ("name", "equals", "ALPHA tickets"),
        ("name", "contains", "100%"),
        ("name", "contains", "a_t"),
        ("name", "starts_with", "beta"),
        ("name", "ends_with", "MA"),
        ("source", "equals", "observe"),
        ("source", "in", ["build", "demo"]),
        ("owner", "in", ["viewer-a1"]),
        ("owner", "equals", "admin-a1"),
        ("tag", "equals", "p0"),
        ("tag", "in", ["eval", "billing"]),
        ("folder", "equals", "support/billing"),
        ("folder", "equals", "support"),
        ("folder", "starts_with", "support"),
        ("folder", "starts_with", "supp"),
        ("folder", "is_null", None),
        ("starred", "equals", True),
        ("starred", "equals", False),
        ("created", "greater_than", "2020-01-01"),
        ("created", "less_than", "2020-01-01"),
        ("updated", "between", ["2020-01-01", "2100-01-01"]),
        ("updated", "not_between", ["2020-01-01", "2100-01-01"]),
        ("updated", "less_than_or_equal", "2100-01-01"),
        ("created", "not_equals", "2020-01-01"),
        ("created", "equals", "2020-01-01"),
        ("created", "greater_than_or_equal", "2020-01-01"),
    ],
)
def test_database_conditions_match_the_python_rules(env, monkeypatch, condition):
    _shelf(env)
    answered = _query(env.client, condition, include_facets="false")
    monkeypatch.setattr(dataset_query, "_sql_condition", lambda *args: None)
    expected = _query(env.client, condition, include_facets="false")
    assert _names(answered) == _names(expected)
    assert answered["total_count"] == expected["total_count"]


def test_rows_and_experiments_sort_and_filter(env):
    _, second, third = _shelf(env)
    Row.objects.create(dataset=third, order=0)
    Row.objects.create(dataset=third, order=1)

    rows = [{"column_id": "number_of_datapoints", "type": "descending"}]
    for facets in ("true", "false"):
        result = _query(
            env.client,
            sort=json.dumps(rows),
            starred_first="false",
            include_facets=facets,
        )
        assert _names(result) == ["Gamma", "Beta 100% sure", "alpha Tickets"]
    assert _names(_query(env.client, ("rows", "between", [1, 1]))) == [second.name]
    assert _query(env.client, ("experiments", "greater_than", 0))["total_count"] == 0


@pytest.mark.parametrize("text", ["a\x00", "\ud800"])
def test_an_unstorable_character_in_a_filter_is_refused(env, text):
    response = env.client.get(
        QUERY_URL,
        {
            "filters": json.dumps(
                [
                    {
                        "column_id": "name",
                        "filter_config": {
                            "filter_op": "contains",
                            "filter_value": text,
                        },
                    }
                ]
            )
        },
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


# ------------------------------------------------------- baseline and best


def _finished(env, name, scores, *, higher=True):
    """A dataset with one finished run per list of scores, oldest first."""
    dataset, version, examples = seed(env.org, env.workspace, env.admin, count=2)
    dataset.name = name
    dataset.save()
    runs = []
    for values in scores:
        run, binding = pinned_run(
            version, examples, env.admin, output_type="numeric", higher=higher
        )
        for example, value in zip(examples, values, strict=True):
            score_record(run, example, binding, value)
        runs.append(run)
    return dataset, runs


def _pin(env, dataset, run):
    response = env.client.put(
        f"/model-hub/datasets/{dataset.id}/baseline/",
        {"run_id": str(run.id)},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()


def test_baseline_and_best_filter_by_the_runs_recorded_scores(env):
    strong, runs = _finished(env, "Strong", [[0.5, 0.7], [1.0, 0.8]])
    _pin(env, strong, runs[0])
    weak, runs = _finished(env, "Weak", [[0.2, 0.2]])
    _pin(env, weak, runs[0])
    _finished(env, "Unpinned", [[0.95, 0.95]])
    _make_dataset(env.org, env.workspace, env.admin, "No runs")

    baseline = _query(env.client, ("baseline", "greater_than", 0.55))
    assert _names(baseline) == ["Strong"]
    # A dataset without a baseline is counted, never told as below the limit.
    assert baseline["left_out"] == {"baseline": 2}
    assert _names(_query(env.client, ("baseline", "between", [0.59, 0.61]))) == [
        "Strong"
    ]

    best = _query(env.client, ("best", "greater_than", 0.85))
    assert sorted(_names(best)) == ["Strong", "Unpinned"]
    assert best["left_out"] == {"best": 1}
    both = _query(
        env.client, ("name", "contains", "strong"), ("best", "less_than", 0.85)
    )
    assert (both["total_count"], both["left_out"]) == (0, {})


def test_best_is_the_lowest_score_when_lower_is_better(env):
    _finished(env, "Latency", [[0.4, 0.4], [0.1, 0.1]], higher=False)
    assert _names(_query(env.client, ("best", "less_than", 0.2))) == ["Latency"]


def test_unfinished_and_failed_results_have_no_score(env):
    dataset, runs = _finished(env, "Running", [[0.9, 0.9]])
    runs[0].status = "running"
    runs[0].save(update_fields=["status"])
    result = _query(env.client, ("best", "greater_than", 0))
    assert (result["total_count"], result["left_out"]) == (0, {"best": 1})


def test_an_uploaded_run_without_evaluations_scores_its_pass_rate(env):
    dataset, version, examples = seed(env.org, env.workspace, env.admin, count=2)
    run = run_for(version, examples)
    record(run, examples[0])
    record(run, examples[1], status="failed", error={"message": "boom"})
    _pin(env, dataset, run)
    found = _query(env.client, ("baseline", "between", [0.5, 0.5]))
    assert found["total_count"] == 1


def test_too_many_results_are_refused_with_a_sentence(env, monkeypatch):
    from model_hub.services import dataset_scores

    _finished(env, "Large", [[0.9, 0.9]])
    monkeypatch.setattr(dataset_scores, "MAX_RESULTS", 1)
    response = env.client.get(
        QUERY_URL,
        {
            "filters": json.dumps(
                [
                    {
                        "column_id": "best",
                        "filter_config": {
                            "filter_op": "greater_than",
                            "filter_value": 0,
                        },
                    }
                ]
            )
        },
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "too many results" in response.json()["result"]


# --------------------------------------------- datasets closed to some people


def _member(env, prefix):
    return _create_user_with_membership(
        env.org,
        env.workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix=prefix,
    )


def _set_access(env, dataset, *, workspace_level=None, grants=()):
    """Save levels beside those the dataset has, as an earlier build did."""
    saved, _ = DatasetAccessRecord.objects.get_or_create(dataset=dataset)
    saved.workspace_level = workspace_level or saved.workspace_level
    people = {grant["user_id"] for grant in grants}
    saved.grants = [g for g in saved.grants if g["user_id"] not in people] + [
        {
            **grant,
            "granted_by": {"id": str(env.admin.pk), "name": env.admin.name},
            "granted_at": timezone.now().isoformat(),
        }
        for grant in grants
    ]
    saved.save()


def test_a_closed_dataset_is_in_no_list_search_filter_or_count(env):
    folder = DatasetFolder.objects.create(
        organization=env.org, workspace=env.workspace, path="secret"
    )
    closed, runs = _finished(env, "Closed", [[0.9, 0.9]])
    _pin(env, closed, runs[0])
    Dataset.no_workspace_objects.filter(pk=closed.pk).update(
        folder=folder, tags=["hush"], metadata={"tier": 1}
    )
    _make_dataset(env.org, env.workspace, env.admin, "Open")
    DatasetStar.objects.create(dataset=closed, user=env.viewer_a1)
    _set_access(env, closed, workspace_level="none")

    plain = _query(env.viewer, include_facets="false")
    assert (_names(plain), plain["total_count"]) == (["Open"], 1)
    full = _query(env.viewer, group_by="tag")
    assert (_names(full), full["total_count"]) == (["Open"], 1)
    assert [group["label"] for group in full["groups"]] == ["No tag"]
    assert (full["folders"], full["metadata_types"]) == ([], {})
    assert (full["facets"]["tag"], full["facets"]["metadata"]) == ([], {})
    for search in ("closed", "hush"):
        assert _query(env.viewer, search_text=search)["total_count"] == 0
    # A score filter tells nothing of its results, not even that it has some.
    for field in ("baseline", "best"):
        scored = _query(env.viewer, (field, "greater_than", 0))
        assert (scored["total_count"], scored["left_out"]) == (0, {field: 1})
        assert _names(_query(env.client, (field, "greater_than", 0))) == ["Closed"]

    def folder_counts(client):
        response = client.get("/model-hub/dataset-folders/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        (secret,) = result["folders"]
        return [
            result["all_count"],
            result["no_folder_count"],
            result["starred_count"],
            secret["total"],
        ]

    # The folder rail counts what the list shows.
    assert folder_counts(env.viewer) == [1, 1, 0, 0]
    assert folder_counts(env.client) == [2, 1, 0, 1]


def test_the_list_shows_a_dataset_to_the_people_who_can_open_it(env):
    owner, other = _member(env, "owner"), _member(env, "other")
    dataset = _make_dataset(env.org, env.workspace, owner, "Closed")
    clients = {
        "admin": env.client,
        "owner": _jwt_client(owner, env.org, env.workspace),
        "other": _jwt_client(other, env.org, env.workspace),
        "viewer": env.viewer,
    }

    def listed_for():
        listed = [
            who
            for who, client in clients.items()
            if _names(_query(client, include_facets="false")) == ["Closed"]
        ]
        # The same people the dataset's own access answer lets in.
        access = f"/model-hub/datasets/{dataset.id}/access/"
        assert listed == [
            who
            for who, client in clients.items()
            if client.get(access).status_code == status.HTTP_200_OK
        ]
        return listed

    assert listed_for() == ["admin", "owner", "other", "viewer"]
    _set_access(env, dataset, workspace_level="none")
    assert listed_for() == ["admin", "owner"]
    _set_access(env, dataset, grants=[{"user_id": str(other.pk), "level": "view"}])
    assert listed_for() == ["admin", "owner", "other"]
    # "No access" for one person closes a dataset the workspace can use.
    _set_access(
        env,
        dataset,
        workspace_level="edit_run",
        grants=[{"user_id": str(other.pk), "level": "none"}],
    )
    assert listed_for() == ["admin", "owner", "viewer"]


def test_metadata_and_agents_need_edit_access_to_this_dataset(env):
    member = _member(env, "member")
    client = _jwt_client(member, env.org, env.workspace)
    graph = _graph(env, "Support Bot")
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Tickets")
    bodies = ({"metadata": {"a": 1}}, {"attach_agent_ids": [str(graph.id)]})

    for level in ("none", "view", "view_download"):
        _set_access(env, dataset, grants=[{"user_id": str(member.pk), "level": level}])
        for body in bodies:
            refused = _save(client, dataset, **body)
            assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
            assert "You need edit access" in refused.json()["result"]
    dataset.refresh_from_db()
    assert (dataset.metadata, dataset.dataset_config) == ({}, {})

    _set_access(env, dataset, grants=[{"user_id": str(member.pk), "level": "edit"}])
    for body in bodies:
        assert _save(client, dataset, **body).status_code == status.HTTP_200_OK
    dataset.refresh_from_db()
    assert dataset.metadata == {"a": 1}
    assert dataset.dataset_config == {"agent_ids": [str(graph.id)]}


# ------------------------------------------- what people set while a job runs


def _organize(env, dataset):
    """Rename, describe and move the dataset, as a person does in the list."""
    folder = DatasetFolder.objects.create(
        organization=env.org, workspace=env.workspace, path="support"
    )
    graph = _graph(env, "Support Bot")
    saved = _save(
        env.client,
        dataset,
        dataset_name="Renamed",
        metadata={"tier": 1},
        attach_agent_ids=[str(graph.id)],
    )
    assert saved.status_code == status.HTTP_200_OK, saved.json()
    moved = env.client.post(
        "/model-hub/dataset-folders/move-datasets/",
        {"dataset_ids": [str(dataset.id)], "folder_id": str(folder.id)},
        format="json",
    )
    assert moved.status_code == status.HTTP_200_OK, moved.json()


def _organized(dataset, **metadata):
    """The stored dataset, which must still be as ``_organize`` left it."""
    stored = Dataset.no_workspace_objects.select_related("folder").get(pk=dataset.pk)
    assert stored.name == "Renamed"
    assert stored.metadata == {"tier": 1, **metadata}
    assert stored.folder is not None and stored.folder.path == "support"
    graph = Graph.no_workspace_objects.get(name="Support Bot")
    assert stored.dataset_config.get("agent_ids") == [str(graph.id)]
    return stored


def _delete(env, dataset):
    response = env.client.delete(
        "/model-hub/develops/delete_dataset/",
        {"dataset_ids": [str(dataset.id)]},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()


def _uploaded(env, monkeypatch, tmp_path):
    """A dataset whose file waits for the import job, and that job."""
    path = tmp_path / "rows.csv"
    path.write_text("input,output\nhello,world\n", encoding="utf-8")
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Upload")
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        dataset_config={
            "dataset_source_local": True,
            "file_processing_status": "queued",
        }
    )
    monkeypatch.setattr(
        file_upload, "download_file_from_minio", lambda *args, **kwargs: str(path)
    )

    def run():
        file_upload.process_dataset_from_file.run_sync(
            str(dataset.id), "minio://rows.csv", "rows.csv"
        )

    return dataset, run


def _before(monkeypatch, module, name, person):
    """Let a person act just before the job's own step ``name``."""
    step = getattr(module, name)

    def wrapped(*args, **kwargs):
        person()
        return step(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapped)


@pytest.mark.django_db(transaction=True)
def test_a_file_import_keeps_what_people_set_meanwhile(env, monkeypatch, tmp_path):
    dataset, run_import = _uploaded(env, monkeypatch, tmp_path)
    _before(
        monkeypatch,
        file_upload,
        "download_file_from_minio",
        lambda: _organize(env, dataset),
    )

    def add_metadata():
        saved = _save(env.client, dataset, metadata={"domain": "billing"})
        assert saved.status_code == status.HTTP_200_OK, saved.json()

    _before(monkeypatch, file_upload, "handle_columns_bulk", add_metadata)

    run_import()

    stored = _organized(dataset, domain="billing")
    assert stored.dataset_config["file_processing_status"] == "completed"
    assert stored.dataset_config["dataset_source_local"] is True
    assert stored.dataset_config["total_rows"] == 1
    assert len(stored.column_order) == 2
    assert set(stored.column_config) == set(stored.column_order)
    assert Row.no_workspace_objects.filter(dataset=dataset).count() == 1


@pytest.mark.django_db(transaction=True)
def test_a_failed_file_import_keeps_what_people_set(env, monkeypatch, tmp_path):
    dataset, run_import = _uploaded(env, monkeypatch, tmp_path)

    def fail():
        _organize(env, dataset)
        raise OSError("The file is gone.")

    _before(monkeypatch, file_upload, "download_file_from_minio", fail)

    with pytest.raises(OSError):
        run_import()

    stored = _organized(dataset)
    assert stored.dataset_config["file_processing_status"] == "failed"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("step", ["download_file_from_minio", "handle_columns_bulk"])
def test_a_dataset_deleted_during_its_file_import_stays_deleted(
    env, monkeypatch, tmp_path, step
):
    dataset, run_import = _uploaded(env, monkeypatch, tmp_path)
    _before(monkeypatch, file_upload, step, lambda: _delete(env, dataset))

    run_import()

    assert Dataset.all_objects.get(pk=dataset.pk).deleted is True
    assert _query(env.client)["total_count"] == 0
    if step == "download_file_from_minio":
        # The import stops before it writes the rows of a deleted dataset.
        assert not Row.no_workspace_objects.filter(dataset=dataset).exists()


@pytest.fixture
def generate(env, monkeypatch):
    """Run the synthetic data job while a person changes its dataset."""

    def run(person):
        dataset = _make_dataset(env.org, env.workspace, env.admin, "Synthetic")
        column = Column.objects.create(
            dataset=dataset,
            name="question",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        row = Row.objects.create(dataset=dataset, order=0)
        cell = Cell.objects.create(dataset=dataset, column=column, row=row, value="")

        class Agent:
            def __init__(self, **kwargs):
                pass

            def generate_and_validate(self, payload):
                person(dataset)
                return pd.DataFrame({"question": ["Where is my order?"]})

            def should_continue(self):
                return True

            def update_current_creation(self, percent):
                pass

        monkeypatch.setattr(synthetic_tasks, "SyntheticDataAgent", Agent)
        monkeypatch.setattr(synthetic_tasks, "SyntheticTaskManager", MagicMock())
        monkeypatch.setattr(
            synthetic_tasks,
            "EvalRecommender",
            lambda **kwargs: SimpleNamespace(recommend_evals=lambda: {}),
        )
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
        )
        synthetic_tasks.create_synthetic_dataset._original_func(
            validated_data={
                "dataset": {
                    "name": "Synthetic",
                    "description": "Delivery questions",
                    "objective": "Test",
                    "patterns": "",
                },
                "columns": [
                    {"name": "question", "data_type": "text", "description": "Text"}
                ],
                "num_rows": 1,
            },
            dataset_id=str(dataset.id),
            organization_id=str(env.org.id),
            creating_synthetic_dataset=False,
            request_uuid="request-1",
        )
        cell.refresh_from_db()
        assert cell.value == "Where is my order?"
        return dataset

    return run


def test_synthetic_generation_keeps_what_people_set_meanwhile(env, generate):
    dataset = generate(lambda dataset: _organize(env, dataset))

    stored = _organized(dataset)
    assert stored.status == StatusType.COMPLETED.value
    config = stored.dataset_config
    assert config["synthetic_generation_status"] == "completed"
    assert config["synthetic_generation_error"] is None
    assert config["eval_recommendations"] == ["Deterministic Evals"]


def test_a_dataset_deleted_during_its_generation_stays_deleted(env, generate):
    dataset = generate(lambda dataset: _delete(env, dataset))
    assert Dataset.all_objects.get(pk=dataset.pk).deleted is True


def test_recommendations_keep_what_people_set_meanwhile(env, monkeypatch):
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Source")
    organized = []

    def recommend():
        _organize(env, dataset)
        organized.append(Dataset.no_workspace_objects.get(pk=dataset.pk).updated_at)
        return {"recommended_evals": ["Tone"]}

    monkeypatch.setattr(
        view_utils,
        "EvalRecommender",
        lambda **kwargs: SimpleNamespace(recommend_evals=recommend),
    )
    view_utils.get_recommendations(dataset)

    stored = _organized(dataset)
    assert stored.dataset_config["eval_recommendations"] == [
        "Tone",
        "Deterministic Evals",
    ]
    # The duplicate made next takes its settings from this same object.
    assert dataset.dataset_config == stored.dataset_config
    # Being duplicated is no update of the source.
    assert stored.updated_at == organized[0]


def test_adding_hugging_face_rows_keeps_what_people_set_meanwhile(env, monkeypatch):
    module = "model_hub.views.datasets.add_rows.huggingface"
    dataset = _make_dataset(env.org, env.workspace, env.admin, "Rows")
    _patch_usage(monkeypatch, module)
    _patch_hf_preview(monkeypatch, module, column_name="question")
    _patch_hf_start_activity(monkeypatch, [])
    _before(
        monkeypatch,
        import_module(module),
        "load_hf_dataset_with_retries",
        lambda: _organize(env, dataset),
    )

    added = env.client.post(
        f"/model-hub/develops/{dataset.id}/add_rows_from_huggingface/",
        {
            "num_rows": 1,
            "huggingface_dataset_name": "future-agi/example",
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
        },
        format="json",
    )

    assert added.status_code == status.HTTP_200_OK, added.json()
    stored = _organized(dataset)
    column = Column.no_workspace_objects.get(dataset=dataset, name="question")
    assert stored.column_order == [str(column.id)]
    assert str(column.id) in stored.column_config


# ----------------------------------------------------- saved views of the list

STATE = {"q": "refund", "sort": "name:asc", "size": 25, "f": "[]", "group": "owner"}


def _create_view(client, name="Refunds", state=STATE, **body):
    return client.post(
        VIEWS_URL,
        {"surface": "datasetList", "name": name, "state": state, **body},
        format="json",
    )


def _list_views(client):
    response = client.get(VIEWS_URL, {"surface": "datasetList"})
    assert response.status_code == status.HTTP_200_OK, response.json()
    DatasetViewListResponseSerializer(data=response.json()).is_valid(
        raise_exception=True
    )
    return response.json()["result"]["results"]


def test_a_shared_list_view_reaches_the_workspace_and_no_other(env):
    saved = _create_view(env.client, shared=True)
    assert saved.status_code == status.HTTP_200_OK, saved.json()
    DatasetViewResponseSerializer(data=saved.json()).is_valid(raise_exception=True)
    view = saved.json()["result"]
    assert (view["surface"], view["state"]) == ("datasetList", STATE)
    assert _create_view(env.client, name="Mine").status_code == 200

    (seen,) = _list_views(env.viewer)
    assert seen["id"] == view["id"]
    assert seen["shared"] is True
    assert seen["mine"] is False
    assert seen["can_delete"] is False
    assert seen["created_by"] == env.admin.name
    assert [v["name"] for v in _list_views(env.client)] == ["Refunds", "Mine"]
    assert _list_views(_jwt_client(env.admin_a2, env.org, env.ws_a2)) == []
    assert _list_views(_jwt_client(env.admin_b, env.org_b, env.ws_b)) == []


def test_a_viewer_keeps_private_list_views_and_shares_none(env):
    assert _create_view(env.viewer, shared=True).status_code == 403
    mine = _create_view(env.viewer)
    assert mine.status_code == status.HTTP_200_OK, mine.json()
    view_id = mine.json()["result"]["id"]
    assert _list_views(env.client) == []

    # Nobody else reaches it, not even a workspace admin.
    assert env.client.delete(f"{VIEWS_URL}{view_id}/").status_code == 404
    assert env.viewer.delete(f"{VIEWS_URL}{view_id}/").status_code == 200
    assert _list_views(env.viewer) == []
    restored = env.viewer.post(
        VIEWS_URL, {"surface": "datasetList", "restore_id": view_id}, format="json"
    )
    assert restored.status_code == status.HTTP_200_OK, restored.json()
    assert [v["id"] for v in _list_views(env.viewer)] == [view_id]


def test_only_the_author_or_an_admin_deletes_a_shared_list_view(env):
    member = _create_user_with_membership(
        env.org,
        env.workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="member",
    )
    member_client = _jwt_client(member, env.org, env.workspace)
    view_id = _create_view(env.client, shared=True).json()["result"]["id"]
    theirs = _create_view(member_client, name="Theirs", shared=True)
    assert theirs.status_code == status.HTTP_200_OK, theirs.json()

    for client in (env.viewer, member_client):
        assert client.delete(f"{VIEWS_URL}{view_id}/").status_code == 403
    their_id = theirs.json()["result"]["id"]
    assert env.client.delete(f"{VIEWS_URL}{their_id}/").status_code == 200
    refused = env.viewer.post(
        VIEWS_URL, {"surface": "datasetList", "restore_id": their_id}, format="json"
    )
    assert refused.status_code == 403
    assert [v["name"] for v in _list_views(env.viewer)] == ["Refunds"]


def test_a_list_view_name_is_used_once_per_person(env):
    first = _create_view(env.client).json()["result"]["id"]
    again = _create_view(env.client)
    assert again.status_code == status.HTTP_409_CONFLICT
    assert again.json()["result"] == "A view with that name already exists."
    assert _create_view(env.viewer).status_code == status.HTTP_200_OK

    # A deleted view whose name was used again cannot come back over it.
    assert env.client.delete(f"{VIEWS_URL}{first}/").status_code == 200
    assert _create_view(env.client).status_code == status.HTTP_200_OK
    restored = env.client.post(
        VIEWS_URL, {"surface": "datasetList", "restore_id": first}, format="json"
    )
    assert restored.status_code == status.HTTP_409_CONFLICT


@pytest.mark.parametrize(
    "state",
    [
        {"unknown": 1},
        {"q": 1},
        {"size": "25"},
        {"layout": []},
        {"q": "a\x00"},
        {"q": "x" * 70000},
        [],
    ],
)
def test_a_list_view_state_the_page_cannot_save_is_refused(env, state):
    assert _create_view(env.client, state=state).status_code == 400
    assert not SavedView.objects.filter(tab_type=SavedView.DATASET_LIST_TAB).exists()


def test_a_grid_view_still_needs_its_dataset(env):
    refused = env.client.get(VIEWS_URL, {"surface": "grid"})
    assert refused.status_code == status.HTTP_400_BAD_REQUEST


def test_observe_does_not_list_the_dataset_list_views(env):
    _create_view(env.client)
    response = env.client.get("/tracer/saved-views/")
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["custom_views"] == []
