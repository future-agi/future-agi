"""Per-agent Epoch Constraints: safe defaults, partial edit/reset API, must-pass
summary, hard server-side enforcement across every Epoch entry point, and running
Epoch snapshot immutability."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from accounts.models import OrgApiKey
from conftest import WorkspaceAwareAPIClient
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import GeneratedToolRegistry
from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentDefinition,
    AgentFixRun,
    HarnessSuiteMember,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    DEFAULT_AGENT_BUDGET_CREDITS,
    DEFAULT_AGENT_SURFACES,
    FixRequest,
    Surface,
)
from simulate.pydantic_schemas.agent_fix_issue import IssueLaunch
from simulate.selectors.agent_fix import base_commit
from simulate.services.agent_epoch_constraints import (
    read_epoch_constraints,
    set_epoch_constraints,
    stored_epoch_constraints,
)
from simulate.services.agent_fix_issue import advance_issue_job, run_issue_job
from simulate.services.agent_fix_runs import (
    create_fix_run,
    launch_fix_run,
    retry_fix_run,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.run_traces_v3 import CallUsage
from simulate.tests.test_agent_fix_api import _launch_body
from simulate.tests.test_agent_fix_issue import (
    _in_review,
    _issue,
)
from simulate.tests.test_agent_fix_outside import BASE, FIXED, _submit
from simulate.tests.test_agent_fix_outside import base_source as base_source  # noqa: F401
from simulate.tests.test_agent_fix_outside import turned_on as turned_on  # noqa: F401
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _executions,
    _receipts,
    _tree,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - pytest fixtures
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (
    environment as environment,
)
from simulate.tests.test_agent_fix_services import (
    source_run as source_run,
)
from simulate.tests.test_agent_fix_services import (
    temporal as temporal,
)
from simulate.tests.test_agent_fix_services import (
    versioning_on as versioning_on,
)
from simulate.tests.test_evidence_run_epoch import _reviewed
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]

AGENTS = "/simulate/agent-definitions"
EPOCHS = "/simulate/api/agent-fix-runs"
ISSUES = "/simulate/api/agent-fix-issues"
ENVIRONMENTS = "/simulate/api/harness-environments"
TRACED = "simulate.selectors.agent_fix.run_usage"


@pytest.fixture(autouse=True)
def _entitled():
    with (
        patch("simulate.views.agent_fix.check_ee_feature"),
        patch("simulate.views.agent_fix_issue.check_ee_feature"),
        patch("simulate.views.harness_environment.check_ee_feature"),
        patch("mcp_server.usage_helpers.check_ee_feature"),
    ):
        yield


@pytest.fixture
def observe_project(user, workspace):
    return Project.objects.create(
        name="Orders Support Traces",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def issue(observe_project):
    return _issue(observe_project, "C-CONSTRAINTS-1")


def _agent_of(environment: HostedHarnessJob) -> AgentDefinition:
    return environment.agent_version.agent_definition


def _usage_map(source_run: HostedHarnessJob, models: list[str]):
    execution_id = str(_executions(source_run)[0].call_execution_id)
    usage = {execution_id: CallUsage(models=models, llm_spans=2, cost_usd=0.01)}
    return lambda *_args, **_kwargs: usage


class TestAgentConstraintsApi:
    """GET detail, partial PUT edit, reset to safe defaults, and must-pass summary."""

    def test_missing_constraints_return_safe_defaults(self, auth_client, environment):
        agent = _agent_of(environment)
        assert stored_epoch_constraints(agent) is None
        assert "epoch_constraints" not in {
            field.name for field in AgentDefinition._meta.get_fields()
        }

        response = auth_client.get(f"{AGENTS}/{agent.id}/")

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["epoch_constraints"] == {
            "surfaces": [one.value for one in DEFAULT_AGENT_SURFACES],
            "locked_paths": [],
            "model": {"mode": "locked", "approved": []},
            "budget_credits": DEFAULT_AGENT_BUDGET_CREDITS,
            "max_minutes": None,
            "cost_margin_pct": 25,
            "reply_latency_margin_pct": 25,
        }
        assert body["must_pass_summary"]["total"] == 0
        assert len(body["must_pass_summary"]["environments"]) == 1
        assert body["must_pass_summary"]["environments"][0]["id"] == str(environment.id)

    def test_partial_put_updates_and_resets_without_creating_versions(
        self, auth_client, environment
    ):
        agent = _agent_of(environment)
        versions_before = agent.versions.count()

        first = auth_client.put(
            f"{AGENTS}/{agent.id}/edit/",
            {
                "epoch_constraints": {
                    "surfaces": ["prompt", "code"],
                    "locked_paths": ["src/billing.py"],
                    "budget_credits": 25,
                    "max_minutes": 120,
                }
            },
            format="json",
        )
        assert first.status_code == 200, first.content
        saved = first.json()["agent"]["epoch_constraints"]
        assert saved["surfaces"] == ["prompt", "code"]
        assert saved["locked_paths"] == ["src/billing.py"]
        assert saved["budget_credits"] == 25
        assert saved["max_minutes"] == 120
        assert saved["model"] == {"mode": "locked", "approved": []}
        assert agent.versions.count() == versions_before

        # Partial update of model preserves previously saved fields.
        second = auth_client.put(
            f"{AGENTS}/{agent.id}/edit/",
            {
                "epoch_constraints": {
                    "model": {
                        "mode": "approved",
                        "approved": ["gpt-4o", "claude-sonnet-4"],
                    }
                }
            },
            format="json",
        )
        assert second.status_code == 200, second.content
        updated = second.json()["agent"]["epoch_constraints"]
        assert updated["surfaces"] == ["prompt", "code"]
        assert updated["locked_paths"] == ["src/billing.py"]
        assert updated["budget_credits"] == 25
        assert updated["max_minutes"] == 120
        assert updated["model"] == {
            "mode": "approved",
            "approved": ["gpt-4o", "claude-sonnet-4"],
        }
        assert agent.versions.count() == versions_before

        # Reset to safe defaults via null restores safe defaults.
        reset = auth_client.put(
            f"{AGENTS}/{agent.id}/edit/",
            {"epoch_constraints": None},
            format="json",
        )
        assert reset.status_code == 200, reset.content
        assert reset.json()["agent"]["epoch_constraints"] == {
            "surfaces": ["prompt", "tools"],
            "locked_paths": [],
            "model": {"mode": "locked", "approved": []},
            "budget_credits": 15,
            "max_minutes": None,
            "cost_margin_pct": 25,
            "reply_latency_margin_pct": 25,
        }
        agent.refresh_from_db()
        assert stored_epoch_constraints(agent) is None

    def test_invalid_constraints_rejected_with_400(self, auth_client, environment):
        agent = _agent_of(environment)

        unknown = auth_client.put(
            f"{AGENTS}/{agent.id}/edit/",
            {"epoch_constraints": {"unknown_key": True}},
            format="json",
        )
        assert unknown.status_code == 400

        bad_path = auth_client.put(
            f"{AGENTS}/{agent.id}/edit/",
            {"epoch_constraints": {"locked_paths": ["src/\nagent.py"]}},
            format="json",
        )
        assert bad_path.status_code == 400

    def test_a_budget_from_a_page_that_counts_old_credits_is_converted(
        self, auth_client, environment
    ):
        """A caller that omits X-FI-Credit-Unit (even with Origin) counts in $0.01 credits."""
        agent = _agent_of(environment)
        origin_without_unit = {
            "HTTP_ORIGIN": "https://app.example.com",
            "HTTP_X_FI_CREDIT_UNIT": "",
        }

        def save(constraints, **headers):
            return auth_client.put(
                f"{AGENTS}/{agent.id}/edit/",
                {"epoch_constraints": constraints},
                format="json",
                **headers,
            )

        cent_saved = save({"budget_credits": 500}, **origin_without_unit)
        assert cent_saved.status_code == 200, cent_saved.content
        assert cent_saved.json()["agent"]["epoch_constraints"]["budget_credits"] == 500
        agent.refresh_from_db()
        assert stored_epoch_constraints(agent)["budget_credits"] == 5

        # Another setting, a reset, and the current page's budget still save.
        assert save({"surfaces": ["prompt"]}, **origin_without_unit).status_code == 200
        assert save(None, **origin_without_unit).status_code == 200
        saved = save(
            {"budget_credits": 25},
            HTTP_ORIGIN="https://app.example.com",
            HTTP_X_FI_CREDIT_UNIT="usd_1",
        )
        assert saved.status_code == 200, saved.content
        assert saved.json()["agent"]["epoch_constraints"]["budget_credits"] == 25
        agent.refresh_from_db()
        assert stored_epoch_constraints(agent)["budget_credits"] == 25

    def test_must_pass_summary_counts_suite_members(self, auth_client, environment):
        agent = _agent_of(environment)
        member = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).first()
        assert member is not None
        member.content = {**(member.content or {}), "must_pass": True}
        member.save(update_fields=["content"])

        response = auth_client.get(f"{AGENTS}/{agent.id}/")

        assert response.status_code == 200, response.content
        summary = response.json()["must_pass_summary"]
        assert summary["total"] == 1
        assert summary["environments"] == [
            {
                "id": str(environment.id),
                "name": summary["environments"][0]["name"],
                "count": 1,
            }
        ]

    def test_select_related_constraints_avoids_extra_queries(
        self, environment, django_assert_num_queries
    ):
        agent = _agent_of(environment)
        # Missing row case: select_related caches None so reading issues 0 queries.
        fetched_default = AgentDefinition.no_workspace_objects.select_related(
            "epoch_constraints_record"
        ).get(id=agent.id)
        with django_assert_num_queries(0):
            assert [
                s.value for s in read_epoch_constraints(fetched_default).surfaces
            ] == [
                "prompt",
                "tools",
            ]

        # Stored row case: select_related caches the record so reading issues 0 queries.
        set_epoch_constraints(agent, {"surfaces": ["prompt"], "locked_paths": ["a.py"]})
        fetched_saved = AgentDefinition.no_workspace_objects.select_related(
            "epoch_constraints_record"
        ).get(id=agent.id)
        with django_assert_num_queries(0):
            parsed = read_epoch_constraints(fetched_saved)
            assert [s.value for s in parsed.surfaces] == ["prompt"]
            assert parsed.locked_paths == ["a.py"]


class TestHardServerSideEnforcement:
    """Every Epoch entry point enforces agent Constraints with HTTP 400
    epoch_wider_than_agent and never clamps silently."""

    def test_safe_default_allows_prompt_and_tools_and_refuses_code_and_settings(
        self, auth_client, source_run
    ):
        for wider in (["prompt", "code"], ["settings"], ["code"]):
            response = auth_client.post(
                f"{EPOCHS}/",
                _launch_body(source_run, surfaces=wider),
                format="json",
            )
            assert response.status_code == 400, response.content
            assert response.json()["error"] == "epoch_wider_than_agent"
        assert not AgentFixRun.no_workspace_objects.exists()

        ok = auth_client.post(
            f"{EPOCHS}/",
            _launch_body(source_run, surfaces=["prompt", "tools"]),
            format="json",
        )
        assert ok.status_code == 201, ok.content
        assert ok.json()["request"]["surfaces"] == ["prompt", "tools"]

    def test_unlocked_path_refused_and_superset_allowed(
        self, auth_client, environment, source_run
    ):
        agent = _agent_of(environment)
        set_epoch_constraints(agent, {"locked_paths": ["src/billing.py"]})

        # Launch options exposes the agent's locked_paths in defaults.
        opts = auth_client.get(
            f"{EPOCHS}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert opts.status_code == 200, opts.content
        assert opts.json()["defaults"]["locked_paths"] == ["src/billing.py"]

        # Omitting or dropping a protected path is refused with 400, never clamped.
        for bad_locked in ([], ["src/other.py"]):
            refused = auth_client.post(
                f"{EPOCHS}/",
                _launch_body(source_run, locked_paths=bad_locked),
                format="json",
            )
            assert refused.status_code == 400, refused.content
            assert refused.json()["error"] == "epoch_wider_than_agent"
        assert not AgentFixRun.no_workspace_objects.exists()

        # Sending a superset (locking more) succeeds and keeps both paths.
        allowed = auth_client.post(
            f"{EPOCHS}/",
            _launch_body(source_run, locked_paths=["src/billing.py", "src/extra.py"]),
            format="json",
        )
        assert allowed.status_code == 201, allowed.content
        assert allowed.json()["request"]["locked_paths"] == [
            "src/billing.py",
            "src/extra.py",
        ]

    def test_unapproved_model_refused_when_locked_or_off_approved_list(
        self, auth_client, environment, source_run
    ):
        agent = _agent_of(environment)

        with patch(TRACED, _usage_map(source_run, ["gpt-4o"])):
            # Model is locked by default -> switching to claude-sonnet-4 refused.
            refused_locked = auth_client.post(
                f"{EPOCHS}/",
                _launch_body(source_run, allowed_models=["gpt-4o", "claude-sonnet-4"]),
                format="json",
            )
            assert refused_locked.status_code == 400, refused_locked.content
            assert refused_locked.json()["error"] == "epoch_wider_than_agent"

            # Enable approved list with claude-sonnet-4 only -> gemini-2.5-pro still refused.
            set_epoch_constraints(
                agent, {"model": {"mode": "approved", "approved": ["claude-sonnet-4"]}}
            )

            refused_off_list = auth_client.post(
                f"{EPOCHS}/",
                _launch_body(source_run, allowed_models=["gpt-4o", "gemini-2.5-pro"]),
                format="json",
            )
            assert refused_off_list.status_code == 400, refused_off_list.content
            assert refused_off_list.json()["error"] == "epoch_wider_than_agent"

            # Approved model + current model succeeds.
            ok = auth_client.post(
                f"{EPOCHS}/",
                _launch_body(source_run, allowed_models=["gpt-4o", "claude-sonnet-4"]),
                format="json",
            )
            assert ok.status_code == 201, ok.content
            assert ok.json()["request"]["allowed_models"] == [
                "gpt-4o",
                "claude-sonnet-4",
            ]

    def test_budget_and_time_defaults_allow_higher_epoch_override(
        self, auth_client, environment, source_run
    ):
        agent = _agent_of(environment)
        set_epoch_constraints(agent, {"budget_credits": 10, "max_minutes": 60})

        opts = auth_client.get(
            f"{EPOCHS}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()
        assert opts["defaults"]["budget_credits"] == 10
        assert opts["defaults"]["max_minutes"] == 60

        # A single Epoch may ask for more budget and time than the agent's defaults.
        response = auth_client.post(
            f"{EPOCHS}/",
            _launch_body(source_run, budget_credits=50, max_minutes=240),
            format="json",
        )
        assert response.status_code == 201, response.content
        assert response.json()["request"]["budget_credits"] == 50
        assert response.json()["request"]["max_minutes"] == 240

    def test_issue_job_and_evidence_import_enforce_constraints_synchronously(
        self, auth_client, environment, issue, observe_project, user
    ):
        agent = _agent_of(environment)
        set_epoch_constraints(
            agent,
            {
                "surfaces": ["prompt"],
                "locked_paths": ["src/billing.py"],
                "model": {"mode": "locked", "approved": []},
            },
        )
        job, case = _in_review(environment, issue, user)

        # Detail defaults mirror agent Constraints.
        detail = auth_client.get(f"{ISSUES}/{job.id}/").json()
        assert detail["defaults"]["locked_paths"] == ["src/billing.py"]
        assert [(s["id"], s["allowed"]) for s in detail["defaults"]["surfaces"]] == [
            ("prompt", True),
            ("tools", False),
            ("settings", False),
            ("code", False),
        ]

        # Wider surface on issue run -> 400 epoch_wider_than_agent before baseline starts.
        wider_surface = auth_client.post(
            f"{ISSUES}/{job.id}/run/",
            {
                "case_ids": [str(case.id)],
                "surfaces": ["prompt", "tools"],
                "locked_paths": ["src/billing.py"],
                "budget_credits": 500,
            },
            format="json",
        )
        assert wider_surface.status_code == 400, wider_surface.content
        assert wider_surface.json()["error"] == "epoch_wider_than_agent"

        # Unlocked path on issue run -> 400 epoch_wider_than_agent.
        unlocked = auth_client.post(
            f"{ISSUES}/{job.id}/run/",
            {
                "case_ids": [str(case.id)],
                "surfaces": ["prompt"],
                "locked_paths": [],
                "budget_credits": 500,
            },
            format="json",
        )
        assert unlocked.status_code == 400, unlocked.content
        assert unlocked.json()["error"] == "epoch_wider_than_agent"

        # Unapproved model on issue run -> 400 epoch_wider_than_agent.
        unapproved = auth_client.post(
            f"{ISSUES}/{job.id}/run/",
            {
                "case_ids": [str(case.id)],
                "surfaces": ["prompt"],
                "locked_paths": ["src/billing.py"],
                "allowed_models": ["claude-sonnet-4"],
                "budget_credits": 500,
            },
            format="json",
        )
        assert unapproved.status_code == 400, unapproved.content
        assert unapproved.json()["error"] == "epoch_wider_than_agent"

        # Evidence import run-epoch endpoint also enforces synchronously.
        standalone_import, standalone_case = _reviewed(environment, observe_project)
        evidence_refused = auth_client.post(
            f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{standalone_import.id}/run-epoch/",
            {
                "case_ids": [str(standalone_case.id)],
                "surfaces": ["prompt", "code"],
                "locked_paths": ["src/billing.py"],
                "budget_credits": 500,
            },
            format="json",
        )
        assert evidence_refused.status_code == 400, evidence_refused.content
        assert evidence_refused.json()["error"] == "epoch_wider_than_agent"

    def test_issue_job_tightened_during_baseline_refused_at_advance(
        self, environment, issue, user, source_run
    ):
        agent = _agent_of(environment)
        set_epoch_constraints(
            agent, {"surfaces": ["prompt", "tools"], "locked_paths": []}
        )
        job, case = _in_review(environment, issue, user)

        with (
            patch("simulate.services.agent_fix_issue.add_to_suite"),
            patch("simulate.services.agent_fix_issue.discard_open_cases"),
            patch(
                "simulate.services.agent_fix_issue.create_selected_harness_run",
                return_value=(source_run, True),
            ),
            patch("simulate.services.agent_fix_issue.dispatch_run"),
            patch("simulate.services.agent_fix_issue._start_workflow"),
        ):
            run_issue_job(
                job,
                case_ids=[str(case.id)],
                launch=IssueLaunch(
                    surfaces=[Surface.PROMPT, Surface.TOOLS], budget_credits=500
                ),
                user=user,
            )

        # Tighten agent Constraints while the baseline runs.
        set_epoch_constraints(agent, {"surfaces": ["prompt"], "locked_paths": []})

        assert advance_issue_job(str(job.id)) is True
        job.refresh_from_db()
        assert job.fix_run_id is None
        assert job.ending is not None
        assert job.ending["code"] == "epoch_wider_than_agent"

    def test_cli_api_key_and_mcp_enforced(
        self, user, workspace, environment, source_run
    ):
        agent = _agent_of(environment)
        set_epoch_constraints(
            agent, {"surfaces": ["prompt"], "locked_paths": ["src/billing.py"]}
        )

        # CLI / API-key caller
        key = OrgApiKey.no_workspace_objects.create(
            name="cli-constraints-test",
            organization=user.organization,
            workspace=workspace,
            type="user",
            user=user,
        )
        key_client = WorkspaceAwareAPIClient()
        key_client.set_workspace(workspace)
        key_client.defaults["HTTP_X_API_KEY"] = key.api_key
        key_client.defaults["HTTP_X_SECRET_KEY"] = key.secret_key
        try:
            cli_wider = key_client.post(
                f"{EPOCHS}/",
                _launch_body(
                    source_run,
                    surfaces=["prompt", "tools"],
                    locked_paths=["src/billing.py"],
                ),
                format="json",
            )
            assert cli_wider.status_code == 400, cli_wider.content
            assert cli_wider.json()["error"] == "epoch_wider_than_agent"

            cli_unlocked = key_client.post(
                f"{EPOCHS}/",
                _launch_body(source_run, surfaces=["prompt"], locked_paths=[]),
                format="json",
            )
            assert cli_unlocked.status_code == 400, cli_unlocked.content
            assert cli_unlocked.json()["error"] == "epoch_wider_than_agent"
        finally:
            key_client.stop_workspace_injection()

        # MCP executor calling launch_epoch
        tool = GeneratedToolRegistry.from_manifest().get("launch_epoch")
        assert tool is not None
        executor = DjangoAPIExecutor()
        ctx = MCPRequestContext(
            user=user,
            organization=user.organization,
            workspace=workspace,
            api_key=key,
        )
        with pytest.raises(APIExecutionError) as exc:
            executor.execute_sync(
                tool,
                {
                    "source_run_id": str(source_run.test_execution_id),
                    "target_scenario_keys": [KEYS[0]],
                    "surfaces": ["prompt", "code"],
                    "locked_paths": ["src/billing.py"],
                    "budget_credits": 500,
                },
                ctx,
            )
        assert exc.value.status_code == 400
        assert "epoch_wider_than_agent" in str(exc.value) or (
            isinstance(exc.value.data, dict)
            and exc.value.data.get("error") == "epoch_wider_than_agent"
        )

    def test_outside_verify_inherits_locks_and_enforces_constraints(
        self, auth_client, environment, source_run
    ):
        agent = _agent_of(environment)
        set_epoch_constraints(
            agent, {"surfaces": ["prompt"], "locked_paths": ["agent.py"]}
        )
        _receipts(
            source_run, {KEYS[0]: {"refunded": False}, KEYS[1]: {"greeted": True}}
        )

        # Coding agent brief includes the agent's protected path.
        brief = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert brief.status_code == 200, brief.content
        assert "agent.py" in brief.json()["locked_paths"]

        # Submitting a tree that edits agent.py (locked on agent) is refused.
        refused_locked = _submit(auth_client, source_run, files=FIXED)
        assert refused_locked.status_code == 422, refused_locked.content
        assert refused_locked.json()["error"] == "fix_locked_path_changed"

        # Editing an unlocked file succeeds and snapshots agent's locked_paths + surfaces.
        unlocked_edit = {**BASE, "prompts/system.md": b"be very kind\n"}
        ok = _submit(auth_client, source_run, files=unlocked_edit)
        assert ok.status_code == 201, ok.content
        req = ok.json()["request"]
        assert req["surfaces"] == ["prompt"]
        assert req["locked_paths"] == ["agent.py"]

        # If agent allows no surfaces at all, outside verify is refused with 400.
        AgentFixRun.no_workspace_objects.all().delete()
        set_epoch_constraints(agent, {"surfaces": [], "locked_paths": []})
        no_surface = auth_client.post(
            f"{EPOCHS}/coding-agent-attempts/",
            {
                "source_run_id": str(source_run.test_execution_id),
                "summary": "try anyway",
                "base_commit": base_commit(source_run),
                "tree": SimpleUploadedFile("tree.tar.gz", _tree(unlocked_edit)),
            },
            format="multipart",
        )
        assert no_surface.status_code == 400, no_surface.content
        assert no_surface.json()["error"] == "epoch_wider_than_agent"

    def test_running_epoch_snapshot_unchanged_after_rule_edit_and_retry_enforces(
        self, auth_client, environment, source_run, user
    ):
        agent = _agent_of(environment)
        set_epoch_constraints(
            agent, {"surfaces": ["prompt"], "locked_paths": ["src/billing.py"]}
        )

        started = launch_fix_run(
            source_run,
            target_scenario_keys=[KEYS[0]],
            surfaces=[Surface.PROMPT],
            locked_paths=["src/billing.py"],
            budget_usd=5.0,
            max_minutes=30,
            user=user,
        )

        # Widen rules while the Epoch is running — running Epoch snapshot must stay identical.
        edit = auth_client.put(
            f"{AGENTS}/{agent.id}/edit/",
            {
                "epoch_constraints": {
                    "surfaces": ["prompt", "tools", "code"],
                    "locked_paths": [],
                    "model": {"mode": "approved", "approved": ["gpt-4o"]},
                }
            },
            format="json",
        )
        assert edit.status_code == 200, edit.content

        started.refresh_from_db()
        snap = FixRequest.model_validate(started.request)
        assert snap.surfaces == [Surface.PROMPT]
        assert snap.locked_paths == ["src/billing.py"]

        # Now tighten rules and mark Epoch failed -> Retry is refused with 400 epoch_wider_than_agent.
        AgentFixRun.no_workspace_objects.filter(id=started.id).update(
            state=AgentFixRun.State.FAILED
        )
        started.refresh_from_db()
        set_epoch_constraints(
            agent,
            {
                "surfaces": ["tools"],
                "locked_paths": ["src/billing.py", "src/payments.py"],
            },
        )

        with pytest.raises(HostedHarnessError) as exc:
            retry_fix_run(started, user=user)
        assert (exc.value.code, exc.value.status_code) == (
            "epoch_wider_than_agent",
            400,
        )

    def test_direct_create_fix_run_enforces_hard_invariant(
        self, environment, source_run, user
    ):
        agent = _agent_of(environment)
        set_epoch_constraints(
            agent, {"surfaces": ["prompt"], "locked_paths": ["src/billing.py"]}
        )

        wider_request = FixRequest(
            target_scenario_keys=[KEYS[0]],
            failing_sub_goals=["refunded"],
            surfaces=[Surface.PROMPT, Surface.CODE],
            locked_paths=["src/billing.py"],
            budget_usd=5.0,
            max_minutes=30,
        ).model_dump(mode="json")

        with pytest.raises(HostedHarnessError) as exc:
            create_fix_run(
                source_run,
                base_version_id=source_run.agent_version_id,
                request=wider_request,
                user=user,
            )
        assert (exc.value.code, exc.value.status_code) == (
            "epoch_wider_than_agent",
            400,
        )
        assert not AgentFixRun.no_workspace_objects.exists()
