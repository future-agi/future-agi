"""Unit tests for the Cloud-mode RL billing staging fixture lane script."""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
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


def _sse_call_response(answer: dict[str, object]) -> _StubRawResponse:
    raw = json.dumps(answer)
    half = max(1, len(raw) // 2)
    body = (
        f"event: chunk\ndata: {raw[:half]}\n\nevent: end\ndata: {raw[half:]}\n\n"
    ).encode()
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


def _default_settled_entries(
    *,
    sandbox_micros: int = 50_000,
    model_micros: int = 100_000,
) -> list[dict[str, object]]:
    """Build ledger entries matching `ee/usage/services/ledger_reads.py::entry_json`."""
    return [
        {
            "id": "entry-sandbox-1",
            "kind": "usage_debit",
            "amount_micros": -sandbox_micros,
            "occurred_at": "2026-12-19T12:00:10Z",
            "created_at": "2026-12-19T12:00:10Z",
            "product": "simulate",
            "dimension": "sandbox_vcpu_seconds",
            "quantity": "10",
            "unit": "vcpu_seconds",
            "funding": "prepaid_only",
            "period": "2026-12",
            "late_of_period": None,
        },
        {
            "id": "entry-model-1",
            "kind": "spend",
            "amount_micros": -model_micros,
            "occurred_at": "2026-12-19T12:02:05Z",
            "created_at": "2026-12-19T12:02:05Z",
            "product": "gateway",
            "dimension": "managed_spend",
            "quantity": str(model_micros),
            "unit": "usd_micros",
            "funding": "prepaid_only",
            "period": "2026-12",
            "late_of_period": None,
        },
    ]


def _make_live_stub_opener(
    *,
    funded_balances_micros: list[int],
    low_balances_micros: list[int],
    funded_entry_pages: list[dict[str, object]] | None = None,
    session_id: str = "sess-live-1",
    create_responses: list[tuple[int, dict[str, object]]] | None = None,
    prompt_status: int = 200,
    call_responses: list[_StubRawResponse] | None = None,
    low_create_status: int = 402,
    low_create_payload: dict[str, object] | None = None,
    funded_billing_path: str | None = "ledger",
    funded_cutover_at: str | None = "2026-01-01T00:00:00Z",
):
    """Build a deterministic HTTP opener simulating staging ledger + RL APIs."""
    funded_iter = iter(funded_balances_micros)
    low_iter = iter(low_balances_micros)
    default_entries = _default_settled_entries()
    entry_pages = (
        funded_entry_pages
        if funded_entry_pages is not None
        else [{"entries": default_entries, "next_cursor": None}]
    )
    entry_iter = iter(entry_pages)
    last_entry_page = (
        entry_pages[-1] if entry_pages else {"entries": [], "next_cursor": None}
    )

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
    default_call_responses: list[_StubRawResponse] = [
        _sse_call_response(
            {"ok": True, "output": {"finished": False, "blocks": [{"text": "reply"}]}}
        ),
        _sse_call_response({"ok": True, "output": {"finished": True, "reward": 1.0}}),
    ]
    call_iter = iter(
        call_responses if call_responses is not None else default_call_responses
    )
    seen_calls: list[dict[str, object]] = []

    def _opener(req, timeout: float):
        api_key = req.get_header("X-api-key") or ""
        session_hdr = req.get_header("X-session-id") or ""
        url = req.full_url
        method = req.get_method()
        raw_data = req.data.decode("utf-8") if isinstance(req.data, bytes) else None
        seen_calls.append(
            {
                "method": method,
                "url": url,
                "api_key": api_key,
                "session_id": session_hdr,
                "timeout": timeout,
                "body": json.loads(raw_data) if raw_data else None,
            }
        )

        if url.endswith("/usage/ledger/v1/balance/"):
            if api_key in ("funded-key", "funded-ledger-key"):
                payload: dict[str, object] = {
                    "balance_micros": next(funded_iter),
                    "debt_micros": 0,
                }
                if funded_billing_path is not None:
                    payload["billing_path"] = funded_billing_path
                payload["cutover_at"] = funded_cutover_at
                return _json_response(200, payload)
            if api_key in ("low-key", "low-ledger-key"):
                return _json_response(
                    200, {"balance_micros": next(low_iter), "debt_micros": 0}
                )
            return _json_response(403, {"error": "forbidden"})

        if "/usage/ledger/v1/entries/" in url:
            if api_key not in ("funded-key", "funded-ledger-key"):
                return _json_response(403, {"error": "forbidden"})
            page = next(entry_iter, last_entry_page)
            return _json_response(200, page)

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

        if url.endswith("/simulate/api/rl/v1/call"):
            return next(call_iter)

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
    assert lane.DEFAULT_SETTLE_TIMEOUT_SECONDS >= 240.0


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

    with pytest.raises(lane.StagingLaneError, match="active_sec > 0s"):
        lane.verify_ledger_delta(
            Decimal("25.00"),
            Decimal("24.55"),
            active_sec=Decimal("0"),
            sandbox_rate_per_sec=Decimal("0.0002"),
            model_credits=Decimal("0.42"),
        )

    with pytest.raises(lane.StagingLaneError, match="Expected positive credit debit"):
        lane.verify_ledger_delta(
            Decimal("25.00"),
            Decimal("25.00"),
            active_sec=Decimal("15"),
            sandbox_rate_per_sec=Decimal("0.0002"),
            model_credits=None,
        )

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
    assert report.funded_check.expected_delta is not None
    assert Decimal(report.funded_check.expected_delta) == Decimal("0.3650")
    assert Decimal(report.funded_check.observed_delta) == Decimal("0.3650")
    assert report.low_balance_check.status_code == 402
    assert report.low_balance_check.refusal_code == "out_of_credits"
    assert ledger.balance("org-platform-1:funded") == Decimal("19.6350")
    assert ledger.balance("org-platform-1:low-balance") == Decimal("0.00")


def test_run_live_staging_lane_executes_call_steps_waits_past_first_drop_and_derives_entries():
    now = {"t": 100.0}

    def _monotonic() -> float:
        return now["t"]

    def _sleep(seconds: float) -> None:
        now["t"] += seconds

    sandbox_only_entry = {
        "id": "entry-sandbox-1",
        "kind": "usage_debit",
        "amount_micros": -50_000,
        "occurred_at": "2026-12-19T12:00:10Z",
        "created_at": "2026-12-19T12:00:10Z",
        "product": "simulate",
        "dimension": "sandbox_vcpu_seconds",
        "quantity": "10",
        "unit": "vcpu_seconds",
        "funding": "prepaid_only",
        "period": "2026-12",
        "late_of_period": None,
    }
    model_entry = {
        "id": "entry-model-1",
        "kind": "spend",
        "amount_micros": -100_000,
        "occurred_at": "2026-12-19T12:02:05Z",
        "created_at": "2026-12-19T12:02:05Z",
        "product": "gateway",
        "dimension": "managed_spend",
        "quantity": "100000",
        "unit": "usd_micros",
        "funding": "prepaid_only",
        "period": "2026-12",
        "late_of_period": None,
    }

    # Poll 1 (t=102): neither settled ($25.00)
    # Poll 2 (t=162): sandbox delete billing dropped balance to $24.95, model not yet settled -> MUST KEEP POLLING!
    # Poll 3 (t=222, >120s): model-usage settlement landed -> $24.85 matches $0.05 + $0.10 = $0.15!
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 25_000_000, 24_950_000, 24_850_000],
        funded_entry_pages=[
            {"entries": [], "next_cursor": None},
            {"entries": [sandbox_only_entry], "next_cursor": None},
            {"entries": [sandbox_only_entry, model_entry], "next_cursor": None},
        ],
        low_balances_micros=[100_000, 100_000],
        session_id="sess-live-42",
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
        settle_timeout=300.0,
        poll_interval=60.0,
        opener=opener,
        monotonic=_monotonic,
        sleep=_sleep,
        utc_now=lambda: datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC),
    )
    assert report.passed is True
    assert report.mode == "live"
    assert report.funded_check.session_id == "sess-live-42"
    assert report.funded_check.session_closed is True
    assert report.funded_check.call_steps_executed == 2
    assert report.funded_check.episode_finished is True
    assert report.funded_check.ledger_entry_count == 2
    assert Decimal(report.funded_check.sandbox_entry_credits) == Decimal("0.05")
    assert Decimal(report.funded_check.model_entry_credits) == Decimal("0.1")
    assert Decimal(report.funded_check.expected_delta) == Decimal("0.15")
    assert Decimal(report.funded_check.observed_delta) == Decimal("0.15")
    assert report.low_balance_check.status_code == 402
    assert report.low_balance_check.refusal_code == "out_of_credits"
    assert Decimal(report.low_balance_check.balance_before) == Decimal("0.1")
    assert Decimal(report.low_balance_check.balance_after) == Decimal("0.1")

    call_requests = [
        c for c in seen_calls if str(c["url"]).endswith("/simulate/api/rl/v1/call")
    ]
    assert len(call_requests) == 2
    assert call_requests[0]["body"]["name"] == "say"
    assert call_requests[1]["body"]["name"] == "end_conversation"
    assert all(c["session_id"] == "sess-live-42" for c in call_requests)

    entry_requests = [
        c for c in seen_calls if "/usage/ledger/v1/entries/" in str(c["url"])
    ]
    assert len(entry_requests) == 3
    assert "from=2026-12-19T12%3A00%3A00Z" in str(entry_requests[0]["url"])


