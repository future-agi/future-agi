"""Unit tests for the Cloud-mode RL billing staging fixture lane script."""

from __future__ import annotations

import importlib.util
import json
import sys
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
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


lane = _load_lane_module()


@dataclass
class _StubRawResponse:
    status: int
    body: bytes

    def read(self) -> bytes:
        return self.body


def _json_response(status: int, payload: dict[str, object]) -> _StubRawResponse:
    return _StubRawResponse(status=status, body=json.dumps(payload).encode("utf-8"))


def _sse_session_response(session_id: str) -> _StubRawResponse:
    body = f"event: task_id\ndata: {session_id}\n\nevent: end\ndata: \n\n".encode()
    return _StubRawResponse(status=200, body=body)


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


def _make_live_stub_opener(
    *,
    funded_balances_micros: list[int],
    low_balances_micros: list[int],
    session_id: str = "sess-live-1",
    create_responses: list[tuple[int, dict[str, object]]] | None = None,
    prompt_status: int = 200,
    low_create_status: int = 402,
    low_create_payload: dict[str, object] | None = None,
):
    """Build a deterministic HTTP opener simulating staging ledger + RL APIs."""
    funded_iter = iter(funded_balances_micros)
    low_iter = iter(low_balances_micros)
    default_create_responses: list[tuple[int, dict[str, object]]] = [
        (
            503,
            {
                "error": "session_starting",
                "message": "the session's sandbox is starting",
                "retryable": True,
            },
        ),
        (200, {"sid": session_id}),
    ]
    create_iter = iter(
        create_responses if create_responses is not None else default_create_responses
    )
    seen_calls: list[dict[str, object]] = []

    def _opener(req, timeout: float):
        api_key = req.get_header("X-api-key") or ""
        session_hdr = req.get_header("X-session-id") or ""
        url = req.full_url
        method = req.get_method()
        seen_calls.append(
            {
                "method": method,
                "url": url,
                "api_key": api_key,
                "session_id": session_hdr,
                "timeout": timeout,
            }
        )

        if url.endswith("/usage/ledger/v1/balance/"):
            if api_key in ("funded-key", "funded-ledger-key"):
                return _json_response(
                    200, {"balance_micros": next(funded_iter), "debt_micros": 0}
                )
            if api_key in ("low-key", "low-ledger-key"):
                return _json_response(
                    200, {"balance_micros": next(low_iter), "debt_micros": 0}
                )
            return _json_response(403, {"error": "forbidden"})

        if url.endswith("/simulate/api/rl/v1/create_session"):
            if api_key == "low-key":
                return _json_response(
                    low_create_status,
                    low_create_payload or {"error": "out_of_credits"},
                )
            return _sse_session_response(session_id)

        if url.endswith("/simulate/api/rl/v1/tasks"):
            return _json_response(
                200, {"tasks": ["train-task-0"], "env_name": "staging-rl-env"}
            )

        if url.endswith("/simulate/api/rl/v1/create"):
            status, payload = next(create_iter)
            return _json_response(status, payload)

        if url.endswith("/simulate/api/rl/v1/prompt"):
            return _json_response(prompt_status, {"prompt": "Start episode"})

        if url.endswith("/simulate/api/rl/v1/delete"):
            return _json_response(200, {"sid": session_id})

        if url.endswith("/simulate/api/rl/v1/delete_session"):
            return _json_response(200, {"sid": session_id})

        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    return _opener, seen_calls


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


