#!/usr/bin/env python3
"""RL billing Cloud-mode staging fixture verification lane.

Verifies Cloud-mode RL billing settlement and low-balance HTTP `402` admission
refusals against a staging deployment.

- Default execution (`--dry-run`) uses a deterministic fake clock and an
  in-memory credit ledger that debits the expected amount and checks it. It
  makes zero network calls ($0 LLM API spend) and verifies only this script's
  own fixture config validation, refusal-path handling, and delta arithmetic.
- Live staging execution (`--mode live`) reads real organization balances and
  billing cutover metadata (`billing_path`, `cutover_at`) from
  `GET /usage/ledger/v1/balance/`, opens a funded RL session, runs one real
  train-split episode (`create_session` -> `tasks` -> `create` -> `prompt` ->
  bounded `call` steps -> `delete` -> `delete_session` in `try/finally`), polls
  `GET /usage/ledger/v1/balance/` and `GET /usage/ledger/v1/entries/` across
  the delayed settlement window (120s / 240s retry), reconciles observed
  balance drawdown against rated `usage_debit` / gateway `spend` ledger entries
  when present (or falls back to the balance-drop check unless
  `--require-ledger-entries` is passed), and verifies HTTP `402` with
  unchanged real ledger balance on the low-balance org.
  Per `futureagi/simulate/services/rl_ledger.py`, `usage_debit` ledger rows are
  written ONLY for ledger-path organizations (`billing_path == "ledger"` with
  `cutover_at <= occurred_at`); legacy and pre-cutover organizations emit 0
  ledger debits by design so they are never double-billed. With
  `--require-ledger-entries`, this script fails fast before starting an episode
  if the funded org is not on `billing_path="ledger"` with a past `cutover_at`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Protocol
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlencode, urlsplit

MICROS_PER_CREDIT = Decimal(1_000_000)
DEFAULT_DELTA_TOLERANCE_CREDITS = Decimal("0.01")
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
DEFAULT_BOOT_TIMEOUT_SECONDS = 120.0
# Covers first (120s) and retry (240s) gateway model-usage settlement windows
# plus sandbox delete billing and ingestion latency.
DEFAULT_SETTLE_TIMEOUT_SECONDS = 300.0
DEFAULT_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_MAX_CALL_STEPS = 4
MAX_CALL_STEPS_CAP = 20
DEFAULT_LEDGER_ENTRIES_LIMIT = 200
MAX_LEDGER_ENTRY_PAGES = 10
DEFAULT_CALL_STEPS: tuple[Mapping[str, object], ...] = (
    {
        "name": "say",
        "input": {"message": "Hello, please complete this verification task."},
    },
    {
        "name": "end_conversation",
        "input": {},
    },
)
SANDBOX_ENTRY_DIMENSIONS = frozenset(
    {
        "sandbox_vcpu_seconds",
        "sandbox_ram_gib_seconds",
        "sandbox_runtime",
        "sandbox_compute",
    }
)
DEBIT_ENTRY_KINDS = frozenset({"usage_debit", "spend", "usage"})
CLOUD_DEPLOYMENTS = frozenset({"DEV", "US", "EU"})
ALLOWED_LOW_BALANCE_CODES = frozenset(
    {
        "out_of_credits",
        "managed_credits_exhausted",
        "managed_credits_insufficient",
        "usage_limit",
    }
)


class StagingLaneError(RuntimeError):
    """Raised when a staging fixture check or billing assertion fails."""


class HttpResponseLike(Protocol):
    """Minimal HTTP response interface returned by a URL opener."""

    status: int

    def read(self) -> bytes: ...


HttpOpener = Callable[[urllib_request.Request, float], HttpResponseLike]


@dataclass(frozen=True)
class StagingFixtureConfig:
    """Validated Cloud-mode RL billing staging fixture parameters."""

    harness_public_base_url: str
    cloud_deployment: str
    platform_org_id: str
    sandbox_gateway_url: str
    admin_gateway_url: str
    env_name: str
    sandbox_rate_per_sec: Decimal
    tolerance_credits: Decimal = DEFAULT_DELTA_TOLERANCE_CREDITS


@dataclass(frozen=True)
class SessionLedgerCharges:
    """Aggregated ledger debit entries for one RL staging session."""

    entry_count: int
    sandbox_entry_count: int
    model_entry_count: int
    sandbox_credits: Decimal
    model_credits: Decimal
    total_credits: Decimal
    entry_ids: tuple[str, ...]


@dataclass(frozen=True)
class LedgerBalanceSnapshot:
    """Parsed response from `GET /usage/ledger/v1/balance/`."""

    balance_credits: Decimal
    billing_path: str | None = None
    cutover_at: datetime | None = None


@dataclass(frozen=True)
class BillingDeltaCheck:
    """Result of verifying funded organization ledger drawdown."""

    active_sec: str
    sandbox_rate_per_sec: str
    balance_before: str
    balance_after: str
    observed_delta: str
    expected_sandbox_delta: str
    model_credits: str | None
    expected_delta: str | None
    tolerance_credits: str
    session_id: str | None
    session_closed: bool
    passed: bool
    sandbox_entry_credits: str | None = None
    model_entry_credits: str | None = None
    ledger_entry_count: int = 0
    call_steps_executed: int = 0
    episode_finished: bool = False
    billing_path: str | None = None
    cutover_at: str | None = None


@dataclass(frozen=True)
class LowBalanceCheck:
    """Result of verifying low-balance HTTP 402 admission refusal."""

    status_code: int
    refusal_code: str
    balance_before: str
    balance_after: str
    passed: bool


@dataclass(frozen=True)
class LaneRunReport:
    """Structured JSON output emitted by the RL billing staging lane."""

    mode: str
    harness_public_base_url: str
    gateway_host: str
    platform_org_id: str
    funded_check: BillingDeltaCheck
    low_balance_check: LowBalanceCheck
    passed: bool


class FakeClock:
    """Deterministic UTC clock for dry-run and unit tests (no wall-clock sleep)."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        """Return the current fake UTC timestamp."""
        return self._now

    def advance(self, seconds: Decimal | float) -> datetime:
        """Advance the fake clock by `seconds` and return the new timestamp."""
        delta = float(seconds)
        if delta < 0:
            raise ValueError("FakeClock cannot move backwards.")
        self._now = self._now + timedelta(seconds=delta)
        return self._now


class InMemoryCreditLedger:
    """In-memory credit ledger matching managed-credit grant/debit semantics."""

    def __init__(self) -> None:
        self._balances: dict[str, Decimal] = {}
        self._idempotency_keys: set[str] = set()
        self._billing_profiles: dict[str, tuple[str, datetime | None]] = {}

    def configure_billing_profile(
        self,
        org_id: str,
        *,
        billing_path: str = "ledger",
        cutover_at: datetime | None = None,
    ) -> None:
        """Set an organization's billing_path and cutover_at for ledger-path checks."""
        normalized = billing_path.strip().lower()
        effective_cutover = (
            cutover_at.astimezone(UTC) if cutover_at is not None else None
        )
        self._billing_profiles[org_id] = (normalized, effective_cutover)

    def billing_profile(self, org_id: str) -> tuple[str, datetime | None]:
        """Return `(billing_path, cutover_at)` for `org_id` (defaults to legacy)."""
        return self._billing_profiles.get(org_id, ("legacy", None))

    def snapshot(self, org_id: str) -> LedgerBalanceSnapshot:
        """Return a `LedgerBalanceSnapshot` matching `/usage/ledger/v1/balance/`."""
        billing_path, cutover_at = self.billing_profile(org_id)
        return LedgerBalanceSnapshot(
            balance_credits=self.balance(org_id),
            billing_path=billing_path,
            cutover_at=cutover_at,
        )

    def seed_credits(
        self, org_id: str, credits: Decimal, *, idempotency_key: str
    ) -> Decimal:
        """Grant `credits` to `org_id` idempotently and return the new balance."""
        if credits < Decimal(0):
            raise ValueError("Seed credits must be non-negative.")
        if idempotency_key in self._idempotency_keys:
            return self.balance(org_id)
        self._idempotency_keys.add(idempotency_key)
        self._balances[org_id] = self.balance(org_id) + credits
        return self._balances[org_id]

    def balance(self, org_id: str) -> Decimal:
        """Return current credit balance for `org_id`."""
        return self._balances.get(org_id, Decimal(0))

    def admit_episode(
        self, org_id: str, *, min_required_credits: Decimal
    ) -> tuple[int, dict[str, str]]:
        """Check credit admission; return HTTP 402 payload when balance is below floor."""
        current = self.balance(org_id)
        if current < min_required_credits:
            return (
                402,
                {
                    "error": "out_of_credits",
                    "code": "out_of_credits",
                    "detail": (
                        "Out of credits: available balance is below minimum "
                        "required to start an RL episode."
                    ),
                },
            )
        return (200, {"status": "admitted"})

    def debit(self, org_id: str, credits: Decimal, *, idempotency_key: str) -> Decimal:
        """Debit `credits` from `org_id` idempotently and return the remaining balance."""
        if credits < Decimal(0):
            raise ValueError("Debit credits must be non-negative.")
        if idempotency_key in self._idempotency_keys:
            return self.balance(org_id)
        current = self.balance(org_id)
        if current < credits:
            raise StagingLaneError(
                f"Insufficient balance for org {org_id}: {current} < {credits}"
            )
        self._idempotency_keys.add(idempotency_key)
        self._balances[org_id] = current - credits
        return self._balances[org_id]


