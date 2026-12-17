"""Unit tests for the Cloud-mode RL billing staging fixture lane script."""

from __future__ import annotations

import importlib.util
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[3] / "scripts" / "rl_billing_staging_lane.py"
)


def _load_lane_module():
    spec = importlib.util.spec_from_file_location(
        "rl_billing_staging_lane", _SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


lane = _load_lane_module()


def _valid_config(**overrides):
    defaults = {
        "harness_public_base_url": "https://staging-platform.example.test/",
        "cloud_deployment": "DEV",
        "platform_org_id": "org-platform-1",
        "sandbox_gateway_url": "https://gateway.staging.example.test",
        "admin_gateway_url": "https://gateway.staging.example.test:8443",
        "env_name": "staging-rl-env",
        "sandbox_rate_per_sec": Decimal("0.0002"),
    }
    defaults.update(overrides)
    return lane.validate_staging_fixture_config(**defaults)


def test_validate_staging_fixture_config_accepts_valid_cloud_fixture():
    cfg = _valid_config()
    assert cfg.harness_public_base_url == "https://staging-platform.example.test"
    assert cfg.cloud_deployment == "DEV"
    assert cfg.platform_org_id == "org-platform-1"


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("harness_public_base_url", "", "HARNESS_PUBLIC_BASE_URL is required"),
        (
            "harness_public_base_url",
            "http://staging-platform.example.test",
            "must be a valid https:// URL",
        ),
        (
            "harness_public_base_url",
            "https://user:pass@staging-platform.example.test",
            "must not embed credentials",
        ),
        ("cloud_deployment", "OSS", "CLOUD_DEPLOYMENT must be one of"),
        ("platform_org_id", "", "RL_PLATFORM_ORG_ID is required"),
        (
            "admin_gateway_url",
            "https://other-gateway.staging.example.test",
            "Gateway host mismatch",
        ),
        (
            "sandbox_rate_per_sec",
            Decimal("0"),
            "RL_SANDBOX_RATE_PER_SEC must be positive",
        ),
    ],
)
def test_validate_staging_fixture_config_rejects_invalid_inputs(field, value, match):
    with pytest.raises(lane.StagingLaneError, match=match):
        _valid_config(**{field: value})


def test_verify_ledger_delta_exact_formula_and_120s_boundary():
    # Exact boundary: active_sec == 120 passes.
    check = lane.verify_ledger_delta(
        Decimal("25.0000"),
        Decimal("24.5560"),
        active_sec=Decimal("120"),
        sandbox_rate_per_sec=Decimal("0.0002"),
        model_credits=Decimal("0.42"),
        tolerance_credits=Decimal("0.0001"),
    )
    assert check.passed is True
    assert Decimal(check.expected_delta) == Decimal("0.4440")
    assert Decimal(check.observed_delta) == Decimal("0.4440")

    # Below 120s must fail closed.
    with pytest.raises(lane.StagingLaneError, match="active_sec >= 120s"):
        lane.verify_ledger_delta(
            Decimal("25.00"),
            Decimal("24.55"),
            active_sec=Decimal("119.99"),
            sandbox_rate_per_sec=Decimal("0.0002"),
            model_credits=Decimal("0.42"),
        )

    # Mismatched ledger debit outside tolerance must fail.
    with pytest.raises(lane.StagingLaneError, match="Ledger delta mismatch"):
        lane.verify_ledger_delta(
            Decimal("25.00"),
            Decimal("24.00"),
            active_sec=Decimal("120"),
            sandbox_rate_per_sec=Decimal("0.0002"),
            model_credits=Decimal("0.42"),
            tolerance_credits=Decimal("0.01"),
        )