def test_run_live_staging_lane_handles_240s_retry_settlement_window():
    now = {"t": 0.0}

    def _monotonic() -> float:
        return now["t"]

    def _sleep(seconds: float) -> None:
        now["t"] += seconds

    sandbox_only = [
        {
            "id": "entry-sb-240",
            "kind": "usage_debit",
            "amount_micros": -40_000,
            "occurred_at": "2026-12-19T12:00:10Z",
            "created_at": "2026-12-19T12:00:10Z",
            "product": "simulate",
            "dimension": "sandbox_ram_gib_seconds",
            "quantity": "8",
            "unit": "gib_seconds",
            "funding": "prepaid_only",
            "period": "2026-12",
            "late_of_period": None,
        }
    ]
    both_entries = [
        *sandbox_only,
        {
            "id": "entry-model-240",
            "kind": "spend",
            "amount_micros": -210_000,
            "occurred_at": "2026-12-19T12:04:00Z",
            "created_at": "2026-12-19T12:04:00Z",
            "product": "gateway",
            "dimension": "managed_spend",
            "quantity": "210000",
            "unit": "usd_micros",
            "funding": "prepaid_only",
            "period": "2026-12",
            "late_of_period": None,
        },
    ]

    # Sandbox lands immediately; model settlement arrives on the 240s retry poll.
    opener, _ = _make_live_stub_opener(
        funded_balances_micros=[
            25_000_000,
            24_960_000,  # t=0
            24_960_000,  # t=120
            24_750_000,  # t=240 (attempt 2 retry settled!)
        ],
        funded_entry_pages=[
            {"entries": sandbox_only, "next_cursor": None},
            {"entries": sandbox_only, "next_cursor": None},
            {"entries": both_entries, "next_cursor": None},
        ],
        low_balances_micros=[0, 0],
        session_id="sess-240",
        create_responses=[(200, {"sid": "sess-240"})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")
    report = lane.run_live_staging_lane(
        cfg,
        funded_api_key="funded-key",
        funded_secret_key="funded-secret",
        low_balance_api_key="low-key",
        low_balance_secret_key="low-secret",
        poll_interval=120.0,
        opener=opener,
        monotonic=_monotonic,
        sleep=_sleep,
    )
    assert report.passed is True
    assert now["t"] == 240.0
    assert Decimal(report.funded_check.observed_delta) == Decimal("0.25")
    assert Decimal(report.funded_check.expected_delta) == Decimal("0.25")


def test_run_live_staging_lane_fails_if_only_sandbox_settles_when_entries_required():
    now = {"t": 0.0}

    def _monotonic() -> float:
        return now["t"]

    def _sleep(seconds: float) -> None:
        now["t"] += seconds

    sandbox_only = [
        {
            "id": "entry-sb-only",
            "kind": "usage_debit",
            "amount_micros": -50_000,
            "occurred_at": "2026-12-19T12:00:10Z",
            "created_at": "2026-12-19T12:00:10Z",
            "product": "simulate",
            "dimension": "sandbox_vcpu_seconds",
            "quantity": "10",
            "unit": "vcpu_seconds",
            "funding": "prepaid_only",
            "period": "2026-12",
            "late_of_period": None,
        }
    ]
    opener, _ = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 24_950_000, 24_950_000],
        funded_entry_pages=[
            {"entries": sandbox_only, "next_cursor": None},
            {"entries": sandbox_only, "next_cursor": None},
        ],
        low_balances_micros=[],
        session_id="sess-no-model",
        create_responses=[(200, {"sid": "sess-no-model"})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")
    with pytest.raises(
        lane.StagingLaneError,
        match="Model/episode usage settlement entry did not land",
    ):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            require_ledger_entries=True,
            settle_timeout=10.0,
            poll_interval=10.0,
            opener=opener,
            monotonic=_monotonic,
            sleep=_sleep,
        )


def test_run_live_staging_lane_falls_back_to_balance_drop_when_entries_absent_on_dev():
    # On dev, sandbox/episode UsageEvents are not converted into /entries/ rows
    # (only gateway managed_spend emits kind="spend", or entries may be empty).
    gateway_only_entries = [
        {
            "id": "entry-gw-only",
            "kind": "spend",
            "amount_micros": -120_000,
            "occurred_at": "2026-12-19T12:02:05Z",
            "created_at": "2026-12-19T12:02:05Z",
            "product": "gateway",
            "dimension": "managed_spend",
            "quantity": "120000",
            "unit": "usd_micros",
            "funding": "prepaid_only",
            "period": "2026-12",
            "late_of_period": None,
        }
    ]
    for pages, expected_count in (
        ([{"entries": [], "next_cursor": None}], 0),
        ([{"entries": gateway_only_entries, "next_cursor": None}], 1),
    ):
        opener, _ = _make_live_stub_opener(
            funded_balances_micros=[25_000_000, 24_880_000],
            funded_entry_pages=pages,
            low_balances_micros=[0, 0],
            session_id="sess-dev-fallback",
            create_responses=[(200, {"sid": "sess-dev-fallback"})],
        )
        cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")
        report = lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            opener=opener,
            monotonic=lambda: 10.0,
            sleep=lambda _: None,
        )
        assert report.passed is True
        assert report.funded_check.ledger_entry_count == expected_count
        assert Decimal(report.funded_check.observed_delta) == Decimal("0.12")
        assert report.funded_check.expected_delta is None

    # With require_ledger_entries=True, missing sandbox rows still fail closed.
    strict_opener, _ = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 24_880_000],
        funded_entry_pages=[{"entries": gateway_only_entries, "next_cursor": None}],
        low_balances_micros=[],
        session_id="sess-dev-strict",
        create_responses=[(200, {"sid": "sess-dev-strict"})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")
    with pytest.raises(
        lane.StagingLaneError,
        match="Sandbox delete billing entry did not settle",
    ):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            require_ledger_entries=True,
            settle_timeout=0.0,
            opener=strict_opener,
            monotonic=lambda: 10.0,
            sleep=lambda _: None,
        )


