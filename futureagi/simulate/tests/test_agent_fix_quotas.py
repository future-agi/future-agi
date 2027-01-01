"""Tests for per-org Epoch quotas, monthly spend cap, and hourly start rate limits."""

import ast
import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from accounts.models import Organization
from model_hub.models import AIModel
from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    FixRequest,
    RecheckSpec,
    Surface,
    VerifyChangeSpec,
)
from simulate.pydantic_schemas.agent_fix_issue import IssueLaunch
from simulate.selectors.agent_fix import (
    ENGINE_SLOT_Q,
    PLATFORM_FAILURE_CODES,
    org_epoch_quota_usage,
)
from simulate.services import harness_usage
from simulate.services.agent_fix_issue import advance_issue_job, run_issue_job
from simulate.services.agent_fix_runs import (
    close_fix_run,
    continue_fix_run,
    retry_fix_run,
)
from simulate.services.agent_fix_sandbox import promote_queued_fix_runs
from simulate.services.agent_fix_verify import (
    start_recheck_fix_run,
    start_verify_change,
)
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.tests.test_agent_fix_api import (
    BASE,
    _launch_body,
)
from simulate.tests.test_agent_fix_api import (  # noqa: F401 - fixtures
    entitled as entitled,
)
from simulate.tests.test_agent_fix_issue import _in_review, _issue
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _fix_run,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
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
from simulate.tests.test_agent_fix_verify import _add_candidate_version
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixtures
    _agent_version,
    _definition,
)
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,
)
from simulate.tests.test_hosted_harness_gateway import _payload
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]


def _req(budget_usd: float = 5.0, **extra) -> dict:
    return FixRequest(
        target_scenario_keys=[KEYS[0]],
        failing_sub_goals=["refund_issued"],
        surfaces=[Surface.PROMPT],
        budget_usd=budget_usd,
        max_minutes=30,
        **extra,
    ).model_dump(mode="json")


def _new_org_env(user, workspace, *, org=None):
    target_org = org or user.organization
    env, _ = create_hosted_job(
        target_org,
        _payload(),
        idempotency_key=str(uuid.uuid4()),
        workspace=workspace if target_org == user.organization else None,
    )
    return env


def test_simulate_quota_modules_have_no_direct_ee_imports():
    simulate_root = Path(__file__).resolve().parents[1]
    guarded = [
        simulate_root / "selectors/agent_fix.py",
        simulate_root / "services/agent_fix_runs.py",
        simulate_root / "services/agent_fix_sandbox.py",
        simulate_root / "services/agent_fix_issue.py",
        simulate_root / "services/agent_fix_verify.py",
        simulate_root / "views/agent_fix.py",
    ]
    for path in guarded:
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not any(
                    alias.name == "ee" or alias.name.startswith("ee.")
                    for alias in node.names
                ), f"Direct ee import in {path}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not (mod == "ee" or mod.startswith("ee.")), (
                    f"Direct ee import from {mod} in {path}"
                )


def test_epoch_org_limits_respects_oss_self_hosted_and_cloud_fallback(
    monkeypatch, settings
):
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 4
    settings.AGENT_FIX_MAX_QUEUED_PER_ORG = 12
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 9
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 4200
    settings.AGENT_FIX_START_RATE_PER_HOUR = 17
    settings.AGENT_FIX_MAX_RUNNING = 10

    # OSS falls back to settings and never touches EE entitlements.
    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)
    with patch(
        "ee.usage.services.entitlements.Entitlements.get_entitlement"
    ) as get_ent:
        oss_limits = harness_usage.epoch_org_limits("org-oss")
    get_ent.assert_not_called()
    assert oss_limits == harness_usage.EpochOrgLimits(
        max_running=4,
        max_queued=12,
        monthly_runs=9,
        monthly_spend_credits=4200,
        start_rate_per_hour=17,
    )

    # Self-hosted EE (is_oss=False, DeploymentMode.is_cloud=False) also uses settings.
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
        patch("ee.usage.services.entitlements.Entitlements.get_entitlement") as get_ent,
    ):
        ee_limits = harness_usage.epoch_org_limits("org-ee")
    get_ent.assert_not_called()
    assert ee_limits == oss_limits

    # Cloud uses get_entitlement(), falls back cleanly on None, preserves 0, clamps -1.
    values = {
        "epoch_max_running": -1,
        "epoch_max_queued": 0,
        "epoch_monthly_runs": None,
        "epoch_monthly_spend_usd": None,
        "epoch_monthly_spend_credits": 1500,
        "epoch_start_rate_per_hour": True,  # bool must not pass as int
    }
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch(
            "ee.usage.services.entitlements.Entitlements.get_entitlement",
            side_effect=lambda _org, feat: values[feat],
        ),
    ):
        cloud_limits = harness_usage.epoch_org_limits("org-cloud")
        assert harness_usage.effective_org_max_running("org-cloud") == 10
    assert cloud_limits == harness_usage.EpochOrgLimits(
        max_running=-1,
        max_queued=0,
        monthly_runs=9,
        monthly_spend_credits=1500,
        start_rate_per_hour=17,
    )