def test_verify_ledger_delta_accepts_short_episode_and_enforces_positive_debit():
    # Episodes shorter than 120s are billable on dev (SANDBOX_FINAL_TICK_GRACE_SECONDS
    # is a shutdown grace cap, not a minimum episode runtime).
    short_check = lane.verify_ledger_delta(
        Decimal("25.0000"),
        Decimal("24.5770"),
        active_sec=Decimal("15"),
        sandbox_rate_per_sec=Decimal("0.0002"),
        model_credits=Decimal("0.42"),
        tolerance_credits=Decimal("0.0001"),
    )
    assert short_check.passed is True
    assert short_check.expected_delta is not None
    assert Decimal(short_check.expected_delta) == Decimal("0.4230")
    assert Decimal(short_check.observed_delta) == Decimal("0.4230")

    # Dynamic live mode (model_credits=None) passes when debit is positive and >= sandbox floor.
    dynamic_check = lane.verify_ledger_delta(
        Decimal("25.0000"),
        Decimal("24.8500"),
        active_sec=Decimal("20"),
        sandbox_rate_per_sec=Decimal("0.0002"),
        model_credits=None,
        tolerance_credits=Decimal("0.0001"),
    )
    assert dynamic_check.passed is True
    assert dynamic_check.expected_delta is None
    assert Decimal(dynamic_check.observed_delta) == Decimal("0.1500")

    # Non-positive active_sec must fail.
    with pytest.raises(lane.StagingLaneError, match="active_sec > 0s"):
        lane.verify_ledger_delta(
            Decimal("25.00"),
            Decimal("24.55"),
            active_sec=Decimal("0"),
            sandbox_rate_per_sec=Decimal("0.0002"),
            model_credits=Decimal("0.42"),
        )

    # Zero debit must always fail closed.
    with pytest.raises(lane.StagingLaneError, match="Expected positive credit debit"):
        lane.verify_ledger_delta(
            Decimal("25.00"),
            Decimal("25.00"),
            active_sec=Decimal("15"),
            sandbox_rate_per_sec=Decimal("0.0002"),
            model_credits=None,
        )

    # Mismatched ledger debit outside tolerance must fail.
    with pytest.raises(lane.StagingLaneError, match="Ledger delta mismatch"):
        lane.verify_ledger_delta(
            Decimal("25.00"),
            Decimal("24.00"),
            active_sec=Decimal("15"),
            sandbox_rate_per_sec=Decimal("0.0002"),
            model_credits=Decimal("0.42"),
            tolerance_credits=Decimal("0.01"),
        )


def test_verify_low_balance_refusal_checks_402_code_and_zero_debit():
    ok = lane.verify_low_balance_refusal(
        402,
        {"error": "out_of_credits", "detail": "Out of credits"},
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
        active_sec=Decimal("30"),
        model_credits=Decimal("0.35"),
        funded_seed_credits=Decimal("20.00"),
        low_balance_seed_credits=Decimal("0.00"),
    )
    assert report.passed is True
    assert report.mode == "dry-run"
    assert report.gateway_host == "gateway.staging.example.test"
    # 30 * 0.0005 + 0.35 = 0.015 + 0.35 = 0.365
    assert report.funded_check.expected_delta is not None
    assert Decimal(report.funded_check.expected_delta) == Decimal("0.3650")
    assert Decimal(report.funded_check.observed_delta) == Decimal("0.3650")
    assert report.low_balance_check.status_code == 402
    assert report.low_balance_check.refusal_code == "out_of_credits"
    assert ledger.balance("org-platform-1:funded") == Decimal("19.6350")
    assert ledger.balance("org-platform-1:low-balance") == Decimal("0.00")


def test_run_live_staging_lane_reads_balances_runs_episode_and_closes_session():
    now = {"t": 100.0}

    def _monotonic() -> float:
        return now["t"]

    def _sleep(seconds: float) -> None:
        now["t"] += seconds

    opener, seen_calls = _make_live_stub_opener(
        # Before: $25.00; 1st post-close poll still $25.00; 2nd poll settled to $24.85
        funded_balances_micros=[25_000_000, 25_000_000, 24_850_000],
        # Low-balance org before & after: $0.10 unchanged
        low_balances_micros=[100_000, 100_000],
        session_id="sess-live-42",
        create_responses=[
            (
                503,
                {
                    "error": "session_starting",
                    "message": "the session's sandbox is starting",
                    "retryable": True,
                },
            ),
            (200, {"sid": "sess-live-42"}),
        ],
    )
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
        timeout=15.0,
        boot_timeout=30.0,
        settle_timeout=30.0,
        poll_interval=2.0,
        opener=opener,
        monotonic=_monotonic,
        sleep=_sleep,
    )
    assert report.passed is True
    assert report.mode == "live"
    assert report.funded_check.session_id == "sess-live-42"
    assert report.funded_check.session_closed is True
    assert Decimal(report.funded_check.balance_before) == Decimal("25")
    assert Decimal(report.funded_check.balance_after) == Decimal("24.85")
    assert Decimal(report.funded_check.observed_delta) == Decimal("0.15")
    assert report.low_balance_check.status_code == 402
    assert report.low_balance_check.refusal_code == "out_of_credits"
    assert Decimal(report.low_balance_check.balance_before) == Decimal("0.1")
    assert Decimal(report.low_balance_check.balance_after) == Decimal("0.1")

    urls = [call["url"] for call in seen_calls]
    assert urls == [
        "https://staging-rl.example.test/usage/ledger/v1/balance/",
        "https://staging-rl.example.test/simulate/api/rl/v1/create_session",
        "https://staging-rl.example.test/simulate/api/rl/v1/tasks",
        "https://staging-rl.example.test/simulate/api/rl/v1/create",
        "https://staging-rl.example.test/simulate/api/rl/v1/create",
        "https://staging-rl.example.test/simulate/api/rl/v1/prompt",
        "https://staging-rl.example.test/simulate/api/rl/v1/delete",
        "https://staging-rl.example.test/simulate/api/rl/v1/delete_session",
        "https://staging-rl.example.test/usage/ledger/v1/balance/",
        "https://staging-rl.example.test/usage/ledger/v1/balance/",
        "https://staging-rl.example.test/usage/ledger/v1/balance/",
        "https://staging-rl.example.test/simulate/api/rl/v1/create_session",
        "https://staging-rl.example.test/usage/ledger/v1/balance/",
    ]
    # Verify X-Session-ID was forwarded to episode endpoints and delete_session.
    for call in seen_calls[2:8]:
        assert call["session_id"] == "sess-live-42"