def test_run_live_staging_lane_caps_call_steps_and_stops_when_finished():
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 24_850_000],
        low_balances_micros=[0, 0],
        session_id="sess-cap",
        create_responses=[(200, {"sid": "sess-cap"})],
        call_responses=[
            _json_response(200, {"ok": True, "output": {"finished": False}}),
            _json_response(200, {"ok": True, "output": {"finished": True}}),
            _json_response(200, {"ok": True, "output": {"finished": True}}),
        ],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")
    three_steps = [
        {"name": "say", "input": {"message": "turn 1"}},
        {"name": "say", "input": {"message": "turn 2"}},
        {"name": "end_conversation", "input": {}},
    ]
    report = lane.run_live_staging_lane(
        cfg,
        funded_api_key="funded-key",
        funded_secret_key="funded-secret",
        low_balance_api_key="low-key",
        low_balance_secret_key="low-secret",
        call_steps=three_steps,
        max_call_steps=3,
        opener=opener,
        monotonic=lambda: 10.0,
        sleep=lambda _: None,
    )
    assert report.funded_check.call_steps_executed == 2
    assert report.funded_check.episode_finished is True
    call_reqs = [
        c for c in seen_calls if str(c["url"]).endswith("/simulate/api/rl/v1/call")
    ]
    assert len(call_reqs) == 2

    # Invalid max_call_steps > MAX_CALL_STEPS_CAP fails closed before any HTTP call.
    bad_opener, bad_calls = _make_live_stub_opener(
        funded_balances_micros=[], low_balances_micros=[]
    )
    with pytest.raises(lane.StagingLaneError, match="max_call_steps must be between"):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            max_call_steps=lane.MAX_CALL_STEPS_CAP + 1,
            opener=bad_opener,
        )
    assert bad_calls == []