def test_check_epoch_start_rate_oss_and_fail_open(monkeypatch, settings):
    org_id = str(uuid.uuid4())
    settings.AGENT_FIX_START_RATE_PER_HOUR = 2
    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)

    assert harness_usage.check_epoch_start_rate(org_id, consume=False).allowed is True
    assert harness_usage.check_epoch_start_rate(org_id, consume=True).allowed is True
    assert harness_usage.check_epoch_start_rate(org_id, consume=True).allowed is True
    peek_full = harness_usage.check_epoch_start_rate(org_id, consume=False)
    assert peek_full.allowed is False
    assert peek_full.current == 2
    denied = harness_usage.check_epoch_start_rate(org_id, consume=True)
    assert denied.allowed is False
    assert denied.current == 3
    assert 1 <= denied.retry_after <= 3600

    # Redis outage fails open.
    with patch.object(
        harness_usage, "_epoch_rate_redis", side_effect=ConnectionError("redis down")
    ):
        assert (
            harness_usage.check_epoch_start_rate(org_id, consume=True).allowed is True
        )


def test_org_epoch_quota_usage_excludes_verify_recheck_platform_faults_and_prior_months(
    user, workspace
):
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    prev_month = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    base_version = _agent_version(_definition(user, workspace))

    def make_run(*, state, created_at=now, request=None, **kwargs):
        env_i = _new_org_env(user, workspace)
        run = AgentFixRun.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            environment=env_i,
            base_agent_version=base_version,
            state=state,
            request=request or _req(budget_usd=5.0),
            **kwargs,
        )
        AgentFixRun.no_workspace_objects.filter(id=run.id).update(created_at=created_at)
        return run

    # 1. Active running engine run ($12 budget, $2 spent) + active queued engine run ($8 budget)
    make_run(
        state=AgentFixRun.State.RUNNING,
        request=_req(budget_usd=12.0),
        spent_usd=Decimal("2.0000"),
    )
    make_run(state=AgentFixRun.State.QUEUED, request=_req(budget_usd=8.0))

    # 2. Active verify_change & recheck must NOT consume engine running/queued/monthly_runs,
    #    but DO reserve spend while active.
    make_run(
        state=AgentFixRun.State.RUNNING,
        request=_req(
            budget_usd=1.0,
            verify_change=VerifyChangeSpec(
                candidate_agent_version_id=base_version.id,
                candidate_version_number=1,
                number=1,
            ),
        ),
    )
    recheck_source = make_run(
        state=AgentFixRun.State.READY,
        created_at=prev_month,
        spent_usd=Decimal("50.0000"),
    )
    make_run(
        state=AgentFixRun.State.RUNNING,
        request=_req(
            budget_usd=1.5,
            recheck=RecheckSpec(
                source_fix_run_id=recheck_source.id,
                source_candidate_id=uuid.uuid4(),
                target_agent_version_id=base_version.id,
                target_version_number=1,
            ),
        ),
    )

    # 3. Active run started last month still reserves its budget.
    make_run(
        state=AgentFixRun.State.STOPPING,
        created_at=prev_month,
        request=_req(budget_usd=4.0),
    )

    # 4. Closed this month: one with failure=None, one with failure={}, one agent failure,
    #    one platform fault (excluded from monthly_runs_used, still counts spend), one retry.
    ready = make_run(
        state=AgentFixRun.State.READY,
        spent_usd=Decimal("3.2500"),
        failure=None,
    )
    # Attach a check run to verify check-run + eval spend is summed.
    check_env = _new_org_env(user, workspace)
    check, _ = create_hosted_job(
        user.organization,
        _payload(),
        idempotency_key=str(uuid.uuid4()),
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=check.id).update(
        environment=check_env,
        fix_run=ready,
        agent_version=base_version,
        fix_cost_usd=Decimal("0.7500"),
        fix_eval_cost_usd=Decimal("0.2500"),
    )
    # Another organization's active/closed runs must never bleed into this org's usage.
    other_org = Organization.objects.create(name="Isolated other org")
    other_env = _new_org_env(user, workspace, org=other_org)
    AgentFixRun.no_workspace_objects.create(
        organization=other_org,
        environment=other_env,
        base_agent_version=base_version,
        state=AgentFixRun.State.RUNNING,
        request=_req(budget_usd=99.0),
    )
    make_run(
        state=AgentFixRun.State.NO_IMPROVEMENT,
        spent_usd=Decimal("1.0000"),
        failure={},
    )
    failed_non_platform = make_run(
        state=AgentFixRun.State.FAILED,
        spent_usd=Decimal("0.5000"),
        failure={"code": "fix_no_changes", "message": "x"},
    )
    make_run(
        state=AgentFixRun.State.FAILED,
        spent_usd=Decimal("0.2000"),
        failure={"code": "fix_engine_died", "message": "died"},
    )
    make_run(
        state=AgentFixRun.State.READY,
        retried_from=failed_non_platform,
        spent_usd=Decimal("0.8000"),
    )

    # 5. Continuation after OUT_OF_BUDGET: parent closed ($4), child active ($6 delta -> total $10).
    oob = make_run(
        state=AgentFixRun.State.OUT_OF_BUDGET,
        spent_usd=Decimal("4.0000"),
    )
    make_run(
        state=AgentFixRun.State.RUNNING,
        retried_from=oob,
        request=_req(
            budget_usd=6.0,
            continued_from_budget_usd=4.0,
            lineage_budget_usd=10.0,
        ),
    )

    usage = org_epoch_quota_usage(user.organization_id, now=now)
    # Running engine slots: (1) RUNNING + (3) STOPPING + (5) continuation RUNNING = 3
    assert usage.running_count == 3
    # Queued engine slots: (1) QUEUED = 1
    assert usage.queued_count == 1
    # Monthly runs: ready, no_improvement, failed_non_platform, oob, plus 2 active (RUNNING, QUEUED)
    # + 1 STOPPING? Wait: STOPPING was prev_month! verify/recheck excluded, platform fault excluded,
    # retry and continuation excluded (retried_from is not null). Total = 6.
    assert usage.monthly_runs_used == 6
    # Spend: active (12 + 8 + 1 + 1.5 + 4 + 6 = 32.50) + closed this month (3.25+0.75+0.25 + 1.0 + 0.5 + 0.2 + 0.8 + 4.0 = 10.75)
    assert usage.monthly_spend_usd == Decimal("43.2500")
    assert (
        AgentFixRun.no_workspace_objects.filter(
            ENGINE_SLOT_Q, organization=user.organization
        ).count()
        == 11
    )