def test_run_live_staging_lane_closes_session_in_finally_on_episode_failure():
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000],
        low_balances_micros=[],
        session_id="sess-cleanup-99",
        create_responses=[(200, {"sid": "sess-live-1"})],
        prompt_status=500,
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")

    with pytest.raises(
        lane.StagingLaneError, match="episode /prompt failed with HTTP 500"
    ):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            opener=opener,
            monotonic=lambda: 10.0,
            sleep=lambda _: None,
        )

    close_calls = [
        call
        for call in seen_calls
        if str(call["url"]).endswith("/simulate/api/rl/v1/delete_session")
    ]
    assert len(close_calls) == 1
    assert close_calls[0]["session_id"] == "sess-cleanup-99"


def test_run_live_staging_lane_fails_when_funded_balance_is_not_debited():
    now = {"t": 0.0}

    def _monotonic() -> float:
        return now["t"]

    def _sleep(seconds: float) -> None:
        now["t"] += seconds

    opener, _seen_calls = _make_live_stub_opener(
        # Balance never drops across initial + settlement polls.
        funded_balances_micros=[25_000_000, 25_000_000, 25_000_000],
        low_balances_micros=[],
        create_responses=[(200, {"sid": "sess-live-1"})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")

    with pytest.raises(lane.StagingLaneError, match="Expected positive credit debit"):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            settle_timeout=2.0,
            poll_interval=2.0,
            opener=opener,
            monotonic=_monotonic,
            sleep=_sleep,
        )


def test_run_live_staging_lane_fails_when_low_balance_org_is_debited():
    opener, _seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 24_900_000],
        # Low-balance org loses $0.05 despite HTTP 402 refusal -> must fail!
        low_balances_micros=[100_000, 50_000],
        create_responses=[(200, {"sid": "sess-live-1"})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")

    with pytest.raises(lane.StagingLaneError, match="must not debit credits"):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            opener=opener,
            monotonic=lambda: 50.0,
            sleep=lambda _: None,
        )


def test_cli_step4_live_invocation_exits_zero_without_manual_balance_flags(
    monkeypatch, capsys
):
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 24_750_000],
        low_balances_micros=[0, 0],
        session_id="sess-cli-step4",
    )
    monkeypatch.setattr(lane.urllib_request, "urlopen", opener)
    monkeypatch.setattr(lane.time, "sleep", lambda _: None)

    step4_env = {
        "CLOUD_DEPLOYMENT": "DEV",
        "HARNESS_PUBLIC_BASE_URL": "https://staging-platform.example.test",
        "ALK_HOSTED_AGENTCC_BASE_URL": "https://gateway.staging.example.test",
        "AGENTCC_GATEWAY_INTERNAL_URL": "https://gateway.staging.example.test",
        "RL_PLATFORM_ORG_ID": "org-platform-1",
        "RL_ENV_NAME": "staging-rl-env",
        "FI_RL_API_KEY": "funded-key",
        "FI_RL_SECRET_KEY": "funded-secret",
        "FI_RL_LOW_BALANCE_API_KEY": "low-key",
        "FI_RL_LOW_BALANCE_SECRET_KEY": "low-secret",
        "RL_SANDBOX_RATE_PER_SEC": "0.0002",
    }

    # Exact documented Step 4 CLI invocation (no --balance-before / --balance-after).
    rc = lane.main(["--mode", "live"], env=step4_env)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True
    assert out["mode"] == "live"
    assert out["funded_check"]["session_id"] == "sess-cli-step4"
    assert out["funded_check"]["session_closed"] is True
    assert Decimal(out["funded_check"]["observed_delta"]) == Decimal("0.25")
    assert out["low_balance_check"]["status_code"] == 402
    assert any(
        str(call["url"]).endswith("/simulate/api/rl/v1/delete_session")
        for call in seen_calls
    )