def test_read_session_ledger_entries_paginates_and_classifies_usage_debit_and_spend():
    pages = [
        {
            "entries": [
                {
                    "id": "grant-1",
                    "kind": "grant",
                    "amount_micros": 25_000_000,
                    "occurred_at": "2026-12-19T12:00:00Z",
                    "created_at": "2026-12-19T12:00:00Z",
                    "product": None,
                    "dimension": None,
                    "quantity": None,
                    "unit": None,
                    "funding": "prepaid_only",
                    "period": "2026-12",
                    "late_of_period": None,
                },
                {
                    "id": "sb-vcpu",
                    "kind": "usage_debit",
                    "amount_micros": -30_000,
                    "occurred_at": "2026-12-19T12:00:10Z",
                    "created_at": "2026-12-19T12:00:10Z",
                    "product": "simulate",
                    "dimension": "sandbox_vcpu_seconds",
                    "quantity": "6",
                    "unit": "vcpu_seconds",
                    "funding": "prepaid_only",
                    "period": "2026-12",
                    "late_of_period": None,
                },
            ],
            "next_cursor": "cursor-page-2",
        },
        {
            "entries": [
                {
                    "id": "sb-ram",
                    "kind": "usage_debit",
                    "amount_micros": -20_000,
                    "occurred_at": "2026-12-19T12:00:11Z",
                    "created_at": "2026-12-19T12:00:11Z",
                    "product": "simulate",
                    "dimension": "sandbox_ram_gib_seconds",
                    "quantity": "4",
                    "unit": "gib_seconds",
                    "funding": "prepaid_only",
                    "period": "2026-12",
                    "late_of_period": None,
                },
                {
                    "id": "gw-spend",
                    "kind": "spend",
                    "amount_micros": -125_000,
                    "occurred_at": "2026-12-19T12:02:05Z",
                    "created_at": "2026-12-19T12:02:05Z",
                    "product": "gateway",
                    "dimension": "managed_spend",
                    "quantity": "125000",
                    "unit": "usd_micros",
                    "funding": "prepaid_only",
                    "period": "2026-12",
                    "late_of_period": None,
                },
            ],
            "next_cursor": None,
        },
    ]
    opener, seen = _make_live_stub_opener(
        funded_balances_micros=[],
        low_balances_micros=[],
        funded_entry_pages=pages,
        session_id="sid-target",
    )
    charges = lane.read_session_ledger_entries(
        "https://staging-rl.example.test",
        api_key="funded-ledger-key",
        secret_key="secret",
        session_id="sid-target",
        since=datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC),
        opener=opener,
    )
    assert charges.entry_count == 3
    assert charges.sandbox_entry_count == 2
    assert charges.model_entry_count == 1
    assert charges.sandbox_credits == Decimal("0.05")
    assert charges.model_credits == Decimal("0.125")
    assert charges.total_credits == Decimal("0.175")
    assert len(seen) == 2
    assert "cursor=cursor-page-2" in str(seen[1]["url"])