def test_org_epoch_quota_usage_excludes_sandbox_and_operator_failure_codes(
    user, workspace
):
    from simulate.selectors.agent_fix_outside import _org_epoch_quota_usage_fast

    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    prev_month = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    base_version = _agent_version(_definition(user, workspace))

    def make_failed(code: str, message: str, *, request=None):
        env_i = _new_org_env(user, workspace)
        run = AgentFixRun.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            environment=env_i,
            base_agent_version=base_version,
            state=AgentFixRun.State.FAILED,
            request=request or _req(budget_usd=5.0),
            failure={"code": code, "message": message},
        )
        AgentFixRun.no_workspace_objects.filter(id=run.id).update(created_at=now)
        return run

    # Control: a realistic user-owned engine failure still counts against the monthly quota.
    make_failed("fix_agent_crashed", "the agent exited on start")

    # Sandbox launch and operator config failures on plain Epoch runs are excluded.
    make_failed("fix_sandbox_failed", "AGENT_FIX_E2B_TEMPLATE_REFERENCE is not set")
    make_failed(
        "fix_sandbox_unavailable", "AGENT_FIX_E2B_TEMPLATE_REFERENCE is not set"
    )
    make_failed("public_base_url_missing", "HARNESS_PUBLIC_BASE_URL is required")

    # Verify-change and recheck workflow outages on their real run shapes are excluded.
    make_failed(
        "fix_verify_unavailable",
        "Verification could not be advanced after repeated errors.",
        request=_req(
            budget_usd=1.0,
            verify_change=VerifyChangeSpec(
                candidate_agent_version_id=base_version.id,
                candidate_version_number=1,
                number=1,
            ),
        ),
    )
    recheck_source = AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=_new_org_env(user, workspace),
        base_agent_version=base_version,
        state=AgentFixRun.State.READY,
        request=_req(budget_usd=5.0),
    )
    AgentFixRun.no_workspace_objects.filter(id=recheck_source.id).update(
        created_at=prev_month
    )
    make_failed(
        "fix_recheck_prepare_failed",
        "Could not prepare the saved change on the current agent version.",
        request=_req(
            budget_usd=1.5,
            recheck=RecheckSpec(
                source_fix_run_id=recheck_source.id,
                source_candidate_id=uuid.uuid4(),
                target_agent_version_id=base_version.id,
                target_version_number=1,
            ),
        ),
    )

    usage = org_epoch_quota_usage(user.organization_id, now=now)
    fast_usage = _org_epoch_quota_usage_fast(user.organization_id, now=now)
    assert usage.monthly_runs_used == 1
    assert fast_usage.monthly_runs_used == 1