def _normalize_https_base_url(raw_url: str, *, field_name: str) -> str:
    """Validate and normalize an HTTPS base URL without trailing slash."""
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        raise StagingLaneError(f"{field_name} is required.")
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https" or not parsed.hostname:
        raise StagingLaneError(
            f"{field_name} must be a valid https:// URL with a hostname."
        )
    if parsed.username or parsed.password:
        raise StagingLaneError(f"{field_name} must not embed credentials.")
    return cleaned


def _hostname(raw_url: str, *, field_name: str) -> str:
    """Extract and validate a normalized lowercase hostname from a URL."""
    parsed = urlsplit(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise StagingLaneError(f"{field_name} must be a valid http(s):// URL.")
    return parsed.hostname.lower()


def validate_staging_fixture_config(
    *,
    harness_public_base_url: str,
    cloud_deployment: str,
    platform_org_id: str,
    sandbox_gateway_url: str,
    admin_gateway_url: str,
    env_name: str,
    sandbox_rate_per_sec: Decimal,
    tolerance_credits: Decimal = DEFAULT_DELTA_TOLERANCE_CREDITS,
) -> StagingFixtureConfig:
    """Validate all Cloud-mode RL billing staging fixture prerequisites."""
    normalized_base = _normalize_https_base_url(
        harness_public_base_url, field_name="HARNESS_PUBLIC_BASE_URL"
    )
    deployment = cloud_deployment.strip().upper()
    if deployment not in CLOUD_DEPLOYMENTS:
        raise StagingLaneError(
            "CLOUD_DEPLOYMENT must be one of DEV, US, or EU so cloud billing is active."
        )
    org_id = platform_org_id.strip()
    if not org_id:
        raise StagingLaneError("RL_PLATFORM_ORG_ID is required.")
    sandbox_host = _hostname(
        sandbox_gateway_url, field_name="ALK_HOSTED_AGENTCC_BASE_URL"
    )
    admin_host = _hostname(admin_gateway_url, field_name="AGENTCC_GATEWAY_INTERNAL_URL")
    if sandbox_host != admin_host:
        raise StagingLaneError(
            "Gateway host mismatch: ALK_HOSTED_AGENTCC_BASE_URL host "
            f"({sandbox_host}) != AGENTCC_GATEWAY_INTERNAL_URL host ({admin_host})."
        )
    cleaned_env = env_name.strip()
    if not cleaned_env:
        raise StagingLaneError("RL_ENV_NAME is required.")
    if sandbox_rate_per_sec <= Decimal(0):
        raise StagingLaneError("RL_SANDBOX_RATE_PER_SEC must be positive.")
    if tolerance_credits < Decimal(0):
        raise StagingLaneError("tolerance_credits must be non-negative.")

    return StagingFixtureConfig(
        harness_public_base_url=normalized_base,
        cloud_deployment=deployment,
        platform_org_id=org_id,
        sandbox_gateway_url=sandbox_gateway_url.strip().rstrip("/"),
        admin_gateway_url=admin_gateway_url.strip().rstrip("/"),
        env_name=cleaned_env,
        sandbox_rate_per_sec=sandbox_rate_per_sec,
        tolerance_credits=tolerance_credits,
    )


def compute_expected_rl_billing_delta(
    active_sec: Decimal,
    sandbox_rate_per_sec: Decimal,
    model_credits: Decimal,
) -> Decimal:
    """Compute expected RL billing delta: `active_sec * rate + model_credits`."""
    if active_sec <= Decimal(0):
        raise StagingLaneError("active_sec must be positive.")
    if sandbox_rate_per_sec <= Decimal(0):
        raise StagingLaneError("sandbox_rate_per_sec must be positive.")
    if model_credits < Decimal(0):
        raise StagingLaneError("model_credits must be non-negative.")
    return (active_sec * sandbox_rate_per_sec) + model_credits


def _parse_utc_iso(raw: object, *, field_name: str) -> datetime | None:
    """Parse an optional RFC3339/ISO-8601 timestamp from `/usage/ledger/v1/balance/`."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise StagingLaneError(
            f"Ledger balance response has invalid {field_name!r}: {raw!r}."
        )
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise StagingLaneError(
            f"Ledger balance response has invalid {field_name!r} timestamp {raw!r}."
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def validate_ledger_path_org(
    snapshot: LedgerBalanceSnapshot,
    *,
    at: datetime,
    org_label: str = "funded",
) -> None:
    """Assert that `snapshot` belongs to a post-cutover `billing_path="ledger"` org.

    `futureagi/simulate/services/rl_ledger.py` intentionally writes 0
    `ManagedCreditEntry(kind="usage_debit")` rows for legacy (`billing_path != "ledger"`)
    and pre-cutover (`occurred_at < cutover_at`) organizations so legacy orgs are
    never double-billed across their legacy invoice and managed-credit wallet.
    """
    at_utc = at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)
    path = (snapshot.billing_path or "").strip().lower()
    if path != "ledger":
        reported = path or "<unset>"
        raise StagingLaneError(
            f"Ledger-path precondition failed for {org_label} org: "
            f"billing_path={reported!r} (expected 'ledger'). "
            "By design, rl_ledger writes 0 usage_debit ledger entries for legacy "
            "organizations so they are never double-billed on both the legacy "
            "invoice and the managed-credit wallet. Configure "
            "ManagedCreditAccount(billing_path='ledger', cutover_at=<past UTC>) "
            "(see docs/rl-billing-staging-fixture.md Step 2) before running with "
            "require_ledger_entries=True."
        )
    if snapshot.cutover_at is None or snapshot.cutover_at > at_utc:
        cutover_desc = (
            _format_utc_iso(snapshot.cutover_at)
            if snapshot.cutover_at is not None
            else "null"
        )
        raise StagingLaneError(
            f"Ledger-path precondition failed for {org_label} org: "
            f"cutover_at={cutover_desc} must be set to a past UTC timestamp "
            f"<= {_format_utc_iso(at_utc)}. By design, rl_ledger writes 0 "
            "usage_debit ledger entries for pre-cutover organizations "
            "(occurred_at < cutover_at) to prevent double-billing. Set a past "
            "cutover_at on ManagedCreditAccount "
            "(see docs/rl-billing-staging-fixture.md Step 2) before running with "
            "require_ledger_entries=True."
        )


def verify_ledger_delta(
    balance_before_credits: Decimal,
    balance_after_credits: Decimal,
    *,
    active_sec: Decimal,
    sandbox_rate_per_sec: Decimal,
    model_credits: Decimal | None = None,
    tolerance_credits: Decimal = DEFAULT_DELTA_TOLERANCE_CREDITS,
    session_id: str | None = None,
    session_closed: bool = True,
    session_charges: SessionLedgerCharges | None = None,
    require_ledger_entries: bool = False,
    call_steps_executed: int = 0,
    episode_finished: bool = False,
    billing_path: str | None = None,
    cutover_at: str | None = None,
) -> BillingDeltaCheck:
    """Verify funded org ledger drawdown for any positive-duration RL episode.

    Any episode with `active_sec > 0` is billable (`SANDBOX_FINAL_TICK_GRACE_SECONDS`
    in `simulate/services/harness_usage.py` caps the effective end time after
    `last_alive_at` and is not a minimum episode runtime).

    - Always requires `observed_delta = balance_before - balance_after > 0`.
    - When `session_charges` (derived from `GET /usage/ledger/v1/entries/`) is
      provided and either `require_ledger_entries=True` or both sandbox and
      model/episode debit rows are present, verifies `observed_delta` matches
      their sum within `tolerance_credits` (and matches explicit `model_credits`
      if also given).
    - When `require_ledger_entries=False` and `session_charges` has no full
      sandbox+model entry pair (for example on a legacy/pre-cutover org where
      `rl_ledger` intentionally emits 0 `usage_debit` rows to prevent
      double-billing), falls back to the balance-drop check (`model_credits`
      exact match if provided, otherwise `observed_delta + tolerance >=
      active_sec * rate`).
    """
    if active_sec <= Decimal(0):
        raise StagingLaneError(
            f"RL billing settlement requires active_sec > 0s (observed {active_sec}s)."
        )
    if sandbox_rate_per_sec <= Decimal(0):
        raise StagingLaneError("sandbox_rate_per_sec must be positive.")
    if tolerance_credits < Decimal(0):
        raise StagingLaneError("tolerance_credits must be non-negative.")

    expected_sandbox = active_sec * sandbox_rate_per_sec
    observed = balance_before_credits - balance_after_credits
    if observed < Decimal(0):
        raise StagingLaneError(
            f"Observed credit balance increased unexpectedly: before={balance_before_credits}, "
            f"after={balance_after_credits}."
        )
    if observed <= Decimal(0):
        path_hint = ""
        if billing_path is not None and billing_path.strip().lower() != "ledger":
            path_hint = (
                f" Funded org has billing_path={billing_path!r} (not 'ledger'); "
                "by design rl_ledger writes 0 ledger debits for legacy/pre-cutover "
                "orgs to prevent double-billing."
            )
        raise StagingLaneError(
            "Expected positive credit debit for funded episode, but balance did not "
            f"decrease: before={balance_before_credits}, after={balance_after_credits}."
            f"{path_hint}"
        )

    expected: Decimal | None = None
    effective_model_credits = model_credits
    sandbox_entry_credits: str | None = None
    model_entry_credits: str | None = None
    ledger_entry_count = 0

    reconcile_entries = False
    if session_charges is not None:
        ledger_entry_count = session_charges.entry_count
        if session_charges.entry_count > 0:
            sandbox_entry_credits = str(session_charges.sandbox_credits)
            model_entry_credits = str(session_charges.model_credits)
        has_both_entry_types = (
            session_charges.sandbox_entry_count > 0
            and session_charges.sandbox_credits > Decimal(0)
            and session_charges.model_entry_count > 0
            and session_charges.model_credits > Decimal(0)
        )
        reconcile_entries = require_ledger_entries or has_both_entry_types

    if session_charges is not None and reconcile_entries:
        sandbox_entry_credits = str(session_charges.sandbox_credits)
        model_entry_credits = str(session_charges.model_credits)
        if session_charges.entry_count <= 0:
            raise StagingLaneError(
                "No settled debit entries found in /usage/ledger/v1/entries/ for "
                f"session {session_id or '<unknown>'}. Note: rl_ledger only writes "
                "usage_debit rows for organizations with billing_path='ledger' and "
                "cutover_at <= occurred_at; legacy and pre-cutover organizations "
                "intentionally emit 0 ledger debits to prevent double-billing."
            )
        if (
            session_charges.sandbox_entry_count <= 0
            or session_charges.sandbox_credits <= Decimal(0)
        ):
            raise StagingLaneError(
                "Sandbox delete billing entry did not settle in /usage/ledger/v1/entries/ "
                f"for session {session_id or '<unknown>'} "
                f"(sandbox_entries={session_charges.sandbox_entry_count}, "
                f"model_entries={session_charges.model_entry_count}, observed_delta={observed})."
            )
        if (
            session_charges.model_entry_count <= 0
            or session_charges.model_credits <= Decimal(0)
        ):
            raise StagingLaneError(
                "Model/episode usage settlement entry did not land in /usage/ledger/v1/entries/ "
                f"for session {session_id or '<unknown>'} "
                f"(sandbox_entries={session_charges.sandbox_entry_count}, "
                f"model_entries={session_charges.model_entry_count}, observed_delta={observed})."
            )
        expected = session_charges.total_credits
        effective_model_credits = session_charges.model_credits
        if abs(observed - expected) > tolerance_credits:
            raise StagingLaneError(
                f"Ledger delta mismatch against /usage/ledger/v1/entries/: "
                f"observed={observed}, entries_total={expected}, "
                f"sandbox_entries={session_charges.sandbox_credits}, "
                f"model_entries={session_charges.model_credits}, "
                f"tolerance={tolerance_credits}."
            )
        if (
            model_credits is not None
            and abs(session_charges.model_credits - model_credits) > tolerance_credits
        ):
            raise StagingLaneError(
                f"Settled model credits mismatch: ledger_entries={session_charges.model_credits}, "
                f"expected_model_credits={model_credits}, tolerance={tolerance_credits}."
            )
    elif model_credits is not None:
        expected = compute_expected_rl_billing_delta(
            active_sec=active_sec,
            sandbox_rate_per_sec=sandbox_rate_per_sec,
            model_credits=model_credits,
        )
        if abs(observed - expected) > tolerance_credits:
            raise StagingLaneError(
                f"Ledger delta mismatch: observed={observed}, expected={expected}, "
                f"tolerance={tolerance_credits}."
            )
    elif observed + tolerance_credits < expected_sandbox:
        raise StagingLaneError(
            "Observed credit debit below expected sandbox compute floor: "
            f"observed={observed}, expected_sandbox={expected_sandbox}, "
            f"tolerance={tolerance_credits}."
        )

    return BillingDeltaCheck(
        active_sec=str(active_sec),
        sandbox_rate_per_sec=str(sandbox_rate_per_sec),
        balance_before=str(balance_before_credits),
        balance_after=str(balance_after_credits),
        observed_delta=str(observed),
        expected_sandbox_delta=str(expected_sandbox),
        model_credits=(
            str(effective_model_credits)
            if effective_model_credits is not None
            else None
        ),
        expected_delta=str(expected) if expected is not None else None,
        tolerance_credits=str(tolerance_credits),
        session_id=session_id,
        session_closed=session_closed,
        passed=True,
        sandbox_entry_credits=sandbox_entry_credits,
        model_entry_credits=model_entry_credits,
        ledger_entry_count=ledger_entry_count,
        call_steps_executed=call_steps_executed,
        episode_finished=episode_finished,
        billing_path=billing_path,
        cutover_at=cutover_at,
    )


def verify_low_balance_refusal(
    status_code: int,
    response_body: Mapping[str, str] | Mapping[str, object],
    *,
    balance_before_credits: Decimal,
    balance_after_credits: Decimal,
) -> LowBalanceCheck:
    """Verify low-balance RL admission returns HTTP 402 and debits zero credits."""
    if status_code != 402:
        raise StagingLaneError(
            f"Expected HTTP 402 for low-balance RL admission, got {status_code}."
        )
    raw_code = response_body.get("code") or response_body.get("error") or ""
    refusal_code = str(raw_code).strip()
    if refusal_code not in ALLOWED_LOW_BALANCE_CODES:
        raise StagingLaneError(
            f"Unexpected 402 refusal code {refusal_code!r}; expected one of "
            f"{sorted(ALLOWED_LOW_BALANCE_CODES)}."
        )
    if balance_after_credits != balance_before_credits:
        raise StagingLaneError(
            "Low-balance 402 refusal must not debit credits: "
            f"before={balance_before_credits}, after={balance_after_credits}."
        )
    return LowBalanceCheck(
        status_code=status_code,
        refusal_code=refusal_code,
        balance_before=str(balance_before_credits),
        balance_after=str(balance_after_credits),
        passed=True,
    )


def run_dry_run_lane(
    config: StagingFixtureConfig,
    *,
    clock: FakeClock | None = None,
    ledger: InMemoryCreditLedger | None = None,
    active_sec: Decimal = Decimal(30),
    model_credits: Decimal = Decimal("0.42"),
    funded_seed_credits: Decimal = Decimal("25.00"),
    low_balance_seed_credits: Decimal = Decimal("0.00"),
    min_admission_credits: Decimal = Decimal("0.50"),
) -> LaneRunReport:
    """Run deterministic dry-run verification using a fake clock and mock ledger.

    Because the in-memory ledger debits the computed expected delta and checks it,
    this dry-run verifies only this script's own fixture validation, refusal-path
    checks, and delta arithmetic (not live server billing).
    """
    active_clock = clock or FakeClock()
    active_ledger = ledger or InMemoryCreditLedger()

    funded_org_id = f"{config.platform_org_id}:funded"
    low_org_id = f"{config.platform_org_id}:low-balance"

    dry_run_cutover = active_clock.now() - timedelta(minutes=5)
    active_ledger.seed_credits(
        funded_org_id, funded_seed_credits, idempotency_key="dry-run-funded-seed"
    )
    active_ledger.configure_billing_profile(
        funded_org_id, billing_path="ledger", cutover_at=dry_run_cutover
    )
    active_ledger.seed_credits(
        low_org_id, low_balance_seed_credits, idempotency_key="dry-run-low-seed"
    )
    active_ledger.configure_billing_profile(
        low_org_id, billing_path="ledger", cutover_at=dry_run_cutover
    )

    admit_status, _admit_body = active_ledger.admit_episode(
        funded_org_id, min_required_credits=min_admission_credits
    )
    if admit_status != 200:
        raise StagingLaneError(
            f"Funded dry-run org was unexpectedly refused with status {admit_status}."
        )
    started_at = active_clock.now()
    funded_snapshot = active_ledger.snapshot(funded_org_id)
    validate_ledger_path_org(funded_snapshot, at=started_at, org_label="funded")
    balance_before = funded_snapshot.balance_credits
    finished_at = active_clock.advance(active_sec)
    elapsed_sec = Decimal(str((finished_at - started_at).total_seconds()))
    expected_debit = compute_expected_rl_billing_delta(
        active_sec=elapsed_sec,
        sandbox_rate_per_sec=config.sandbox_rate_per_sec,
        model_credits=model_credits,
    )
    active_ledger.debit(
        funded_org_id, expected_debit, idempotency_key="dry-run-episode-1"
    )
    balance_after = active_ledger.balance(funded_org_id)
    funded_check = verify_ledger_delta(
        balance_before,
        balance_after,
        active_sec=elapsed_sec,
        sandbox_rate_per_sec=config.sandbox_rate_per_sec,
        model_credits=model_credits,
        tolerance_credits=config.tolerance_credits,
        session_id=None,
        session_closed=True,
        billing_path=funded_snapshot.billing_path,
        cutover_at=(
            _format_utc_iso(funded_snapshot.cutover_at)
            if funded_snapshot.cutover_at is not None
            else None
        ),
    )

    low_before = active_ledger.balance(low_org_id)
    low_status, low_body = active_ledger.admit_episode(
        low_org_id, min_required_credits=min_admission_credits
    )
    low_after = active_ledger.balance(low_org_id)
    low_balance_check = verify_low_balance_refusal(
        low_status,
        low_body,
        balance_before_credits=low_before,
        balance_after_credits=low_after,
    )

    gateway_host = _hostname(
        config.sandbox_gateway_url, field_name="ALK_HOSTED_AGENTCC_BASE_URL"
    )
    return LaneRunReport(
        mode="dry-run",
        harness_public_base_url=config.harness_public_base_url,
        gateway_host=gateway_host,
        platform_org_id=config.platform_org_id,
        funded_check=funded_check,
        low_balance_check=low_balance_check,
        passed=funded_check.passed and low_balance_check.passed,
    )


def _http_raw(
    url: str,
    *,
    method: str,
    headers: Mapping[str, str],
    payload: Mapping[str, object] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: HttpOpener | None = None,
) -> tuple[int, bytes]:
    """Perform a single HTTP call with a finite timeout and return `(status, raw_bytes)`."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json", **headers}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib_request.Request(url, data=data, headers=req_headers, method=method)

    def _default_open(
        request_obj: urllib_request.Request, req_timeout: float
    ) -> HttpResponseLike:
        return urllib_request.urlopen(request_obj, timeout=req_timeout)

    active_opener = opener or _default_open
    try:
        resp = active_opener(req, timeout)
        try:
            status = int(getattr(resp, "status", 200))
            raw = resp.read()
        finally:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                close_fn()
    except urllib_error.HTTPError as exc:
        try:
            status = int(exc.code)
            raw = exc.read() if hasattr(exc, "read") else b""
        finally:
            close_fn = getattr(exc, "close", None)
            if callable(close_fn):
                close_fn()
    except OSError as exc:
        raise StagingLaneError(f"HTTP request failed for {url}: {exc}") from exc
    return status, raw