def test_run_live_staging_lane_fails_on_balance_vs_ledger_entries_mismatch():
    opener, _ = _make_live_stub_opener(
        # Balance dropped by $0.50, but ledger entries sum to $0.15 -> mismatch!
        funded_balances_micros=[25_000_000, 24_500_000],
        funded_entry_pages=[
            {"entries": _default_settled_entries(), "next_cursor": None}
        ],
        low_balances_micros=[],
        session_id="sess-mismatch",
        create_responses=[(200, {"sid": "sess-mismatch"})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")
    with pytest.raises(
        lane.StagingLaneError,
        match="Ledger delta mismatch against /usage/ledger/v1/entries/",
    ):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            settle_timeout=0.0,
            opener=opener,
            monotonic=lambda: 10.0,
            sleep=lambda _: None,
        )


def test_run_live_staging_lane_closes_session_in_finally_on_call_failure():
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000],
        low_balances_micros=[],
        session_id="sess-call-err",
        create_responses=[(200, {"sid": "sess-call-err"})],
        call_responses=[_json_response(502, {"error": "sandbox_relay_failed"})],
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")

    with pytest.raises(
        lane.StagingLaneError, match="episode /call step 1 failed with HTTP 502"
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
    assert close_calls[0]["session_id"] == "sess-call-err"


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
        funded_balances_micros=[25_000_000, 25_000_000, 25_000_000],
        funded_entry_pages=[{"entries": [], "next_cursor": None}],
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
        funded_balances_micros=[25_000_000, 24_850_000],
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
        funded_entry_pages=[
            {
                "entries": _default_settled_entries(
                    sandbox_micros=50_000, model_micros=200_000
                ),
                "next_cursor": None,
            }
        ],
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

    rc = lane.main(["--mode", "live"], env=step4_env)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True
    assert out["mode"] == "live"
    assert out["funded_check"]["session_id"] == "sess-cli-step4"
    assert out["funded_check"]["session_closed"] is True
    assert out["funded_check"]["call_steps_executed"] == 2
    assert out["funded_check"]["episode_finished"] is True
    assert Decimal(out["funded_check"]["observed_delta"]) == Decimal("0.25")
    assert Decimal(out["funded_check"]["expected_delta"]) == Decimal("0.25")
    assert out["low_balance_check"]["status_code"] == 402
    assert any(
        str(call["url"]).endswith("/simulate/api/rl/v1/call") for call in seen_calls
    )
    assert any("/usage/ledger/v1/entries/" in str(call["url"]) for call in seen_calls)
    assert any(
        str(call["url"]).endswith("/simulate/api/rl/v1/delete_session")
        for call in seen_calls
    )


def test_run_live_staging_lane_supports_separate_ledger_keys_and_surfaces_403():
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000, 24_850_000],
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
    entries_keys = [
        call["api_key"]
        for call in seen_calls
        if "/usage/ledger/v1/entries/" in str(call["url"])
    ]
    assert entries_keys == ["funded-ledger-key"]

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
        funded_balances_micros=[25_000_000, 24_850_000],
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