def test_platform_failure_codes_matches_frontend_our_failures():
    """Guard against drift between backend PLATFORM_FAILURE_CODES and frontend OUR_FAILURES."""
    fix_runs_js = (
        Path(__file__).resolve().parents[3]
        / "frontend/src/api/simulate-environments/fixRuns.js"
    )
    text = fix_runs_js.read_text(encoding="utf-8")
    match = re.search(
        r"export\s+const\s+OUR_FAILURES\s*=\s*new\s+Set\(\[(.*?)\]\)",
        text,
        re.DOTALL,
    )
    assert match is not None, "OUR_FAILURES set not found in fixRuns.js"
    our_failures = frozenset(re.findall(r'"([^"]+)"', match.group(1)))
    assert our_failures, "OUR_FAILURES set parsed empty"

    # Frontend special-cases fix_queue_timeout with its own queue-full wording;
    # null/empty failure codes are handled separately by each side's existing contract.
    backend_only = frozenset({"fix_queue_timeout"})
    assert backend_only <= PLATFORM_FAILURE_CODES
    assert not (backend_only & our_failures)
    assert PLATFORM_FAILURE_CODES - backend_only == our_failures


def test_launch_options_returns_quotas_and_peek_blocks_without_consuming_rate(
    auth_client, source_run, settings
):
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 2
    settings.AGENT_FIX_MAX_QUEUED_PER_ORG = 5
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 3
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 1500
    settings.AGENT_FIX_START_RATE_PER_HOUR = 1

    _fix_run(
        source_run,
        state=AgentFixRun.State.READY,
        spent_usd=Decimal("2.5000"),
    )

    # Consume the 1 start token for this hour.
    assert (
        harness_usage.check_epoch_start_rate(
            source_run.organization_id, consume=True
        ).allowed
        is True
    )

    # Repeated GET /launch-options/ sees blocked=fix_start_rate_limited without consuming tokens.
    for _ in range(3):
        resp = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert resp.status_code == 200, resp.content
        payload = resp.json()
        assert payload["blocked"]["code"] == "fix_start_rate_limited"
        assert payload["quotas"] == {
            "running": 0,
            "max_running": 2,
            "queued": 0,
            "max_queued": 5,
            "monthly_runs_used": 1,
            "monthly_runs_limit": 3,
            "monthly_spend_credits": 2.5,
            "monthly_spend_limit_credits": 1500,
            "remaining_spend_credits": 1497.5,
        }