def _decode_json_body(raw: bytes) -> dict[str, object]:
    """Decode raw HTTP bytes into a JSON dictionary."""
    if not raw:
        return {}
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {"raw": raw.decode("utf-8", errors="replace")}
    if isinstance(decoded, dict):
        return decoded
    return {"data": decoded}


def _http_json(
    url: str,
    *,
    method: str,
    headers: Mapping[str, str],
    payload: Mapping[str, object] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: HttpOpener | None = None,
) -> tuple[int, dict[str, object]]:
    """Perform a single JSON HTTP call with a finite timeout."""
    status, raw = _http_raw(
        url,
        method=method,
        headers=headers,
        payload=payload,
        timeout=timeout,
        opener=opener,
    )
    return status, _decode_json_body(raw)


def _parse_session_id(raw: bytes) -> str:
    """Parse `session_id` from `create_session` SSE (`event: task_id\\ndata: <id>`) or JSON."""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise StagingLaneError(
            "create_session returned an empty body without a session ID."
        )

    try:
        decoded = json.loads(text)
    except ValueError:
        decoded = None
    if isinstance(decoded, dict):
        for key in ("task_id", "sid", "session_id"):
            val = decoded.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    current_event = ""
    fallback_data = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            current_event = ""
            continue
        if stripped.startswith("event:"):
            current_event = stripped.partition(":")[2].strip()
        elif stripped.startswith("data:"):
            data_val = stripped.partition(":")[2].strip()
            if current_event == "task_id" and data_val:
                return data_val
            if data_val and not fallback_data:
                fallback_data = data_val
    if fallback_data:
        return fallback_data
    raise StagingLaneError(
        "Could not parse session ID from create_session response body."
    )


