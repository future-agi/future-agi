"""Deterministic unit tests for Pricing V2 FA guards:
- checkout-ee action SHA pinning and fail-closed release branch behavior
- workspace creation plan/contract limit enforcement
- model pricing accuracy, exact-version matching, and gateway catalog parity
- zero free-tier allowance enforcement (never treated as unlimited)
- Simulate V2 run-limit pricing and sandbox compute usage emission
- gateway ZDR fail-closed storage mode, gateway_log_bytes metering, and semantic-only cache hits
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]


def _extract_checkout_ee_resolve_script() -> str:
    action_path = REPO_ROOT / ".github" / "actions" / "checkout-ee" / "action.yml"
    doc = yaml.safe_load(action_path.read_text())
    for step in doc["runs"]["steps"]:
        if step.get("id") == "resolve-ee":
            return step["run"]
    raise AssertionError("resolve-ee step not found in checkout-ee/action.yml")


def test_checkout_ee_action_pins_sha_and_fails_closed_on_release_branch(tmp_path):
    script = _extract_checkout_ee_resolve_script()
    remote = tmp_path / "ee-remote.git"
    seed = tmp_path / "ee-seed"
    work = tmp_path / "ee-work"

    env_git = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, env=env_git)
    subprocess.run(["git", "init", "-b", "dev", str(seed)], check=True, env=env_git)
    (seed / "f.txt").write_text("dev-commit\n")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True, env=env_git)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "dev"], check=True, env=env_git
    )
    subprocess.run(
        ["git", "-C", str(seed), "remote", "add", "origin", str(remote)],
        check=True,
        env=env_git,
    )
    subprocess.run(
        ["git", "-C", str(seed), "push", "origin", "dev"], check=True, env=env_git
    )

    # Create a separate billing branch with a distinct commit SHA
    subprocess.run(
        ["git", "-C", str(seed), "checkout", "-b", "feat/billing-v2"],
        check=True,
        env=env_git,
    )
    (seed / "f.txt").write_text("billing-v2\n")
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-am", "billing"], check=True, env=env_git
    )
    billing_sha = subprocess.check_output(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], text=True, env=env_git
    ).strip()
    subprocess.run(
        ["git", "-C", str(seed), "push", "origin", "feat/billing-v2"],
        check=True,
        env=env_git,
    )

    subprocess.run(["git", "clone", str(remote), str(work)], check=True, env=env_git)

    def run_resolve(extra_env: dict[str, str]):
        gh_out = tmp_path / f"gh-out-{uuid4().hex}"
        run_env = {
            **env_git,
            "EE_REPO_BRANCH": "release/2026-12-11",
            "EE_BASE_REF": "dev",
            "EE_RELEASE_POINTER": "",
            "EE_INPUT_SHA": "",
            "EE_ALLOW_FALLBACK": "true",
            "EE_API_TOKEN": "",
            "GITHUB_OUTPUT": str(gh_out),
            **extra_env,
        }
        res = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", script],
            cwd=str(work),
            env=run_env,
            capture_output=True,
            text=True,
        )
        return res, gh_out.read_text() if gh_out.exists() else ""

    # 1. Valid explicit SHA pin checks out the exact billing commit
    res, out_txt = run_resolve({"EE_INPUT_SHA": billing_sha})
    assert res.returncode == 0, res.stderr
    assert f"resolved-sha={billing_sha}" in out_txt
    head = subprocess.check_output(
        ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
    ).strip()
    assert head == billing_sha

    # 2. Unavailable SHA pin fails closed (never falls back to dev)
    res_bad, _ = run_resolve({"EE_INPUT_SHA": "deadbeef" * 5})
    assert res_bad.returncode != 0

    # 3. Release branch with no EE counterpart fails closed even if dev exists
    res_rel, _ = run_resolve(
        {"EE_REPO_BRANCH": "release/no-ee-match", "EE_BASE_REF": "release/no-ee-match"}
    )
    assert res_rel.returncode != 0


def test_model_pricing_list_rates_exact_version_and_gateway_parity():
    from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

    expected = {
        "gpt-4o-mini": (0.15, 0.6),
        "openai/gpt-4o-mini": (0.15, 0.6),
        "gpt-4o": (2.5, 10.0),
        "o3": (2.0, 8.0),
        "claude-sonnet-5": (2.0, 10.0),
        "gemini-3.6-flash": (0.75, 3.75),
        "command-r-plus": (2.5, 10.0),
        "command-r-plus-08-2024": (2.5, 10.0),
        "grok-4.7": (2.0, 6.0),
        "xai/grok-4.7": (2.0, 6.0),
        "gpt-6.2-sol": (2.0, 10.0),
        "claude-fable-5-2": (8.0, 40.0),
        "gemini-4-neon": (3.0, 15.0),
    }
    # List prices in force during 2026 (some Gemini Flash rates change on 1 Jan 2027).
    priced_at = datetime(2026, 6, 1, tzinfo=UTC)
    for name, (exp_in, exp_out) in expected.items():
        p = get_model_pricing(name, at=priced_at)
        assert p is not None, f"Missing pricing for {name}"
        assert p["input_per_1M_tokens"] == pytest.approx(exp_in, rel=0.01)
        assert p["output_per_1M_tokens"] == pytest.approx(exp_out, rel=0.01)

    # Unknown future model versions must NEVER borrow an older version's price
    for unknown in (
        "grok-4.9",
        "xai/grok-4.98765",
        "claude-sonnet-5-9",
        "deepseek-v4",
        "totally-unknown-model-x1",
    ):
        assert get_model_pricing(unknown) is None, (
            f"{unknown} unexpectedly matched a price"
        )

    # Parity check (<= 1% drift) against bundled gateway litellm.json
    gw_db = json.loads(
        (
            REPO_ROOT / "agentcc-gateway" / "internal" / "modeldb" / "litellm.json"
        ).read_text()
    )
    for key in (
        "gpt-4o-mini",
        "gpt-4o",
        "o3",
        "claude-sonnet-5",
        "command-r-plus",
        "gpt-6.2-sol",
        "gemini-4-neon",
    ):
        fa_p = get_model_pricing(key)
        gw_p = gw_db[key]
        assert fa_p is not None
        assert fa_p["input_per_1M_tokens"] == pytest.approx(
            gw_p["input_cost_per_token"] * 1e6, rel=0.01
        )
        assert fa_p["output_per_1M_tokens"] == pytest.approx(
            gw_p["output_cost_per_token"] * 1e6, rel=0.01
        )


def test_workspace_plan_limit_denies_over_limit_and_names_upgrade_url(monkeypatch):
    from accounts.views import workspace as ws_views

    org = SimpleNamespace(id="org-dev-ws")
    seen_filters: list[dict] = []

    def _ws_filter(**kwargs):
        seen_filters.append(kwargs)
        return SimpleNamespace(count=lambda: 1)

    monkeypatch.setattr(
        ws_views,
        "Workspace",
        SimpleNamespace(objects=SimpleNamespace(filter=_ws_filter)),
    )

    dep_mod = types.ModuleType("ee.usage.deployment")
    dep_mod.DeploymentMode = SimpleNamespace(
        is_oss=lambda: False, is_cloud=lambda: True
    )
    monkeypatch.setitem(sys.modules, "ee.usage.deployment", dep_mod)

    seen_calls: list[dict] = []

    def _strict_check_v2_limit(
        o,
        res,
        current_or_requested=None,
        *,
        increment=0,
        sub=None,
        cat=None,
        effective=None,
    ):
        seen_calls.append(
            {
                "org": o,
                "resource": res,
                "current_or_requested": current_or_requested,
                "increment": increment,
            }
        )
        return {
            "allowed": False,
            "error_code": "PLAN_LIMIT_EXCEEDED",
            "limit": 1,
            "upgrade_plan": "team",
            "reason": "Developer plan allows 1 workspace.",
        }

    ev2_mod = types.ModuleType("ee.cloud.billing.entitlements_v2")
    ev2_mod.check_v2_limit = _strict_check_v2_limit
    ee_cloud_billing = types.ModuleType("ee.cloud.billing")
    ee_cloud_billing.entitlements_v2 = ev2_mod
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", ee_cloud_billing)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", ev2_mod)

    denial = ws_views._check_workspace_plan_limit(org)
    assert denial is not None
    assert seen_filters == [{"organization": org, "is_active": True}]
    assert seen_calls == [
        {
            "org": org,
            "resource": "workspaces",
            "current_or_requested": 1,
            "increment": 1,
        }
    ]
    assert denial["error_code"] == "PLAN_LIMIT_EXCEEDED"
    assert denial["limit"] == 1
    assert denial["upgrade_plan"] == "team"
    assert denial["upgrade_url"] == "/dashboard/settings/pricing"


def test_metering_zero_free_allowance_never_means_unlimited(monkeypatch):
    from ee.usage.services import metering

    fake_cfg = SimpleNamespace(
        get_call_type=lambda ev: SimpleNamespace(dimension="ai_credits", per_call=1),
        get_plan=lambda p: SimpleNamespace(usage_caps="hard"),
        get_dimension=lambda d: SimpleNamespace(
            display_name="Evals",
            native_to_display_divisor=Decimal(1),
            native_unit="runs",
        ),
        get_free_allowance=lambda d, p: Decimal(0),
    )
    monkeypatch.setattr(metering.BillingConfig, "get", staticmethod(lambda: fake_cfg))
    monkeypatch.setattr(metering, "_get_cached_billing_status", lambda org_id: "active")
    monkeypatch.setattr(metering, "get_cached_plan", lambda org_id: "free")
    monkeypatch.setattr(
        "ee.usage.services.balance_cache.admission_refusal",
        lambda org_id, event_type: None,
    )
    monkeypatch.setattr(
        metering, "get_redis", lambda: SimpleNamespace(get=lambda k: None)
    )
    monkeypatch.setattr(
        metering,
        "_eval_check_quota",
        lambda key, limit, amount: -1 if (limit >= 0 and amount > limit) else 0,
    )
    # The Redis quota path is under test; Cloud's V2 admission is tested in ee.
    monkeypatch.setattr(
        metering, "_check_cloud_v2_usage_admission", lambda *a, **kw: None
    )

    # With no wallet balance, 0 free allowance MUST block (never unlimited)
    res = metering.check_usage("org-zero", "turing_large_evaluator")
    assert res.allowed is False
    assert res.error_code == "FREE_TIER_LIMIT"
    assert res.limit == 0.0
    assert res.upgrade_cta is not None
    # A legacy free plan is pointed at Pay-as-you-go (OME-2292).
    assert res.upgrade_cta.plan == "payg"


def test_simulate_v2_run_limit_pricing_and_sandbox_usage_emission(monkeypatch):
    from simulate.services import harness_usage

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

    # Stub Cloud EE pricing_v2 catalog: separate per-minute voice_sim_minutes
    # pricing is retired; voice simulation follows uniform sandbox compute rates.
    fake_cat = SimpleNamespace(
        usage_rates={
            "sandbox_vcpu_hours": SimpleNamespace(
                plan_usd={},
                usd=Decimal("0.0014"),
                tiers=(),
            ),
            "sandbox_ram_gib_hours": SimpleNamespace(
                plan_usd={},
                usd=Decimal("0.0011"),
                tiers=(),
            ),
        }
    )
    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.load_catalog = lambda: fake_cat
    pv2_mod.V2_RETIRED_LEGACY_DIMENSIONS = frozenset({"voice_sim_minutes"})
    ee_cloud_billing = types.ModuleType("ee.cloud.billing")
    ee_cloud_billing.pricing_v2 = pv2_mod
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", ee_cloud_billing)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)

    assert harness_usage.dimension_unit_usd("voice_sim_minutes") == Decimal("0")
    assert harness_usage.dimension_unit_usd("sandbox_vcpu_hours") == Decimal("0.0014")
    assert harness_usage.dimension_unit_usd("sandbox_ram_gib_hours") == Decimal(
        "0.0011"
    )

    # Sandbox runtime emission produces idempotent vCPU-second and GiB-second events
    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", lambda ev: emitted.append(ev))
    monkeypatch.setattr(harness_usage, "_billable_records", lambda *a, **kw: [])

    from django.utils import timezone

    now = timezone.now()
    attempt = SimpleNamespace(
        id=uuid4(),
        created_at=now,
        cleanup_verified_at=now,
        expires_at=now,
        sandbox_runtime={
            "seconds": 1800,
            "vcpu": 2,
            "ram_gib": 4,
            "ended_at": now.isoformat(),
        },
        job=SimpleNamespace(
            id=uuid4(),
            organization_id=uuid4(),
            workspace_id=uuid4(),
            test_execution_id=None,
        ),
    )
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    harness_usage._emit_sandbox_runtime_delta(
        attempt,
        delta_seconds=1800.0,
        billed_end_seconds=1800.0,
        vcpus=Decimal("2"),
        ram_gib=Decimal("4"),
        now=now,
    )
    by_type = {ev.event_type: ev for ev in emitted}
    assert "sandbox_vcpu_seconds" in by_type
    assert "sandbox_ram_gib_seconds" in by_type
    assert by_type["sandbox_vcpu_seconds"].amount == pytest.approx(3600.0)
    assert by_type["sandbox_ram_gib_seconds"].amount == pytest.approx(7200.0)


def test_log_ingestion_zdr_fail_closed_and_semantic_only_cache_hits(monkeypatch):
    from agentcc.services import log_ingestion

    # 1. Semantic vs exact/304 cache hit classification
    assert (
        log_ingestion._is_semantic_cache_hit(
            {"cache_hit": True, "cache_type": "semantic"}
        )
        is True
    )
    assert (
        log_ingestion._is_semantic_cache_hit(
            {"cache_hit": True, "metadata": {"cache_tier": "l2"}}
        )
        is True
    )
    assert (
        log_ingestion._is_semantic_cache_hit({"cache_hit": True, "cache_type": "exact"})
        is False
    )
    assert (
        log_ingestion._is_semantic_cache_hit({"cache_hit": True, "cache_type": "l1"})
        is False
    )
    assert (
        log_ingestion._is_semantic_cache_hit(
            {"cache_hit": True, "status_code": 304, "cache_type": "semantic"}
        )
        is False
    )
    assert log_ingestion._is_semantic_cache_hit({"cache_hit": True}) is False

    # 2. _gateway_log_storage_mode fails closed ("off") on DB lookup failure
    broken_qs = SimpleNamespace(
        filter=lambda **kw: (_ for _ in ()).throw(RuntimeError("db error"))
    )
    ret_mod = types.ModuleType("ee.usage.models.retention_policy")
    ret_mod.OrganizationRetentionPolicy = SimpleNamespace(objects=broken_qs)
    monkeypatch.setitem(sys.modules, "ee.usage.models.retention_policy", ret_mod)

    assert (
        log_ingestion._gateway_log_storage_mode(SimpleNamespace(id="org-zdr")) == "off"
    )


def test_check_usage_routes_developer_orgs_through_entitlements_v2(monkeypatch):
    from ee.usage.services import metering

    calls = []

    def fake_v2_admission(org, dimension, amount, *, period=None):
        calls.append((org.id, dimension, amount, period))
        if org.id == "org-dev-empty":
            return {
                "allowed": False,
                "error_code": "DEVELOPER_CREDITS_EXHAUSTED",
                "reason": "Wallet $0.00 cannot cover call",
                "dimension": dimension,
                "current_usage": 10.0,
                "free_allowance": 0.0,
            }
        return {
            "allowed": True,
            "dimension": dimension,
            "current_usage": 1.0,
            "free_allowance": 0.0,
        }

    ev2_mod = types.ModuleType("ee.cloud.billing.entitlements_v2")
    ev2_mod.check_v2_usage_admission = fake_v2_admission
    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.resolve_v2_dimension_for_event_type = lambda ev: "eval_judge_runs"
    cloud_pkg = types.ModuleType("ee.cloud")
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.entitlements_v2 = ev2_mod
    billing_pkg.pricing_v2 = pv2_mod
    cloud_pkg.billing = billing_pkg

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", ev2_mod)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)

    fake_cfg = SimpleNamespace(
        get_call_type=lambda ev: SimpleNamespace(dimension="ai_credits", per_call=5),
        get_plan=lambda p: SimpleNamespace(usage_caps="hard"),
        get_dimension=lambda d: SimpleNamespace(
            display_name="AI Credits",
            native_unit="credits",
            native_to_display_divisor=Decimal(1),
        ),
    )
    monkeypatch.setattr(
        metering.BillingConfig, "get", classmethod(lambda cls: fake_cfg)
    )
    monkeypatch.setattr(metering, "_get_cached_billing_status", lambda org_id: "active")
    monkeypatch.setattr(metering, "get_cached_plan", lambda org_id: "free")
    monkeypatch.setattr(
        "ee.usage.services.balance_cache.admission_refusal",
        lambda org_id, event_type: None,
    )

    denied = metering.check_usage("org-dev-empty", "turing_large_evaluator")
    assert denied.allowed is False
    assert denied.error_code == "DEVELOPER_CREDITS_EXHAUSTED"
    assert denied.dimension == "ai_credits"
    assert denied.upgrade_cta is not None and denied.upgrade_cta.plan == "team"

    allowed = metering.check_usage("org-dev-funded", "turing_large_evaluator")
    assert allowed.allowed is True
    assert allowed.dimension == "ai_credits"
    assert len(calls) == 2
    assert calls[0][0] == "org-dev-empty" and calls[0][1] == "ai_credits"


def test_get_free_allowance_distinguishes_zero_from_unset_and_lua_enforces_zero():
    from ee.usage.services.config import BillingConfig

    cfg = BillingConfig.__new__(BillingConfig)
    cfg._schema = SimpleNamespace(
        dimensions={
            "ai_credits": SimpleNamespace(display_unit="credits"),
            "custom_dim": SimpleNamespace(display_unit="units"),
        },
        entitlements={
            "free_ai_credits": {"free": 0},
        },
    )

    assert cfg.get_free_allowance_or_none("ai_credits", "free") == Decimal("0")
    assert cfg.get_free_allowance_or_none("custom_dim", "free") is None
    assert cfg.get_free_allowance("ai_credits", "free") == Decimal("0")
    assert cfg.get_free_allowance("custom_dim", "free") == Decimal("0")

    lua_path = REPO_ROOT / "futureagi" / "ee" / "usage" / "lua" / "check_quota.lua"
    lua_src = lua_path.read_text()
    assert "if limit < 0 then" in lua_src
    assert "if limit <= 0 then" not in lua_src


def test_eval_result_bytes_and_sim_recording_bytes_emitters(monkeypatch):
    from simulate.services import alk_simulate_ingestion
    from tracer.services.eval_tasks import entries

    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", lambda ev: emitted.append(ev))

    eval_ws_id = uuid4()
    fake_row = SimpleNamespace(
        id=uuid4(), organization_id=uuid4(), workspace_id=eval_ws_id
    )
    entries._emit_eval_result_bytes(
        fake_row,
        {
            "eval_type_id": "faithfulness",
            "output_metadata": {"score": 0.95, "tokens": 120},
            "result": "passed",
            "reason": "Grounded in context",
        },
    )
    assert len(emitted) == 1
    assert emitted[0].event_type == "eval_result_bytes"
    assert emitted[0].amount > 128
    assert emitted[0].properties["workspace_id"] == str(eval_ws_id)

    rec_ws_id = uuid4()
    fake_call = SimpleNamespace(
        id=uuid4(),
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(organization_id=uuid4(), workspace_id=rec_ws_id)
        ),
    )
    alk_simulate_ingestion._emit_sim_recording_bytes(
        call_execution=fake_call,
        size_bytes=262144,
        kind="combined",
        object_key="alk-recordings/test/combined/abc.wav",
    )
    assert len(emitted) == 2
    assert emitted[1].event_type == "sim_recording_bytes"
    assert emitted[1].amount == 262144
    assert emitted[1].properties["workspace_id"] == str(rec_ws_id)


def test_resolve_eval_workspace_id_prefers_direct_and_never_raises(monkeypatch):
    from tracer.services.eval_tasks import entries

    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", lambda ev: emitted.append(ev))

    class _ExplodingProjectRow:
        id = uuid4()
        organization_id = uuid4()

        def __init__(self, workspace_id=None):
            self.workspace_id = workspace_id
            self.project_reads = 0

        @property
        def project(self):
            self.project_reads += 1
            raise RuntimeError("project relation unavailable")

    direct_row = _ExplodingProjectRow(workspace_id="ws-direct")
    assert entries._resolve_eval_workspace_id(direct_row, {}) == "ws-direct"
    assert direct_row.project_reads == 0

    broken_row = _ExplodingProjectRow(workspace_id=None)
    entries._emit_eval_result_bytes(broken_row, {"result": "passed"})
    assert broken_row.project_reads == 1
    assert len(emitted) == 1
    assert emitted[0].properties["workspace_id"] == ""


def test_text_call_billed_in_tokens_by_the_chat_executor(monkeypatch):
    from simulate.services import test_executor

    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", lambda ev: emitted.append(ev))
    # The watermark claim is a conditional UPDATE on the call row, covered by
    # the simulate billing tests; here it is granted so only the unit is read.
    monkeypatch.setattr(
        test_executor,
        "advance_text_call_billed_watermark",
        lambda call_execution, total_tokens: (0, int(total_tokens)),
    )
    ws_id = uuid4()
    ok = test_executor.emit_text_call_usage(
        SimpleNamespace(
            id=uuid4(),
            test_execution=SimpleNamespace(
                run_test=SimpleNamespace(workspace_id=ws_id)
            ),
        ),
        org_id=uuid4(),
        total_tokens=1850,
        turns=4,
        outcome="completed",
    )
    assert ok is True
    assert len(emitted) == 1
    assert emitted[0].event_type == "text_call"
    assert emitted[0].amount == 1850
    assert emitted[0].properties["unit"] == "tokens"
    assert emitted[0].properties["workspace_id"] == str(ws_id)

    # A call without test_execution still emits rather than losing the charge.
    ok_missing = test_executor.emit_text_call_usage(
        SimpleNamespace(id=uuid4()),
        org_id=uuid4(),
        total_tokens=500,
        turns=1,
        outcome="completed",
    )
    assert ok_missing is True
    assert len(emitted) == 2
    assert emitted[1].properties["workspace_id"] == ""


@pytest.mark.asyncio
async def test_voice_cost_activity_never_bills_a_text_call(monkeypatch):
    """A chat call is billed by the chat executor under text_call_usage_event_id.

    The voice workflow's cost activity must not bill it again under its own
    event id, and must never bill a token count estimated from the transcript.
    """
    from unittest.mock import AsyncMock, MagicMock

    from temporalio.testing import ActivityEnvironment

    from ee.voice.temporal.activities import voice_large
    from simulate.temporal.types.activities import DeductCostInput

    text_call = SimpleNamespace(
        id=uuid4(),
        simulation_call_type=voice_large.CallExecution.SimulationCallType.TEXT,
        duration_seconds=95,
        started_at=None,
        call_metadata={},
        provider_call_data={},
        transcript="Hello world " * 40,
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(organization_id=uuid4())
        ),
    )
    manager = MagicMock()
    manager.select_related.return_value.aget = AsyncMock(return_value=text_call)
    monkeypatch.setattr(voice_large.CallExecution, "objects", manager)
    monkeypatch.setattr(voice_large, "close_old_connections", lambda: None)
    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    await ActivityEnvironment().run(
        voice_large.deduct_call_cost,
        DeductCostInput(call_id=str(text_call.id), org_id="org", cost=0),
    )

    assert emitted == []


def test_checkout_ee_callers_unpinned_from_stale_sha_and_release_images_sends_ee_sha():
    workflows_dir = REPO_ROOT / ".github" / "workflows"
    stale_sha = "6e68eb2e584790252b18ab085e14c9c95cb7c55a"
    caller_count = 0
    for wf in sorted(workflows_dir.glob("*.yml")):
        text = wf.read_text()
        assert stale_sha not in text, (
            f"Stale checkout-ee pin still present in {wf.name}"
        )
        caller_count += text.count("future-agi/future-agi/.github/actions/checkout-ee@")
    assert caller_count == 8

    release_wf = (workflows_dir / "release-images.yml").read_text()
    assert "client_payload[ee_sha]" in release_wf
    assert "ee_sha:" in release_wf


def test_native_voice_v2_admission_hard_stops_zero_wallet_developer_org(monkeypatch):
    """Under Pricing V2 with retired voice_sim_minutes, native voice admission
    must gate on funded rl_environment_model_usd rather than $0 informational
    voice_sim_minutes so zero-wallet Developer orgs are hard-stopped."""
    from unittest.mock import MagicMock

    from ee.usage.services import metering
    from simulate.models.test_execution import CallExecution
    from simulate.services.test_executor import TestExecutor

    fake_redis = MagicMock()
    fake_redis.get.return_value = None
    monkeypatch.setattr(metering, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(metering, "get_cached_plan", lambda _org_id: "free")
    monkeypatch.setattr(
        metering, "_get_cached_billing_status", lambda _org_id: "active"
    )
    monkeypatch.setattr(
        "ee.usage.services.balance_cache.admission_refusal", lambda *_a, **_kw: None
    )

    fake_cfg = MagicMock()
    fake_cfg.get_call_type.side_effect = lambda et: (
        SimpleNamespace(dimension="voice_sim_minutes", per_call=None)
        if et == "voice_call"
        else (_ for _ in ()).throw(KeyError(et))
    )
    fake_cfg.get_plan.return_value = SimpleNamespace(usage_caps="hard")
    monkeypatch.setattr(
        metering.BillingConfig, "get", classmethod(lambda cls: fake_cfg)
    )

    retired_cat = SimpleNamespace(
        usage_rates={
            "rl_environment_model_usd": SimpleNamespace(usd=1.0),
        },
        resolve_v2_call_type=lambda et: (
            SimpleNamespace(
                dimension="rl_environment_model_usd", divisor=1, per_call=None
            )
            if et == "rl_environment_model_usd"
            else None
        ),
    )
    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.load_catalog = lambda _path=None: retired_cat
    pv2_mod.V2_RETIRED_LEGACY_DIMENSIONS = frozenset({"voice_sim_minutes"})

    admission_calls: list[tuple[str, float]] = []

    def _fake_v2_admission(_org, dimension, *, amount=1, period=None):
        admission_calls.append((dimension, float(amount)))
        if dimension == "voice_sim_minutes":
            return {"allowed": True, "funded_by": "informational_included"}
        if dimension == "rl_environment_model_usd":
            return {
                "allowed": False,
                "error_code": "DEVELOPER_CREDITS_EXHAUSTED",
                "reason": "Developer wallet credits exhausted for rl_environment_model_usd.",
                "current_usage": 0.0,
                "free_allowance": 0.0,
            }
        return {"allowed": True}

    ent_mod = types.ModuleType("ee.cloud.billing.entitlements_v2")
    ent_mod.check_v2_usage_admission = _fake_v2_admission

    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.pricing_v2 = pv2_mod
    billing_pkg.entitlements_v2 = ent_mod
    cloud_pkg = types.ModuleType("ee.cloud")
    cloud_pkg.billing = billing_pkg

    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", ent_mod)

    # 1. check_usage("voice_call") gates on rl_environment_model_usd and hard-stops!
    res = metering.check_usage("org-zero-wallet", "voice_call")
    assert res.allowed is False
    assert res.error_code == "DEVELOPER_CREDITS_EXHAUSTED"
    assert res.dimension == "rl_environment_model_usd"
    assert admission_calls == [("rl_environment_model_usd", 0.01)]

    # 2. TestExecutor._check_call_balance for native VOICE calls denies zero-wallet org!
    executor = object.__new__(TestExecutor)
    allowed, _bal, _est, err = executor._check_call_balance(
        SimpleNamespace(id="org-zero-wallet"),
        CallExecution.SimulationCallType.VOICE,
    )
    assert allowed is False
    assert "rl_environment_model_usd" in (err or "")

    # 3. Direct check_usage("rl_environment_model_usd") resolves via V2 catalog fallback (never fails open).
    admission_calls.clear()
    direct_res = metering.check_usage(
        "org-zero-wallet", "rl_environment_model_usd", amount=0.05
    )
    assert direct_res.allowed is False
    assert direct_res.error_code == "DEVELOPER_CREDITS_EXHAUSTED"
    assert admission_calls == [("rl_environment_model_usd", 0.05)]

    # 4. Paid V2 org paused on rl_environment_model_usd is refused on voice_call admission.
    fake_cfg.get_plan.return_value = SimpleNamespace(usage_caps="soft")
    fake_redis.get.side_effect = lambda key: (
        "1" if key == "pause:org-paused:rl_environment_model_usd" else None
    )
    paused_res = metering.check_usage("org-paused", "voice_call")
    assert paused_res.allowed is False
    assert paused_res.error_code == "BUDGET_PAUSED"
    assert paused_res.dimension == "rl_environment_model_usd"


@pytest.mark.asyncio
async def test_voice_cost_activity_emits_model_credits_for_v2_native_voice_call(
    monkeypatch,
):
    """The Temporal voice cost activity emits rl_environment_model_micros alongside
    voice_call telemetry under Pricing V2 so native voice runs are never $0."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock

    from temporalio.testing import ActivityEnvironment

    from ee.voice.temporal.activities import voice_large
    from simulate.services import harness_usage, test_executor, voice_billing
    from simulate.temporal.types.activities import DeductCostInput

    call_id = uuid4()
    org_id = uuid4()
    ws_id = uuid4()
    voice_call = SimpleNamespace(
        id=call_id,
        simulation_call_type=voice_large.CallExecution.SimulationCallType.VOICE,
        duration_seconds=120,
        started_at=datetime(2026, 4, 2, 10, 0, 0, tzinfo=UTC),
        call_metadata={voice_billing.SYSTEM_ENGINE_COSTS_METADATA_KEY: True},
        customer_cost_breakdown={
            "stt": {"cost": 3.00},
            "llm": {"cost": 4.99},
            "tts": {"cost": 2.00},
        },
        provider_call_data={
            "vapi": {"costBreakdown": {"stt": 3.00, "llm": 4.99, "tts": 2.00}}
        },
        stt_cost_cents=2,
        llm_cost_cents=4,
        tts_cost_cents=2,
        cost_cents=8,
        test_execution=SimpleNamespace(
            run_test=SimpleNamespace(organization_id=org_id, workspace_id=ws_id)
        ),
    )

    manager = MagicMock()
    manager.select_related.return_value.aget = AsyncMock(return_value=voice_call)
    monkeypatch.setattr(voice_large.CallExecution, "objects", manager)
    monkeypatch.setattr(voice_large, "close_old_connections", lambda: None)
    monkeypatch.setattr(test_executor, "claim_voice_call_charge", lambda _c: True)
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(harness_usage, "org_uses_v2_first", lambda _org_id: True)

    retired_cat = SimpleNamespace(
        usage_rates={
            "rl_environment_model_usd": SimpleNamespace(
                plan_usd={}, usd=Decimal("1"), tiers=()
            )
        }
    )
    pv2_mod = types.ModuleType("ee.cloud.billing.pricing_v2")
    pv2_mod.load_catalog = lambda: retired_cat
    pv2_mod.V2_RETIRED_LEGACY_DIMENSIONS = frozenset({"voice_sim_minutes"})
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.pricing_v2 = pv2_mod
    cloud_pkg = types.ModuleType("ee.cloud")
    cloud_pkg.billing = billing_pkg
    monkeypatch.setitem(sys.modules, "ee.cloud", cloud_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", billing_pkg)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.pricing_v2", pv2_mod)

    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    await ActivityEnvironment().run(
        voice_large.deduct_call_cost,
        DeductCostInput(call_id=str(call_id), org_id=str(org_id), cost=0),
    )

    by_type = {ev.event_type: ev for ev in emitted}
    assert set(by_type.keys()) == {"voice_call", "rl_environment_model_micros"}
    assert by_type["voice_call"].amount == pytest.approx(2.0)
    assert by_type["rl_environment_model_micros"].amount == 80_000
    assert by_type["rl_environment_model_micros"].event_id == (
        voice_billing.native_voice_model_usage_event_id(voice_call)
    )