def test_api_launch_enforces_monthly_quota_spend_cap_queue_limit_and_rate_limit(
    auth_client, user, workspace, source_run, temporal, settings
):
    # 1. Monthly quota 402
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 1
    _fix_run(source_run, state=AgentFixRun.State.READY)
    r_quota = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")
    assert r_quota.status_code == 402
    assert r_quota.json()["error"] == "fix_org_monthly_quota_exceeded"
    assert r_quota.json()["upgrade_required"] is True
    assert r_quota.json()["used"] == 1
    assert r_quota.json()["limit"] == 1
    assert (
        harness_usage.check_epoch_start_rate(
            source_run.organization_id, consume=False
        ).current
        == 0
    )

    # 2. Spend cap 402
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = -1
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 400
    r_spend = auth_client.post(
        f"{BASE}/", _launch_body(source_run, budget_credits=500), format="json"
    )
    assert r_spend.status_code == 402
    assert r_spend.json()["error"] == "fix_org_spend_cap_exceeded"
    assert r_spend.json()["requested_credits"] == 500
    assert r_spend.json()["limit_credits"] == 400
    assert (
        harness_usage.check_epoch_start_rate(
            source_run.organization_id, consume=False
        ).current
        == 0
    )

    # 3. Queue limit 429
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = -1
    settings.AGENT_FIX_MAX_QUEUED_PER_ORG = 1
    other_env = _new_org_env(user, workspace)
    AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=other_env,
        base_agent_version=source_run.agent_version,
        state=AgentFixRun.State.QUEUED,
        request=_req(),
    )
    r_queue = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")
    assert r_queue.status_code == 429
    assert r_queue.json()["error"] == "fix_org_queue_limit_exceeded"
    assert r_queue.json()["queued"] == 1
    assert r_queue.json()["limit"] == 1
    assert (
        harness_usage.check_epoch_start_rate(
            source_run.organization_id, consume=False
        ).current
        == 0
    )

    # 4. Rate limit 429 with Retry-After header; 409 active fix does not burn rate token.
    settings.AGENT_FIX_MAX_QUEUED_PER_ORG = 10
    settings.AGENT_FIX_START_RATE_PER_HOUR = 1
    r_ok = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")
    assert r_ok.status_code == 201, r_ok.content

    # Same environment active -> 409 fix_run_active (does not consume second rate token)
    r_active = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")
    assert r_active.status_code == 409
    assert r_active.json()["error"] == "fix_run_active"

    # Close active fix, next launch hits 429 fix_start_rate_limited with Retry-After header
    close_fix_run(r_ok.json()["id"], AgentFixRun.State.STOPPED)
    r_rate = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")
    assert r_rate.status_code == 429
    assert r_rate.json()["error"] == "fix_start_rate_limited"
    assert int(r_rate.headers["Retry-After"]) >= 1
    assert r_rate.json()["retry_after_seconds"] == int(r_rate.headers["Retry-After"])


def test_retry_and_continue_quotas_and_spend_rules(
    user, source_run, temporal, settings
):
    # Exhaust monthly runs & hourly start rate; retry must still work when spend fits.
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 1
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 10
    settings.AGENT_FIX_START_RATE_PER_HOUR = 1
    assert (
        harness_usage.check_epoch_start_rate(
            source_run.organization_id, consume=True
        ).allowed
        is True
    )

    failed = _fix_run(
        source_run,
        state=AgentFixRun.State.FAILED,
        failure={"code": "fix_engine_died", "message": "died"},
        budget_usd=6.0,
        spent_usd=Decimal("2.0000"),
    )
    # Retries project full budget_usd ($6 = 6 cr), NOT budget - prior_spend ($4):
    # $2 spent (2 cr) + $6 projected (6 cr) = 8 cr > 7 cr cap -> 402!
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 7
    with pytest.raises(HostedHarnessError) as exc:
        retry_fix_run(failed, user=user)
    assert exc.value.code == "fix_org_spend_cap_exceeded"
    assert exc.value.status_code == 402

    # Raise cap to 10 cr ($10) -> 2 + 6 = 8 <= 10 -> retry succeeds even with monthly runs & rate exhausted.
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 10
    retried = retry_fix_run(failed, user=user)
    assert retried.retried_from_id == failed.id
    close_fix_run(retried.id, AgentFixRun.State.STOPPED)

    # Continuation skips monthly_runs, enforces spend cap on delta & enforces start rate.
    oob = _fix_run(
        source_run,
        state=AgentFixRun.State.OUT_OF_BUDGET,
        budget_usd=4.0,
        spent_usd=Decimal("4.0000"),
    )
    # Total closed spend now: $2 + $4 = $6 (600 cr). Remaining = 400 cr ($4).
    # Continue to 1100 credits total -> delta 700 cr -> 600 + 700 = 1300 > 1000 -> 402!
    with pytest.raises(HostedHarnessError) as exc:
        continue_fix_run(oob, budget_credits=11, user=user)
    assert exc.value.code == "fix_org_spend_cap_exceeded"
    assert exc.value.status_code == 402

    # Continue to 700 credits total -> delta 300 cr -> fits 1000 cap, but start rate exhausted -> 429!
    with pytest.raises(HostedHarnessError) as exc:
        continue_fix_run(oob, budget_credits=7, user=user)
    assert exc.value.code == "fix_start_rate_limited"
    assert exc.value.status_code == 429

    # Raise start rate -> in-place continuation succeeds on the same row.
    settings.AGENT_FIX_START_RATE_PER_HOUR = 5
    cont = continue_fix_run(oob, budget_credits=7, user=user)
    assert cont.id == oob.id
    assert cont.state == AgentFixRun.State.QUEUED