def _parse_call_response(raw: bytes) -> dict[str, object]:
    """Parse `/call` response from plain JSON or ORS SSE (`chunk` / `end` frames)."""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    try:
        decoded = json.loads(text)
    except ValueError:
        decoded = None
    if isinstance(decoded, dict):
        return decoded

    parts: list[str] = []
    event_name = ""
    for line in text.splitlines():
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:") and event_name in ("chunk", "end", ""):
            parts.append(line[5:].removeprefix(" "))
    if parts:
        try:
            assembled = json.loads("".join(parts))
        except ValueError:
            assembled = None
        if isinstance(assembled, dict):
            return assembled
    return {"raw": text}


def _is_episode_finished(answer: Mapping[str, object]) -> bool:
    """Return True when a `/call` answer signals episode completion."""
    if answer.get("ok") is False:
        return False
    output = answer.get("output")
    if isinstance(output, Mapping) and bool(output.get("finished")):
        return True
    return bool(answer.get("finished") or answer.get("done"))


def _run_episode_calls(
    rl_base: str,
    *,
    headers: Mapping[str, str],
    call_steps: Sequence[Mapping[str, object]],
    max_call_steps: int,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: HttpOpener | None = None,
) -> tuple[int, bool]:
    """Execute bounded `/call` steps (`simulate/rl_root_urls.py`) until episode finishes."""
    if max_call_steps < 1 or max_call_steps > MAX_CALL_STEPS_CAP:
        raise StagingLaneError(
            f"max_call_steps must be between 1 and {MAX_CALL_STEPS_CAP} "
            f"(got {max_call_steps})."
        )
    if not call_steps:
        raise StagingLaneError("At least one /call step is required.")

    executed = 0
    finished = False
    bounded_steps = list(call_steps)[:max_call_steps]
    for step_idx, payload in enumerate(bounded_steps, start=1):
        call_status, call_raw = _http_raw(
            f"{rl_base}/call",
            method="POST",
            headers=headers,
            payload=payload,
            timeout=timeout,
            opener=opener,
        )
        if not (200 <= call_status < 300):
            raise StagingLaneError(
                f"Funded staging episode /call step {step_idx} failed with HTTP "
                f"{call_status}: {_decode_json_body(call_raw)}"
            )
        executed += 1
        answer = _parse_call_response(call_raw)
        if _is_episode_finished(answer):
            finished = True
            break
    return executed, finished