def test_check_usage_v2_fallback_missing_v1_plan_delegates_to_v2_admission(
    monkeypatch,
):
    """When a call type resolves via the V2 catalog fallback and V1 billing
    plans are absent (get_plan raises KeyError), check_usage delegates to Cloud
    V2 admission while non-fallback call types still propagate KeyError."""
    from unittest.mock import MagicMock

    from ee.usage.services import metering

    fake_redis = MagicMock()
    fake_redis.get.return_value = None
    monkeypatch.setattr(metering, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(metering, "get_cached_plan", lambda _org_id: "free")
    monkeypatch.setattr(
        metering, "_get_cached_billing_status", lambda _org_id: "active"
    )
    monkeypatch.setattr(
        "ee.usage.services.balance_cache.admission_refusal", lambda *_a, **_kw: None
    )

    fake_cfg = MagicMock()
    fake_cfg.get_call_type.side_effect = lambda et: (
        SimpleNamespace(dimension="eval_runs", per_call=1)
        if et == "v1_call_type"
        else (_ for _ in ()).throw(KeyError(et))
    )
    fake_cfg.get_plan.side_effect = KeyError("Plan 'free' not found. Valid plans: []")
    monkeypatch.setattr(
        metering.BillingConfig, "get", classmethod(lambda cls: fake_cfg)
    )
    monkeypatch.setattr(
        metering,
        "_resolve_v2_call_type_fallback",
        lambda et: ("ai_credits", None, 1.0) if et == "jev_evaluator" else None,
    )
    monkeypatch.setattr(metering, "_get_current_period", lambda: "2026-12")

    # 1. V2-fallback call type allows cleanly when V2 admission returns None.
    calls: list[tuple[str, str, float, str]] = []

    def _allow_none(org_id, dimension, amount, period):
        calls.append((org_id, dimension, amount, period))
        return None

    monkeypatch.setattr(metering, "_check_cloud_v2_usage_admission", _allow_none)
    res_allow = metering.check_usage("org-empty-v1", "jev_evaluator", amount=2.5)
    assert res_allow == metering.CheckResult(allowed=True, dimension="ai_credits")
    assert calls == [("org-empty-v1", "ai_credits", 2.5, "2026-12")]

    # 2. V2-fallback call type propagates denial when V2 admission denies.
    denied = metering.CheckResult(
        allowed=False,
        error_code="DEVELOPER_CREDITS_EXHAUSTED",
        reason="Developer wallet credits exhausted for ai_credits.",
        dimension="ai_credits",
    )
    monkeypatch.setattr(
        metering, "_check_cloud_v2_usage_admission", lambda *_a, **_kw: denied
    )
    res_deny = metering.check_usage("org-empty-v1", "jev_evaluator", amount=2.5)
    assert res_deny == denied

    # 3. Non-fallback V1 call type still raises KeyError when the plan is missing.
    with pytest.raises(KeyError, match="Plan 'free' not found"):
        metering.check_usage("org-empty-v1", "v1_call_type")