def test_verify_change_and_recheck_enforce_spend_and_rate_and_do_not_consume_engine_slots(
    auth_client, user, workspace, source_run, storage, settings
):
    candidate = _add_candidate_version(source_run.environment)
    settings.AGENT_FIX_MAX_RUNNING = 1
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 1
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = (
        0  # verify_change is exempt from monthly_runs
    )
    settings.AGENT_FIX_MAX_QUEUED_PER_ORG = 0  # verify_change does not queue
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 1500
    settings.AGENT_FIX_START_RATE_PER_HOUR = 1

    with (
        patch("simulate.services.agent_fix_verify.start_agent_fix_verify_workflow"),
        patch("simulate.services.agent_fix_verify.require_harness_call_usage"),
    ):
        resp = auth_client.post(
            f"{BASE}/verify-change/",
            {
                "source_run_id": str(source_run.test_execution_id),
                "agent_version_id": str(candidate.id),
                "summary": "Check v2",
            },
            format="json",
        )
        assert resp.status_code == 201, resp.content
        verify_id = resp.json()["id"]

        # Verify-change is RUNNING, yet ENGINE_SLOT_Q excludes it from promote_queued_fix_runs().
        queued_engine_run = AgentFixRun.no_workspace_objects.create(
            organization=user.organization,
            workspace=workspace,
            environment=_new_org_env(user, workspace),
            base_agent_version=source_run.agent_version,
            state=AgentFixRun.State.QUEUED,
            request=_req(),
        )
        with patch("simulate.services.agent_fix_sandbox._send_admit_signals"):
            assert promote_queued_fix_runs() == [queued_engine_run.id]

        close_fix_run(verify_id, AgentFixRun.State.STOPPED)
        candidate2 = _add_candidate_version(source_run.environment)
        # Hourly start rate exhausted -> 429 with Retry-After header.
        r_rate = auth_client.post(
            f"{BASE}/verify-change/",
            {
                "source_run_id": str(source_run.test_execution_id),
                "agent_version_id": str(candidate2.id),
                "summary": "Check v3",
            },
            format="json",
        )
        assert r_rate.status_code == 429
        assert r_rate.json()["error"] == "fix_start_rate_limited"
        assert int(r_rate.headers["Retry-After"]) >= 1

        # Also check spend cap refusal on start_verify_change and start_recheck_fix_run.
        settings.AGENT_FIX_START_RATE_PER_HOUR = 10
        settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 1
        with pytest.raises(HostedHarnessError) as exc:
            start_verify_change(
                source_run, agent_version_id=candidate2.id, summary="x", user=user
            )
        assert exc.value.code == "fix_org_spend_cap_exceeded"

        # Prepare a stale READY epoch to test start_recheck_fix_run.
        winner_v = _add_candidate_version(source_run.environment)
        newer_v = _add_candidate_version(source_run.environment)
        ready_fix = _fix_run(source_run, state=AgentFixRun.State.READY)
        HostedHarnessJob.no_workspace_objects.filter(
            id=source_run.environment_id
        ).update(agent_version=newer_v)
        ready_fix.environment.refresh_from_db()
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=ready_fix,
            attempt=1,
            agent_version=winner_v,
            patch_object_key="k",
            outcome=AgentFixCandidate.Outcome.WINNER,
        )
        with pytest.raises(HostedHarnessError) as recheck_exc:
            start_recheck_fix_run(ready_fix, user=user)
        assert recheck_exc.value.code == "fix_org_spend_cap_exceeded"