def _is_sandbox_entry(entry: Mapping[str, object]) -> bool:
    """Return True when a ledger entry represents sandbox runtime billing.

    `GET /usage/ledger/v1/entries/` (`ee/usage/services/ledger_reads.py::entry_json`)
    exposes `dimension` and `product` (never a `source_ref`), so sandbox rows
    are classified by dimension (and `product == "sandbox"`).
    """
    dimension = str(entry.get("dimension") or "").strip().lower()
    product = str(entry.get("product") or "").strip().lower()
    return (
        dimension in SANDBOX_ENTRY_DIMENSIONS
        or dimension.startswith("sandbox")
        or product == "sandbox"
    )


def _format_utc_iso(instant: datetime) -> str:
    """Format a UTC datetime as RFC3339 Z timestamp accepted by `/usage/ledger/v1/entries/`."""
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_session_ledger_entries(
    base_url: str,
    *,
    api_key: str,
    secret_key: str,
    session_id: str,
    since: datetime,
    org_label: str = "funded",
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: HttpOpener | None = None,
) -> SessionLedgerCharges:
    """Read and aggregate settled session debit entries from `GET /usage/ledger/v1/entries/`."""
    headers = {
        "X-Api-Key": api_key.strip(),
        "X-Secret-Key": secret_key.strip(),
    }
    from_iso = _format_utc_iso(since)
    cursor: str | None = None
    seen_ids: set[str] = set()
    entry_ids: list[str] = []
    sandbox_entry_count = 0
    model_entry_count = 0
    sandbox_micros = 0
    model_micros = 0

    for _page in range(MAX_LEDGER_ENTRY_PAGES):
        params: dict[str, str] = {
            "from": from_iso,
            "limit": str(DEFAULT_LEDGER_ENTRIES_LIMIT),
        }
        if cursor:
            params["cursor"] = cursor
        url = f"{base_url}/usage/ledger/v1/entries/?{urlencode(params)}"
        status, body = _http_json(
            url,
            method="GET",
            headers=headers,
            timeout=timeout,
            opener=opener,
        )
        if status in (401, 403):
            raise StagingLaneError(
                f"Ledger entries read for {org_label} org failed with HTTP {status}: "
                "/usage/ledger/v1/entries/ requires an organization Admin API key."
            )
        if status != 200:
            raise StagingLaneError(
                f"Ledger entries read for {org_label} org failed with HTTP {status}: {body}"
            )
        raw_entries = body.get("entries")
        if not isinstance(raw_entries, list):
            raise StagingLaneError(
                f"Ledger entries response for {org_label} org missing 'entries' list: {body}"
            )
        for item in raw_entries:
            if not isinstance(item, Mapping):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            amount_micros = item.get("amount_micros")
            if (
                kind not in DEBIT_ENTRY_KINDS
                or isinstance(amount_micros, bool)
                or not isinstance(amount_micros, int)
                or amount_micros >= 0
            ):
                continue
            entry_id = str(item.get("id") or "")
            if entry_id and entry_id in seen_ids:
                continue
            if entry_id:
                seen_ids.add(entry_id)
                entry_ids.append(entry_id)
            debit_micros = -amount_micros
            if _is_sandbox_entry(item):
                sandbox_entry_count += 1
                sandbox_micros += debit_micros
            else:
                model_entry_count += 1
                model_micros += debit_micros

        next_cursor = body.get("next_cursor")
        if isinstance(next_cursor, str) and next_cursor.strip():
            cursor = next_cursor.strip()
        else:
            break

    sandbox_credits = Decimal(sandbox_micros) / MICROS_PER_CREDIT
    model_credits = Decimal(model_micros) / MICROS_PER_CREDIT
    return SessionLedgerCharges(
        entry_count=sandbox_entry_count + model_entry_count,
        sandbox_entry_count=sandbox_entry_count,
        model_entry_count=model_entry_count,
        sandbox_credits=sandbox_credits,
        model_credits=model_credits,
        total_credits=sandbox_credits + model_credits,
        entry_ids=tuple(entry_ids),
    )


