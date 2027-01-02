"""The examples in the Epoch tools' guide, each sent as an MCP caller would send it: an
example that its own view refuses teaches the wrong call."""

import json
import re
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

import mcp_server
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import registry
from model_hub.models.ai_model import AIModel
from simulate.models import AgentFixRun
from simulate.serializers.evidence_import import EvidenceImportCreateSerializer
from simulate.services.agent_epoch_constraints import set_epoch_constraints
from simulate.tests.test_agent_fix_issue import (  # noqa: F401 - fixture
    issues_entitled as issues_entitled,
)
from simulate.tests.test_agent_fix_outside import (  # noqa: F401 - fixture
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_outside import base_source as base_source
from simulate.tests.test_agent_fix_outside import both_failing as both_failing
from simulate.tests.test_agent_fix_outside import entitled as entitled  # noqa: F401
from simulate.tests.test_agent_fix_outside import environment as environment
from simulate.tests.test_agent_fix_outside import source_run as source_run
from simulate.tests.test_agent_fix_outside import storage as storage
from simulate.tests.test_agent_fix_outside import temporal as temporal
from simulate.tests.test_agent_fix_outside import turned_on as turned_on
from simulate.tests.test_agent_fix_outside import versioning_on as versioning_on
from simulate.tests.test_evidence_datasets import columns as columns  # noqa: F401
from simulate.tests.test_evidence_datasets import dataset as dataset  # noqa: F401
from simulate.tests.test_evidence_datasets import rows as rows  # noqa: F401
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

GUIDE = yaml.safe_load(
    (Path(mcp_server.__file__).parent / "catalog/guide/epoch.yaml").read_text()
)


def _example(tool, param, **ids):
    """The JSON in the text of one input, its <placeholders> filled from ``ids``."""
    text = GUIDE[tool]["params"][param]
    for name, value in ids.items():
        text = text.replace(f"<{name}>", str(value))
    start = re.search(r"[\[{]", text).start()
    found, _ = json.JSONDecoder().raw_decode(text[start:])
    assert "<" not in json.dumps(found), found
    return found


@pytest.fixture
def mcp(user, workspace):
    def call(tool, **arguments):
        return DjangoAPIExecutor().execute_sync(
            registry.get(tool),
            arguments,
            MCPRequestContext(user, user.organization, workspace),
        )

    return call


@pytest.fixture
def project(environment):
    return Project.objects.create(
        name="Support agent",
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def test_pasted_transcripts_with_tags_then_a_draft_of_what_they_show(
    mcp, environment, temporal
):
    env = str(environment.id)
    made = mcp(
        "create_evidence_import",
        id=env,
        source_kind="transcript",
        transcripts=_example("create_evidence_import", "transcripts"),
        tags=_example("create_evidence_import", "tags"),
    )
    [case] = made["cases"]
    assert [one["role"] for one in case["transcript"]["turns"]] == ["user", "agent"]

    drafting = mcp(
        "draft_evidence_import",
        id=env,
        import_id=str(made["id"]),
        all_pending=True,
        shows=_example("draft_evidence_import", "shows", case_id=case["id"]),
    )
    assert drafting["cases"][0]["shows"] == "failure"


@pytest.mark.parametrize("filters", ["every trace", "only failed ones"])
def test_a_selection_of_traces_reads_its_filter(mcp, environment, project, filters):
    """An empty project refuses it for matching nothing, once the filter was run."""
    selection = _example("create_evidence_import", "selection", project_id=project.id)
    if filters == "only failed ones":
        selection["filter"] = _example("create_evidence_import", "selection.filter")

    with pytest.raises(APIExecutionError) as refused:
        mcp(
            "create_evidence_import",
            id=str(environment.id),
            source_kind="trace",
            project_id=str(project.id),
            selection=selection,
        )

    assert refused.value.data["error"] == "evidence_selection_empty", refused.value


def test_dataset_rows_by_the_role_of_each_column(
    mcp, environment, dataset, columns, rows
):
    text, other = columns["chat"].id, columns["expected"].id
    made = mcp(
        "create_evidence_import",
        id=str(environment.id),
        source_kind="dataset",
        dataset_id=str(dataset.id),
        selected_all_rows=True,
        columns=_example(
            "create_evidence_import", "columns", column_id=text, other_column_id=other
        ),
    )
    assert made["case_count"] == len(made["cases"]) > 0


def test_picks_of_an_issue_are_read():
    picks = _example(
        "create_evidence_import", "picks", cluster_id="S-12AB34CD", trace_id=uuid4()
    )
    form = EvidenceImportCreateSerializer(
        data={"source_kind": "error_feed", "project_id": uuid4(), "picks": picks}
    )
    assert form.is_valid(), form.errors


def test_the_states_and_the_issue_ids_as_written(mcp, source_run):
    text = GUIDE["list_epochs"]["params"]["state"]
    states = re.search(r"Example: (\S+)", text)[1]
    assert mcp("list_epochs", state=states)["count"] == 0
    named = set(re.findall(r"[a-z_]+", text.split("Others:")[1])) - {"has", "a", "fix"}
    assert set(states.split(",")) | named == set(AgentFixRun.State.values)

    ids = re.search(r'"(.+)"', GUIDE["list_issue_epochs"]["params"]["cluster_ids"])[1]
    assert mcp("list_issue_epochs", cluster_ids=ids) == {"results": []}


def test_a_fix_sent_as_files(mcp, both_failing):
    sent = mcp(
        "submit_epoch_attempt",
        source_run_id=str(both_failing.test_execution_id),
        summary="Refund first",
        files=_example("submit_epoch_attempt", "files"),
    )
    verdict = mcp("get_epoch_attempt_verdict", id=str(sent["id"]))
    assert [one["path"] for one in verdict["changed_files"]] == ["agent/prompt.md"]


def test_a_launch_needs_every_locked_path_and_1500_is_15_dollars(
    mcp, environment, both_failing
):
    agent = environment.agent_version.agent_definition
    set_epoch_constraints(agent, {"locked_paths": ["src/billing.py"]})
    run = str(both_failing.test_execution_id)
    options = mcp("get_epoch_launch_options", source_run_id=run)
    launch = {
        "source_run_id": run,
        "target_scenario_keys": options["suggested"]["target_scenario_keys"],
        "protected_scenario_keys": options["suggested"]["protected_scenario_keys"],
        "surfaces": options["defaults"]["surfaces"],
        "budget_credits": 1500,
    }

    with pytest.raises(APIExecutionError) as refused:
        mcp("launch_epoch", **launch, locked_paths=[])
    made = mcp(
        "launch_epoch", **launch, locked_paths=options["defaults"]["locked_paths"]
    )

    assert options["defaults"]["locked_paths"] == ["src/billing.py"]
    assert refused.value.data["error"] == "epoch_wider_than_agent"
    assert "src/billing.py" in str(refused.value)
    assert made["request"]["budget_credits"] == 1500
    stored = AgentFixRun.no_workspace_objects.get(id=made["id"])
    assert stored.request["budget_usd"] == 15