def test_run_live_staging_lane_supports_separate_ledger_keys_and_surfaces_403():
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 24_800_000],
        low_balances_micros=[0, 0],
        create_responses=[(200, {"sid": "sess-live-1"})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")

    report = lane.run_live_staging_lane(
        cfg,
        funded_api_key="funded-key",
        funded_secret_key="funded-secret",
        low_balance_api_key="low-key",
        low_balance_secret_key="low-secret",
        funded_ledger_api_key="funded-ledger-key",
        funded_ledger_secret_key="funded-ledger-secret",
        low_balance_ledger_api_key="low-ledger-key",
        low_balance_ledger_secret_key="low-ledger-secret",
        opener=opener,
        monotonic=lambda: 20.0,
        sleep=lambda _: None,
    )
    assert report.passed is True
    balance_keys = [
        call["api_key"]
        for call in seen_calls
        if str(call["url"]).endswith("/usage/ledger/v1/balance/")
    ]
    assert balance_keys == [
        "funded-ledger-key",
        "funded-ledger-key",
        "low-ledger-key",
        "low-ledger-key",
    ]

    # Unprivileged/scoped key hitting /usage/ledger/v1/balance/ surfaces clear guidance.
    bad_opener, _ = _make_live_stub_opener(
        funded_balances_micros=[], low_balances_micros=[]
    )
    with pytest.raises(lane.StagingLaneError, match="organization Admin API key"):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="scoped-rl-trainer-key",
            funded_secret_key="secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            opener=bad_opener,
            monotonic=lambda: 20.0,
            sleep=lambda _: None,
        )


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


def test_run_live_staging_lane_fails_immediately_on_non_starting_503():
    sleep_calls: list[float] = []
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000],
        low_balances_micros=[],
        session_id="sess-503-err",
        create_responses=[(503, {"error": "backend_unavailable", "retryable": False})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")

    with pytest.raises(
        lane.StagingLaneError, match="episode /create failed with HTTP 503"
    ):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            boot_timeout=30.0,
            poll_interval=2.0,
            opener=opener,
            monotonic=lambda: 10.0,
            sleep=sleep_calls.append,
        )

    assert sleep_calls == []
    create_calls = [
        call
        for call in seen_calls
        if str(call["url"]).endswith("/simulate/api/rl/v1/create")
    ]
    assert len(create_calls) == 1
    close_calls = [
        call
        for call in seen_calls
        if str(call["url"]).endswith("/simulate/api/rl/v1/delete_session")
    ]
    assert len(close_calls) == 1
    assert close_calls[0]["session_id"] == "sess-503-err"


@pytest.mark.parametrize("deployment", ["US", "EU"])
def test_run_live_staging_lane_refuses_non_dev_cloud_deployment(deployment, capsys):
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 24_900_000],
        low_balances_micros=[0, 0],
    )
    cfg = _valid_config(
        cloud_deployment=deployment,
        harness_public_base_url="https://staging-rl.example.test",
    )

    with pytest.raises(lane.StagingLaneError, match="CLOUD_DEPLOYMENT=DEV"):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            opener=opener,
            monotonic=lambda: 10.0,
            sleep=lambda _: None,
        )
    assert seen_calls == []

    rc = lane.main(
        ["--mode", "live"],
        env={
            "CLOUD_DEPLOYMENT": deployment,
            "HARNESS_PUBLIC_BASE_URL": "https://staging-rl.example.test",
            "ALK_HOSTED_AGENTCC_BASE_URL": "https://gateway.staging.example.test",
            "AGENTCC_GATEWAY_INTERNAL_URL": "https://gateway.staging.example.test",
            "RL_PLATFORM_ORG_ID": "org-platform-1",
            "RL_ENV_NAME": "staging-rl-env",
            "FI_RL_API_KEY": "funded-key",
            "FI_RL_SECRET_KEY": "funded-secret",
            "FI_RL_LOW_BALANCE_API_KEY": "low-key",
            "FI_RL_LOW_BALANCE_SECRET_KEY": "low-secret",
            "RL_SANDBOX_RATE_PER_SEC": "0.0002",
        },
    )
    assert rc == 2
    err = json.loads(capsys.readouterr().err)
    assert err["passed"] is False
    assert "CLOUD_DEPLOYMENT=DEV" in err["error"]