def read_ledger_balance_snapshot(
    base_url: str,
    *,
    api_key: str,
    secret_key: str,
    org_label: str,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: HttpOpener | None = None,
) -> LedgerBalanceSnapshot:
    """Read net credit balance plus `billing_path` and `cutover_at` from `/usage/ledger/v1/balance/`."""
    url = f"{base_url}/usage/ledger/v1/balance/"
    status, body = _http_json(
        url,
        method="GET",
        headers={
            "X-Api-Key": api_key.strip(),
            "X-Secret-Key": secret_key.strip(),
        },
        timeout=timeout,
        opener=opener,
    )
    if status in (401, 403):
        raise StagingLaneError(
            f"Ledger balance read for {org_label} org failed with HTTP {status}: "
            "/usage/ledger/v1/balance/ requires an organization Admin API key "
            "(set FI_LEDGER_API_KEY/FI_LEDGER_SECRET_KEY or "
            "FI_LOW_BALANCE_LEDGER_API_KEY/FI_LOW_BALANCE_LEDGER_SECRET_KEY if "
            "your FI_RL_* keys are scoped rl_trainer keys)."
        )
    if status != 200:
        raise StagingLaneError(
            f"Ledger balance read for {org_label} org failed with HTTP {status}: {body}"
        )
    balance_micros = body.get("balance_micros")
    debt_micros = body.get("debt_micros", 0)
    if isinstance(balance_micros, bool) or not isinstance(balance_micros, int):
        raise StagingLaneError(
            f"Ledger balance response for {org_label} org missing integer 'balance_micros': {body}"
        )
    if isinstance(debt_micros, bool) or not isinstance(debt_micros, int):
        raise StagingLaneError(
            f"Ledger balance response for {org_label} org has invalid 'debt_micros': {body}"
        )
    raw_path = body.get("billing_path")
    billing_path = (
        str(raw_path).strip().lower()
        if isinstance(raw_path, str) and raw_path.strip()
        else None
    )
    cutover_at = _parse_utc_iso(body.get("cutover_at"), field_name="cutover_at")
    return LedgerBalanceSnapshot(
        balance_credits=(Decimal(balance_micros) - Decimal(debt_micros))
        / MICROS_PER_CREDIT,
        billing_path=billing_path,
        cutover_at=cutover_at,
    )


def read_ledger_balance_credits(
    base_url: str,
    *,
    api_key: str,
    secret_key: str,
    org_label: str,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: HttpOpener | None = None,
) -> Decimal:
    """Read real net credit balance from `GET /usage/ledger/v1/balance/`."""
    return read_ledger_balance_snapshot(
        base_url,
        api_key=api_key,
        secret_key=secret_key,
        org_label=org_label,
        timeout=timeout,
        opener=opener,
    ).balance_credits


def _close_rl_session(
    rl_base: str,
    *,
    session_id: str,
    headers: Mapping[str, str],
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: HttpOpener | None = None,
) -> None:
    """Close an open RL session via `POST /simulate/api/rl/v1/delete_session`."""
    status, body = _http_json(
        f"{rl_base}/delete_session",
        method="POST",
        headers={**headers, "X-Session-ID": session_id},
        timeout=timeout,
        opener=opener,
    )
    if not (200 <= status < 300):
        raise StagingLaneError(
            f"Failed to close RL session {session_id} via /delete_session "
            f"(HTTP {status}): {body}"
        )


def _is_settlement_complete(
    *,
    balance_before: Decimal,
    balance_after: Decimal,
    session_charges: SessionLedgerCharges,
    expected_sandbox: Decimal,
    tolerance_credits: Decimal,
    require_ledger_entries: bool = False,
) -> bool:
    """Return True once settlement has landed in the ledger balance (and entries if present/required)."""
    observed = balance_before - balance_after
    if observed <= Decimal(0):
        return False
    has_sandbox = (
        session_charges.sandbox_entry_count > 0
        and session_charges.sandbox_credits > Decimal(0)
    )
    has_model = (
        session_charges.model_entry_count > 0
        and session_charges.model_credits > Decimal(0)
    )
    if require_ledger_entries:
        return (
            has_sandbox
            and has_model
            and abs(observed - session_charges.total_credits) <= tolerance_credits
        )
    if has_sandbox and has_model:
        return abs(observed - session_charges.total_credits) <= tolerance_credits
    if has_sandbox and not has_model:
        # Rated sandbox row landed; keep waiting for delayed model settlement.
        return False
    # Balance dropped without sandbox entry rows (e.g., legacy/pre-cutover org
    # where rl_ledger intentionally emits 0 usage_debit rows to prevent double-billing).
    return observed + tolerance_credits >= expected_sandbox


