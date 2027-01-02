"""Experiment and skill tools through the real executor, with their guide."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from mcp_server.api_executor import APIExecutionError
from mcp_server.generated_registry import GeneratedToolRegistry
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.skills_hub import HubSkill
from model_hub.tests.test_mcp_experiments import (  # noqa: F401 - fixtures
    _body,
    _score,
    _variants,
    call,
    dataset,
    evaluator,
    prompt,
)

pytestmark = pytest.mark.django_db
SKILL = (
    "---\nname: refund-policy\ndescription: Use when a customer asks for a refund. "
    "Gives limits and steps.\n---\n# Steps\n"
)


def test_which_variant_won(call, dataset, evaluator, prompt):  # noqa: F811
    created = call("create_experiment", **_body(dataset, evaluator, _variants(prompt)))
    experiment = ExperimentsTable.objects.get(id=created["experiment_id"])
    _score(experiment, "v3-gpt-4o", ["Passed", "Passed", "Passed", "Failed"])
    _score(experiment, "v4-gpt-4o", ["Passed", None, None, None])
    results = call("get_experiment_results", experiment_id=created["experiment_id"])
    rows = {row["experiment_dataset_name"]: row for row in results["table_data"]}
    assert rows["v3-gpt-4o"]["Correctness"] == 75.0
    assert rows["v4-gpt-4o"]["scored_rows"] == {"Correctness": 1}


def test_experiments_of_a_period(call, dataset, evaluator, prompt):  # noqa: F811
    old, new = (
        call("create_experiment", **_body(dataset, evaluator, _variants(prompt)))
        for _ in range(2)
    )
    ExperimentsTable.objects.filter(id=old["experiment_id"]).update(
        created_at="2026-12-25T10:00:00Z", status="Failed"
    )
    for text in (
        'and(gte(created_at, "2026-12-24T00:00:00Z"), lt(created_at, "2026-12-27T00:00:00Z"))',
        'in(status, ["Failed", "Error"])',
    ):
        found = call("list_experiments", filter=text)["results"]
        assert [row["id"] for row in found] == [old["experiment_id"]], text
    assert call("list_experiments", filter='eq(tag, "release")')["results"] == []
    with pytest.raises(APIExecutionError) as refused:
        call("list_experiments", filter="created last week")
    assert refused.value.status_code == 400
    assert new


def test_create_experiment_shows_only_what_an_agent_can_use():
    tool = GeneratedToolRegistry.from_manifest().get("create_experiment")
    text = json.dumps(tool.input_schema)
    assert len(text) < 10_000
    for word in ("Harness", "A2a", "McpTool", "HttpExperiment"):
        assert word not in text
    entry = tool.input_schema["definitions"]["PromptConfigEntry"]["properties"]
    assert {"prompt_id", "prompt_version", "model", "messages"} <= set(entry)


def test_publish_reads_like_the_guide_says(call, user, workspace):  # noqa: F811
    limits = {"path": "references/limits.md", "content": "Up to 50 EUR."}
    root = {"path": "SKILL.md", "content": SKILL}
    first = {"files": [root, limits], "expected_head_version": None}
    planned = call("publish_skill", dry_run=True, expected_head_digest=None, **first)
    assert planned["action"] == "create"
    published = call(
        "publish_skill",
        labels=["staging"],
        tags=["support"],
        note="First",
        expected_digest=planned["candidate_digest"],
        **first,
    )
    # One changed file alone drops the others, and the dry run says so.
    alone = [{**root, "content": SKILL + "1. Read it."}]
    changes = call("publish_skill", files=alone, dry_run=True)["changes"]
    assert (changes["removed"], changes["modified"]) == (1, 1)

    listed = call("list_skills", search="refund", tag=["support", "billing"])
    row = listed["results"][0]
    call(
        "list_skills",
        frontmatter_key="name",
        frontmatter_op="equals",
        frontmatter_value="refund-policy",
        label="staging",
        sort="name",
        order="asc",
    )
    chunk = call(
        "read_skill_file",
        skill_id=row["id"],
        number=row["latest_version"],
        path="SKILL.md",
    )
    assert chunk["text"] == SKILL and chunk["eof"]
    with pytest.raises(APIExecutionError, match="the labels staging"):
        call("get_skill", name="refund-policy")
    assert call("get_skill", name="refund-policy", label="latest")["file_count"] == 2

    call(
        "publish_skill",
        files=[*alone, limits],
        expected_head_version=1,
        expected_head_digest=published["version"]["digest"],
    )
    with pytest.raises(APIExecutionError) as stale:
        call(
            "publish_skill",
            files=[{**root, "content": SKILL + "2."}, limits],
            expected_head_version=1,
            expected_head_digest=published["version"]["digest"],
        )
    assert stale.value.data["code"] == "stale_base"

    call(
        "set_skill_label",
        skill_id=row["id"],
        label="staging",
        version=2,
        expected_version=1,
        note="Release",
    )
    revision = call("list_skills")["results"][0]["release_revision"]
    call(
        "replace_skill_version_labels",
        skill_id=row["id"],
        number=2,
        labels=[],
        expected_release_revision=revision,
    )
    versions = call("list_skill_versions", skill_id=row["id"], page_size=5)["results"]
    assert [v["number"] for v in versions] == [2, 1] and versions[0]["labels"] == []
    call("update_skill_tags", skill_id=row["id"], tags=["support", "billing"])
    with pytest.raises(APIExecutionError):
        call("update_skill_tags", skill_id=row["id"])


@pytest.mark.parametrize("dry_run", [True, False])
def test_no_flag_publishes_a_suspected_secret(call, workspace, dry_run):  # noqa: F811
    files = [
        {"path": "SKILL.md", "content": SKILL + "password = 'hunter2Wq8zXkP4tLmN7'\n"}
    ]
    with pytest.raises(APIExecutionError) as refused:
        call("publish_skill", files=files, acknowledge_warnings=True, dry_run=dry_run)
    assert refused.value.data["code"] == "secret_suspected"
    assert "hunter2" not in json.dumps(refused.value.data)
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()


def test_usage_says_what_is_wrong_and_holds_no_app_links(call, monkeypatch):  # noqa: F811
    now = timezone.now()
    period = {"from": (now - timedelta(days=7)).isoformat(), "to": now.isoformat()}
    project = "0b0e4f5c-0000-4000-8000-000000000000"
    for sent, words in (
        ({"project_id": project, "agent": "triage"}, "service and agent together"),
        ({"service": "api", "agent": "triage"}, "An agent requires one project."),
        ({"group_by": "file"}, "Choose a skill to break down by file."),
        ({"skill_ids": "refund-policy"}, "comma-separated UUIDs"),
    ):
        with pytest.raises(APIExecutionError) as refused:
            call("get_skill_usage", **period, **sent)
        assert refused.value.status_code == 400
        assert words in str(refused.value), str(refused.value)
    from model_hub.services.skills_hub import runtime_api

    answer = {
        "rows": [
            {
                "traces": 3,
                "links": {"all": {}},
                "page_key": "1",
                "agent_rows": [{"traces": 3, "links": {}}],
            }
        ],
        "summary": {},
        "coverage": {},
        "diagnosis": {},
        "mismatch": None,
        "move": None,
        "failed_loads": {"total": 0, "links": {}},
        "next_cursor": None,
        "totals_note": "",
        "truncated": False,
    }
    with patch.object(runtime_api, "usage", return_value=answer):
        shown = call("get_skill_usage", **period)
    assert "links" not in json.dumps(shown)
    assert shown["rows"] == [{"traces": 3, "agent_rows": [{"traces": 3}]}]