def test_verify_low_balance_refusal_checks_402_code_and_zero_debit():
    ok = lane.verify_low_balance_refusal(
        402,
        {"code": "out_of_credits", "detail": "Out of credits"},
        balance_before_credits=Decimal("0.00"),
        balance_after_credits=Decimal("0.00"),
    )
    assert ok.passed is True
    assert ok.status_code == 402
    assert ok.refusal_code == "out_of_credits"

    with pytest.raises(lane.StagingLaneError, match="Expected HTTP 402"):
        lane.verify_low_balance_refusal(
            200,
            {"status": "admitted"},
            balance_before_credits=Decimal("0.00"),
            balance_after_credits=Decimal("0.00"),
        )

    with pytest.raises(lane.StagingLaneError, match="Unexpected 402 refusal code"):
        lane.verify_low_balance_refusal(
            402,
            {"code": "unknown_reason"},
            balance_before_credits=Decimal("0.00"),
            balance_after_credits=Decimal("0.00"),
        )

    with pytest.raises(lane.StagingLaneError, match="must not debit credits"):
        lane.verify_low_balance_refusal(
            402,
            {"code": "managed_credits_exhausted"},
            balance_before_credits=Decimal("0.10"),
            balance_after_credits=Decimal("0.00"),
        )


def test_run_dry_run_lane_verifies_funded_delta_and_low_balance_402():
    cfg = _valid_config(sandbox_rate_per_sec=Decimal("0.0005"))
    clock = lane.FakeClock()
    ledger = lane.InMemoryCreditLedger()

    report = lane.run_dry_run_lane(
        cfg,
        clock=clock,
        ledger=ledger,
        active_sec=Decimal("130"),
        model_credits=Decimal("0.35"),
        funded_seed_credits=Decimal("20.00"),
        low_balance_seed_credits=Decimal("0.00"),
    )
    assert report.passed is True
    assert report.mode == "dry-run"
    assert report.gateway_host == "gateway.staging.example.test"
    # 130 * 0.0005 + 0.35 = 0.065 + 0.35 = 0.415
    assert Decimal(report.funded_check.expected_delta) == Decimal("0.4150")
    assert Decimal(report.funded_check.observed_delta) == Decimal("0.4150")
    assert report.low_balance_check.status_code == 402
    assert report.low_balance_check.refusal_code == "out_of_credits"
    assert ledger.balance("org-platform-1:funded") == Decimal("19.5850")
    assert ledger.balance("org-platform-1:low-balance") == Decimal("0.00")


def test_run_live_staging_lane_honors_harness_public_base_url_with_stub_http():
    @dataclass
    class _StubResponse:
        status: int
        payload: dict[str, object]

        def read(self) -> bytes:
            return json.dumps(self.payload).encode("utf-8")

    seen_calls: list[tuple[str, str, float]] = []

    def _stub_opener(req, timeout: float):
        seen_calls.append((req.full_url, req.get_header("X-api-key") or "", timeout))
        if req.get_header("X-api-key") == "low-key":
            return _StubResponse(402, {"code": "managed_credits_exhausted"})
        return _StubResponse(200, {"task_id": "sess-1"})

    cfg = _valid_config(
        harness_public_base_url="https://staging-rl.example.test/",
        sandbox_rate_per_sec=Decimal("0.001"),
    )
    report = lane.run_live_staging_lane(
        cfg,
        funded_api_key="funded-key",
        funded_secret_key="funded-secret",
        low_balance_api_key="low-key",
        low_balance_secret_key="low-secret",
        balance_before_credits=Decimal("10.000"),
        balance_after_credits=Decimal("9.460"),
        active_sec=Decimal("140"),
        model_credits=Decimal("0.400"),
        timeout=15.0,
        opener=_stub_opener,
    )
    assert report.passed is True
    assert report.mode == "live"
    assert seen_calls == [
        (
            "https://staging-rl.example.test/simulate/api/rl/v1/create_session",
            "funded-key",
            15.0,
        ),
        (
            "https://staging-rl.example.test/simulate/api/rl/v1/create_session",
            "low-key",
            15.0,
        ),
    ]
    assert Decimal(report.funded_check.expected_delta) == Decimal("0.540")
    assert report.low_balance_check.status_code == 402


def test_cli_dry_run_and_live_missing_env_fail_closed(capsys):
    rc = lane.main(["--dry-run"], env={})
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True
    assert out["mode"] == "dry-run"
    assert out["low_balance_check"]["status_code"] == 402

    rc_live = lane.main(["--mode", "live"], env={})
    assert rc_live == 2
    err = json.loads(capsys.readouterr().err)
    assert err["passed"] is False
    assert "RL_SANDBOX_RATE_PER_SEC" in err["error"]