def test_sandbox_promote_uses_effective_org_max_running(
    user, workspace, monkeypatch, settings
):
    settings.AGENT_FIX_MAX_RUNNING = 2
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 1
    env1 = _new_org_env(user, workspace)
    env2 = _new_org_env(user, workspace)
    base_v = _agent_version(_definition(user, workspace))

    AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=env1,
        base_agent_version=base_v,
        state=AgentFixRun.State.RUNNING,
        request=_req(),
    )
    queued = AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=env2,
        base_agent_version=base_v,
        state=AgentFixRun.State.QUEUED,
        request=_req(),
    )
    assert promote_queued_fix_runs() == []

    # Cloud plan raising epoch_max_running to -1 clamps to AGENT_FIX_MAX_RUNNING (2).
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch(
            "ee.usage.services.entitlements.Entitlements.get_entitlement",
            side_effect=lambda _org, feat: -1 if feat == "epoch_max_running" else None,
        ),
    ):
        with patch("simulate.services.agent_fix_sandbox._send_admit_signals"):
            assert promote_queued_fix_runs() == [queued.id]


def test_run_issue_job_prechecks_quotas_without_consuming_start_rate(
    user, workspace, environment, settings
):
    project = Project.objects.create(
        name="Issue Quota Project",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    issue = _issue(project, cluster_id="cluster-quota-1")
    job, case = _in_review(environment, issue, user)
    launch = IssueLaunch(
        surfaces=[Surface.PROMPT],
        budget_credits=500,
    )
    settings.AGENT_FIX_START_RATE_PER_HOUR = 1
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 1
    # Exhaust monthly runs -> run_issue_job blocks BEFORE creating baseline run or consuming rate.
    AgentFixRun.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=_new_org_env(user, workspace),
        base_agent_version=environment.agent_version,
        state=AgentFixRun.State.READY,
        request=_req(),
    )
    with pytest.raises(HostedHarnessError) as exc:
        run_issue_job(job, case_ids=[str(case.id)], launch=launch, user=user)
    assert exc.value.code == "fix_org_monthly_quota_exceeded"
    assert (
        harness_usage.check_epoch_start_rate(
            user.organization_id, consume=False
        ).current
        == 0
    )


def test_advance_issue_job_reraises_429_and_closes_402(
    user, source_run, temporal, settings
):
    from simulate.models import AgentFixIssueJob

    project = Project.objects.create(
        name="Issue Advance Quota Project",
        organization=user.organization,
        workspace=source_run.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    issue = _issue(project, cluster_id="adv-quota-1")
    job, _ = _in_review(source_run.environment, issue, user)
    launch = IssueLaunch(surfaces=[Surface.PROMPT], budget_credits=500)
    AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
        baseline_run=source_run,
        launch=launch.model_dump(mode="json"),
    )

    # 1. Queue limit 429 is retryable -> advance_issue_job re-raises and leaves job open.
    settings.AGENT_FIX_MAX_QUEUED_PER_ORG = 0
    with pytest.raises(HostedHarnessError) as exc_queue:
        advance_issue_job(str(job.id))
    assert exc_queue.value.code == "fix_org_queue_limit_exceeded"
    assert exc_queue.value.status_code == 429
    assert exc_queue.value.retryable is True
    job.refresh_from_db()
    assert job.ending is None
    assert job.fix_run_id is None

    # 2. Start rate limit 429 is retryable -> advance_issue_job re-raises and leaves job open.
    settings.AGENT_FIX_MAX_QUEUED_PER_ORG = 10
    settings.AGENT_FIX_START_RATE_PER_HOUR = 1
    assert (
        harness_usage.check_epoch_start_rate(
            source_run.organization_id, consume=True
        ).allowed
        is True
    )
    with pytest.raises(HostedHarnessError) as exc_rate:
        advance_issue_job(str(job.id))
    assert exc_rate.value.code == "fix_start_rate_limited"
    assert exc_rate.value.status_code == 429
    assert exc_rate.value.retryable is True
    job.refresh_from_db()
    assert job.ending is None
    assert job.fix_run_id is None

    # 3. Monthly run quota 402 is NOT retryable -> advance_issue_job closes the job cleanly.
    settings.AGENT_FIX_START_RATE_PER_HOUR = 10
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 0
    assert advance_issue_job(str(job.id)) is True
    job.refresh_from_db()
    assert job.ending is not None
    assert job.ending["code"] == "fix_org_monthly_quota_exceeded"
    assert job.fix_run_id is None