def run_live_staging_lane(
    config: StagingFixtureConfig,
    *,
    funded_api_key: str,
    funded_secret_key: str,
    low_balance_api_key: str,
    low_balance_secret_key: str,
    funded_ledger_api_key: str = "",
    funded_ledger_secret_key: str = "",
    low_balance_ledger_api_key: str = "",
    low_balance_ledger_secret_key: str = "",
    model_credits: Decimal | None = None,
    require_ledger_entries: bool = False,
    call_steps: Sequence[Mapping[str, object]] | None = None,
    max_call_steps: int = DEFAULT_MAX_CALL_STEPS,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    boot_timeout: float = DEFAULT_BOOT_TIMEOUT_SECONDS,
    settle_timeout: float = DEFAULT_SETTLE_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    opener: HttpOpener | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    utc_now: Callable[[], datetime] | None = None,
) -> LaneRunReport:
    """Run live staging RL billing verification against `HARNESS_PUBLIC_BASE_URL`.

    1. Reads funded org ledger balance before via `GET /usage/ledger/v1/balance/`.
    2. Opens funded RL session (`POST /simulate/api/rl/v1/create_session`), runs
       one train-split episode (`tasks` -> `create` -> `prompt` -> bounded
       `call` steps -> `delete`), and always closes the session
       (`delete_session`) inside `try/finally`.
    3. Polls both `GET /usage/ledger/v1/balance/` and
       `GET /usage/ledger/v1/entries/` across the delayed settlement window
       (default 300s to cover 120s/240s model-usage settlement + sandbox delete
       billing) until both charge types settle and match the observed drawdown.
    4. Reads low-balance org ledger balance before, attempts `create_session`,
       reads low-balance org ledger balance after, and asserts HTTP `402` with
       zero credit debit.
    """
    if config.cloud_deployment != "DEV":
        raise StagingLaneError(
            "Live staging lane only allows CLOUD_DEPLOYMENT=DEV "
            f"(got {config.cloud_deployment!r}); never run --mode live against production."
        )
    if not (funded_api_key.strip() and funded_secret_key.strip()):
        raise StagingLaneError(
            "FI_RL_API_KEY and FI_RL_SECRET_KEY are required for live mode."
        )
    if not (low_balance_api_key.strip() and low_balance_secret_key.strip()):
        raise StagingLaneError(
            "FI_RL_LOW_BALANCE_API_KEY and FI_RL_LOW_BALANCE_SECRET_KEY are required for live mode."
        )
    if max_call_steps < 1 or max_call_steps > MAX_CALL_STEPS_CAP:
        raise StagingLaneError(
            f"max_call_steps must be between 1 and {MAX_CALL_STEPS_CAP} "
            f"(got {max_call_steps})."
        )

    eff_funded_ledger_key = funded_ledger_api_key.strip() or funded_api_key.strip()
    eff_funded_ledger_secret = (
        funded_ledger_secret_key.strip() or funded_secret_key.strip()
    )
    eff_low_ledger_key = (
        low_balance_ledger_api_key.strip() or low_balance_api_key.strip()
    )
    eff_low_ledger_secret = (
        low_balance_ledger_secret_key.strip() or low_balance_secret_key.strip()
    )

    clock_fn = monotonic or time.monotonic
    sleep_fn = sleep or time.sleep
    now_fn = utc_now or (lambda: datetime.now(UTC))
    rl_base = f"{config.harness_public_base_url}/simulate/api/rl/v1"
    effective_call_steps: Sequence[Mapping[str, object]] = (
        DEFAULT_CALL_STEPS if call_steps is None else tuple(call_steps)
    )

    funded_rl_headers = {
        "X-Api-Key": funded_api_key.strip(),
        "X-Secret-Key": funded_secret_key.strip(),
        "X-Deployment": config.env_name,
    }
    low_rl_headers = {
        "X-Api-Key": low_balance_api_key.strip(),
        "X-Secret-Key": low_balance_secret_key.strip(),
        "X-Deployment": config.env_name,
    }

    episode_window_start = now_fn()
    before_snapshot = read_ledger_balance_snapshot(
        config.harness_public_base_url,
        api_key=eff_funded_ledger_key,
        secret_key=eff_funded_ledger_secret,
        org_label="funded",
        timeout=timeout,
        opener=opener,
    )
    if require_ledger_entries:
        validate_ledger_path_org(
            before_snapshot, at=episode_window_start, org_label="funded"
        )
    balance_before = before_snapshot.balance_credits

    funded_status, funded_raw = _http_raw(
        f"{rl_base}/create_session",
        method="POST",
        headers=funded_rl_headers,
        timeout=timeout,
        opener=opener,
    )
    if not (200 <= funded_status < 300):
        raise StagingLaneError(
            f"Funded staging create_session failed with HTTP {funded_status}: "
            f"{_decode_json_body(funded_raw)}"
        )
    session_id = _parse_session_id(funded_raw)
    session_headers = {**funded_rl_headers, "X-Session-ID": session_id}

    episode_started: float | None = None
    call_steps_executed = 0
    episode_finished = False
    session_closed = False
    close_error: StagingLaneError | None = None
    try:
        tasks_status, tasks_body = _http_json(
            f"{rl_base}/tasks",
            method="POST",
            headers=session_headers,
            payload={"split": "train"},
            timeout=timeout,
            opener=opener,
        )
        if not (200 <= tasks_status < 300):
            raise StagingLaneError(
                f"Funded staging /tasks failed with HTTP {tasks_status}: {tasks_body}"
            )
        tasks = tasks_body.get("tasks")
        if isinstance(tasks, list) and tasks:
            create_payload: dict[str, object] = {"task_spec": tasks[0]}
        else:
            create_payload = {"split": "train", "index": 0}

        boot_deadline = clock_fn() + boot_timeout
        while True:
            ep_status, ep_body = _http_json(
                f"{rl_base}/create",
                method="POST",
                headers=session_headers,
                payload=create_payload,
                timeout=timeout,
                opener=opener,
            )
            if 200 <= ep_status < 300:
                episode_started = clock_fn()
                break
            if ep_status == 503 and ep_body.get("error") == "session_starting":
                if clock_fn() >= boot_deadline:
                    raise StagingLaneError(
                        "Funded staging episode /create timed out after "
                        f"{boot_timeout}s waiting for sandbox boot."
                    )
                sleep_fn(poll_interval)
                continue
            raise StagingLaneError(
                f"Funded staging episode /create failed with HTTP {ep_status}: {ep_body}"
            )

        prompt_status, prompt_raw = _http_raw(
            f"{rl_base}/prompt",
            method="GET",
            headers=session_headers,
            timeout=timeout,
            opener=opener,
        )
        if not (200 <= prompt_status < 300):
            raise StagingLaneError(
                f"Funded staging episode /prompt failed with HTTP {prompt_status}: "
                f"{_decode_json_body(prompt_raw)}"
            )

        call_steps_executed, episode_finished = _run_episode_calls(
            rl_base,
            headers=session_headers,
            call_steps=effective_call_steps,
            max_call_steps=max_call_steps,
            timeout=timeout,
            opener=opener,
        )

        del_status, del_body = _http_json(
            f"{rl_base}/delete",
            method="POST",
            headers=session_headers,
            timeout=timeout,
            opener=opener,
        )
        if not (200 <= del_status < 300):
            raise StagingLaneError(
                f"Funded staging episode /delete failed with HTTP {del_status}: {del_body}"
            )
    finally:
        try:
            _close_rl_session(
                rl_base,
                session_id=session_id,
                headers=funded_rl_headers,
                timeout=timeout,
                opener=opener,
            )
            session_closed = True
        except StagingLaneError as exc:
            close_error = exc

    if close_error is not None:
        raise close_error

    episode_ended = clock_fn()
    elapsed_sec = max(
        0.001,
        episode_ended
        - (episode_started if episode_started is not None else episode_ended),
    )
    active_sec = Decimal(f"{elapsed_sec:.3f}")

    expected_sandbox = active_sec * config.sandbox_rate_per_sec

    # Poll funded org balance + /usage/ledger/v1/entries/ across the delayed
    # settlement window (default 300s to cover 120s/240s model-usage retries).
    settle_deadline = clock_fn() + settle_timeout
    while True:
        balance_after = read_ledger_balance_credits(
            config.harness_public_base_url,
            api_key=eff_funded_ledger_key,
            secret_key=eff_funded_ledger_secret,
            org_label="funded",
            timeout=timeout,
            opener=opener,
        )
        session_charges = read_session_ledger_entries(
            config.harness_public_base_url,
            api_key=eff_funded_ledger_key,
            secret_key=eff_funded_ledger_secret,
            session_id=session_id,
            since=episode_window_start,
            org_label="funded",
            timeout=timeout,
            opener=opener,
        )
        if _is_settlement_complete(
            balance_before=balance_before,
            balance_after=balance_after,
            session_charges=session_charges,
            expected_sandbox=expected_sandbox,
            tolerance_credits=config.tolerance_credits,
            require_ledger_entries=require_ledger_entries,
        ):
            break
        if clock_fn() >= settle_deadline:
            break
        sleep_fn(poll_interval)

    funded_check = verify_ledger_delta(
        balance_before,
        balance_after,
        active_sec=active_sec,
        sandbox_rate_per_sec=config.sandbox_rate_per_sec,
        model_credits=model_credits,
        tolerance_credits=config.tolerance_credits,
        session_id=session_id,
        session_closed=session_closed,
        session_charges=session_charges,
        require_ledger_entries=require_ledger_entries,
        call_steps_executed=call_steps_executed,
        episode_finished=episode_finished,
        billing_path=before_snapshot.billing_path,
        cutover_at=(
            _format_utc_iso(before_snapshot.cutover_at)
            if before_snapshot.cutover_at is not None
            else None
        ),
    )

    low_before = read_ledger_balance_credits(
        config.harness_public_base_url,
        api_key=eff_low_ledger_key,
        secret_key=eff_low_ledger_secret,
        org_label="low-balance",
        timeout=timeout,
        opener=opener,
    )
    low_status, low_raw = _http_raw(
        f"{rl_base}/create_session",
        method="POST",
        headers=low_rl_headers,
        timeout=timeout,
        opener=opener,
    )
    if 200 <= low_status < 300:
        try:
            leaked_sid = _parse_session_id(low_raw)
            _close_rl_session(
                rl_base,
                session_id=leaked_sid,
                headers=low_rl_headers,
                timeout=timeout,
                opener=opener,
            )
        except StagingLaneError:
            pass
    low_after = read_ledger_balance_credits(
        config.harness_public_base_url,
        api_key=eff_low_ledger_key,
        secret_key=eff_low_ledger_secret,
        org_label="low-balance",
        timeout=timeout,
        opener=opener,
    )
    low_balance_check = verify_low_balance_refusal(
        low_status,
        _decode_json_body(low_raw),
        balance_before_credits=low_before,
        balance_after_credits=low_after,
    )

    gateway_host = _hostname(
        config.sandbox_gateway_url, field_name="ALK_HOSTED_AGENTCC_BASE_URL"
    )
    return LaneRunReport(
        mode="live",
        harness_public_base_url=config.harness_public_base_url,
        gateway_host=gateway_host,
        platform_org_id=config.platform_org_id,
        funded_check=funded_check,
        low_balance_check=low_balance_check,
        passed=funded_check.passed and low_balance_check.passed,
    )