@pytest.mark.parametrize(
    ("billing_path", "cutover_at", "expected_match"),
    [
        ("legacy", None, r"billing_path=.legacy..*never double-billed"),
        (None, None, r"billing_path=.<unset>..*never double-billed"),
        ("ledger", None, r"cutover_at=null.*pre-cutover"),
        (
            "ledger",
            "2027-01-01T00:00:00Z",
            r"cutover_at=2027-01-01T00:00:00Z.*pre-cutover",
        ),
    ],
)
def test_run_live_staging_lane_require_ledger_entries_fails_fast_on_legacy_or_pre_cutover_org(
    billing_path, cutover_at, expected_match
):
    opener, seen_calls = _make_live_stub_opener(
        funded_balances_micros=[25_000_000],
        low_balances_micros=[],
        funded_billing_path=billing_path,
        funded_cutover_at=cutover_at,
    )
    cfg = _valid_config(harness_public_base_url="https://staging-rl.example.test")

    with pytest.raises(lane.StagingLaneError, match=expected_match):
        lane.run_live_staging_lane(
            cfg,
            funded_api_key="funded-key",
            funded_secret_key="funded-secret",
            low_balance_api_key="low-key",
            low_balance_secret_key="low-secret",
            require_ledger_entries=True,
            opener=opener,
            monotonic=lambda: 10.0,
            sleep=lambda _: None,
            utc_now=lambda: datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC),
        )

    # Must fail fast on the initial balance read before creating any RL session.
    assert len(seen_calls) == 1
    assert str(seen_calls[0]["url"]).endswith("/usage/ledger/v1/balance/")


def test_dry_run_and_fixture_doc_configure_ledger_path_org_with_past_cutover():
    cfg = _valid_config()
    report = lane.run_dry_run_lane(cfg)
    assert report.passed is True
    assert report.funded_check.billing_path == "ledger"
    assert report.funded_check.cutover_at is not None

    doc_path = (
        Path(__file__).resolve().parents[3] / "docs" / "rl-billing-staging-fixture.md"
    )
    doc_text = doc_path.read_text(encoding="utf-8")
    assert 'funded_account.billing_path = "ledger"' in doc_text
    assert "funded_account.cutover_at = cutover_at" in doc_text
    assert "--require-ledger-entries" in doc_text