def test_launch_options_unlimited_spend_returns_null_remaining_and_zero_remaining_blocks(
    auth_client, source_run, settings
):
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = -1
    resp_unlimited = auth_client.get(
        f"{BASE}/launch-options/",
        {"source_run_id": str(source_run.test_execution_id)},
    )
    assert resp_unlimited.status_code == 200
    assert resp_unlimited.json()["quotas"]["remaining_spend_credits"] is None
    assert resp_unlimited.json()["blocked"] is None

    # Now cap spend at 2 credits ($2.00 @ 1 credit = $1, OME-1975) and spend $2.00 -> remaining is 0 -> blocked at preflight.
    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 2
    _fix_run(source_run, state=AgentFixRun.State.READY, spent_usd=Decimal("2.0000"))
    resp_exhausted = auth_client.get(
        f"{BASE}/launch-options/",
        {"source_run_id": str(source_run.test_execution_id)},
    )
    assert resp_exhausted.status_code == 200
    data = resp_exhausted.json()
    assert data["blocked"]["code"] == "fix_org_spend_cap_exceeded"
    assert data["quotas"]["remaining_spend_credits"] == 0.0


def test_submit_outside_attempt_enforces_quotas_and_rate_limit(
    auth_client, source_run, storage, temporal, settings
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from simulate.services.agent_fix_outside import base_commit
    from simulate.tests.test_agent_fix_services import BASE_AGENT, _tree

    settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED = True
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 1
    settings.AGENT_FIX_START_RATE_PER_HOUR = 1

    def tree_file(variant: str):
        return SimpleUploadedFile(
            "tree.tar.gz", _tree({"agent.py": f"PROMPT = '{variant}'\n".encode()})
        )

    with patch("simulate.services.agent_fix_agents.HostedSourceAcquirer") as acquirer:
        acquirer.return_value.acquire.return_value = (_tree(BASE_AGENT), "")

        first = auth_client.post(
            f"{BASE}/coding-agent-attempts/",
            {
                "source_run_id": str(source_run.test_execution_id),
                "summary": "first attempt",
                "base_commit": base_commit(source_run),
                "tree": tree_file("one"),
            },
            format="multipart",
        )
        assert first.status_code == 201, first.content
        close_fix_run(first.json()["id"], AgentFixRun.State.NO_IMPROVEMENT)

        # Monthly runs exhausted -> 402
        second = auth_client.post(
            f"{BASE}/coding-agent-attempts/",
            {
                "source_run_id": str(source_run.test_execution_id),
                "summary": "second attempt",
                "base_commit": base_commit(source_run),
                "tree": tree_file("two"),
            },
            format="multipart",
        )
        assert second.status_code == 402
        assert second.json()["error"] == "fix_org_monthly_quota_exceeded"

        # Raise monthly runs -> hourly start rate exhausted -> 429 with Retry-After
        settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 10
        third = auth_client.post(
            f"{BASE}/coding-agent-attempts/",
            {
                "source_run_id": str(source_run.test_execution_id),
                "summary": "third attempt",
                "base_commit": base_commit(source_run),
                "tree": tree_file("three"),
            },
            format="multipart",
        )
        assert third.status_code == 429
        assert third.json()["error"] == "fix_start_rate_limited"
        assert int(third.headers["Retry-After"]) >= 1


def test_agent_fix_no_budget_and_requested_budget_cap_refuse_at_same_dollar_amount(
    user, source_run, settings
):
    """Both no-budget and requested-budget cap paths MUST use $1/credit (OME-1975)."""
    from simulate.selectors.agent_fix import org_epoch_admission_blocker

    settings.AGENT_FIX_MONTHLY_SPEND_CREDITS_PER_ORG = 5  # $5.00 cap
    settings.AGENT_FIX_MONTHLY_RUNS_PER_ORG = 100
    settings.AGENT_FIX_START_RATE_PER_HOUR = 100
    _fix_run(
        source_run,
        state=AgentFixRun.State.STOPPED,
        budget_usd=5.0,
        spent_usd=Decimal("5.0000"),
    )
    # No-budget path ($5 spent >= 5 credits) -> refused
    err_no_budget = org_epoch_admission_blocker(
        source_run.organization_id, requested_budget_usd=None, check_rate=False
    )
    assert (
        err_no_budget is not None and err_no_budget.code == "fix_org_spend_cap_exceeded"
    )

    # Requested-budget path ($5 spent + $0.50 requested > 5 credits) -> refused at same $5 cap
    err_with_budget = org_epoch_admission_blocker(
        source_run.organization_id,
        requested_budget_usd=Decimal("0.50"),
        check_rate=False,
    )
    assert (
        err_with_budget is not None
        and err_with_budget.code == "fix_org_spend_cap_exceeded"
    )