def _parse_cli_call_steps(
    raw_steps: Sequence[str],
) -> tuple[dict[str, object], ...] | None:
    """Parse optional repeatable `--call-step` JSON payloads."""
    if not raw_steps:
        return None
    parsed_steps: list[dict[str, object]] = []
    for raw in raw_steps:
        try:
            decoded = json.loads(raw)
        except ValueError as exc:
            raise StagingLaneError(f"Invalid JSON for --call-step: {exc}") from exc
        if not isinstance(decoded, dict) or not isinstance(decoded.get("name"), str):
            raise StagingLaneError(
                "--call-step must be a JSON object with a string 'name' field."
            )
        parsed_steps.append(decoded)
    return tuple(parsed_steps)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for the RL billing staging lane."""
    parser = argparse.ArgumentParser(
        description=(
            "Verify the Cloud-mode RL billing staging fixture "
            "(funded episode ledger drawdown and low-balance HTTP 402 refusal)."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("dry-run", "live"),
        default="dry-run",
        help="Execution mode (defaults to dry-run for $0 API spend).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Alias for --mode dry-run (default).",
    )
    parser.add_argument(
        "--active-sec",
        default="30",
        help="Simulated active episode runtime in seconds for --dry-run (must be > 0).",
    )
    parser.add_argument(
        "--sandbox-rate-per-sec",
        default="",
        help="Sandbox compute rate in credits per active second.",
    )
    parser.add_argument(
        "--model-credits",
        default="",
        help=(
            "Expected model credits consumed by the episode "
            "(defaults to 0.42 in --dry-run; optional exact-match assertion against "
            "settled model entries in --mode live)."
        ),
    )
    parser.add_argument(
        "--max-call-steps",
        type=int,
        default=DEFAULT_MAX_CALL_STEPS,
        help=(
            f"Bounded cap on /call steps per live episode "
            f"(1..{MAX_CALL_STEPS_CAP}, default {DEFAULT_MAX_CALL_STEPS})."
        ),
    )
    parser.add_argument(
        "--call-step",
        action="append",
        default=[],
        help=(
            "Optional JSON payload for a live /call step (repeatable, e.g. "
            '{"name":"say","input":{"message":"Hello"}}).'
        ),
    )
    parser.add_argument(
        "--boot-timeout-sec",
        type=float,
        default=DEFAULT_BOOT_TIMEOUT_SECONDS,
        help="Max seconds to poll /create while sandbox is starting in live mode.",
    )
    parser.add_argument(
        "--settle-timeout-sec",
        type=float,
        default=DEFAULT_SETTLE_TIMEOUT_SECONDS,
        help=(
            "Max seconds to poll /usage/ledger/v1/balance/ and /usage/ledger/v1/entries/ "
            "after session close in live mode (default 300s to cover 120s/240s settlement)."
        ),
    )
    parser.add_argument(
        "--poll-interval-sec",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help="Polling interval in seconds for sandbox boot and ledger settlement in live mode.",
    )
    parser.add_argument(
        "--require-ledger-entries",
        action="store_true",
        help=(
            "Require a post-cutover ledger-path funded org (billing_path='ledger' "
            "with cutover_at <= now) and verify both rated sandbox (usage_debit) "
            "and model/episode debit rows in /usage/ledger/v1/entries/ in live "
            "mode (fails fast on legacy/pre-cutover orgs, which emit 0 ledger "
            "debits by design to prevent double-billing)."
        ),
    )
    return parser


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """CLI entrypoint; prints structured JSON and returns 0 on pass, 2 on error."""
    parser = build_parser()
    args = parser.parse_args(argv)
    effective_env = os.environ if env is None else env
    mode = "dry-run" if args.dry_run else args.mode

    try:
        raw_rate = (
            args.sandbox_rate_per_sec
            or effective_env.get("RL_SANDBOX_RATE_PER_SEC")
            or ("0.0001" if mode == "dry-run" else "")
        )
        if not raw_rate:
            raise StagingLaneError(
                "RL_SANDBOX_RATE_PER_SEC (or --sandbox-rate-per-sec) is required."
            )
        config = validate_staging_fixture_config(
            harness_public_base_url=effective_env.get(
                "HARNESS_PUBLIC_BASE_URL",
                "https://staging-platform.example.test" if mode == "dry-run" else "",
            ),
            cloud_deployment=effective_env.get(
                "CLOUD_DEPLOYMENT", "DEV" if mode == "dry-run" else ""
            ),
            platform_org_id=effective_env.get(
                "RL_PLATFORM_ORG_ID",
                "platform-org-dry-run" if mode == "dry-run" else "",
            ),
            sandbox_gateway_url=effective_env.get(
                "ALK_HOSTED_AGENTCC_BASE_URL",
                "https://gateway.staging.example.test" if mode == "dry-run" else "",
            ),
            admin_gateway_url=effective_env.get(
                "AGENTCC_GATEWAY_INTERNAL_URL",
                "https://gateway.staging.example.test" if mode == "dry-run" else "",
            ),
            env_name=effective_env.get(
                "RL_ENV_NAME", "staging-rl-smoke-env" if mode == "dry-run" else ""
            ),
            sandbox_rate_per_sec=Decimal(raw_rate),
        )
        if mode == "dry-run":
            dry_model_credits = (
                Decimal(args.model_credits) if args.model_credits else Decimal("0.42")
            )
            report = run_dry_run_lane(
                config,
                active_sec=Decimal(args.active_sec),
                model_credits=dry_model_credits,
            )
        else:
            live_model_credits = (
                Decimal(args.model_credits) if args.model_credits else None
            )
            parsed_call_steps = _parse_cli_call_steps(args.call_step)
            report = run_live_staging_lane(
                config,
                funded_api_key=effective_env.get("FI_RL_API_KEY", ""),
                funded_secret_key=effective_env.get("FI_RL_SECRET_KEY", ""),
                low_balance_api_key=effective_env.get("FI_RL_LOW_BALANCE_API_KEY", ""),
                low_balance_secret_key=effective_env.get(
                    "FI_RL_LOW_BALANCE_SECRET_KEY", ""
                ),
                funded_ledger_api_key=effective_env.get("FI_LEDGER_API_KEY", ""),
                funded_ledger_secret_key=effective_env.get("FI_LEDGER_SECRET_KEY", ""),
                low_balance_ledger_api_key=effective_env.get(
                    "FI_LOW_BALANCE_LEDGER_API_KEY", ""
                ),
                low_balance_ledger_secret_key=effective_env.get(
                    "FI_LOW_BALANCE_LEDGER_SECRET_KEY", ""
                ),
                model_credits=live_model_credits,
                require_ledger_entries=args.require_ledger_entries,
                call_steps=parsed_call_steps,
                max_call_steps=args.max_call_steps,
                boot_timeout=args.boot_timeout_sec,
                settle_timeout=args.settle_timeout_sec,
                poll_interval=args.poll_interval_sec,
            )
    except (StagingLaneError, InvalidOperation) as exc:
        sys.stderr.write(json.dumps({"passed": False, "error": str(exc)}) + "\n")
        return 2

    sys.stdout.write(json.dumps(asdict(report), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
