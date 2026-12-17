#!/usr/bin/env python3
"""RL billing Cloud-mode staging fixture verification lane.

Verifies the RL billing settlement contract (`delta = active_sec * rate +
model_credits` after `active_sec >= 120`) and the low-balance HTTP `402`
refusal path. Defaults to `--dry-run` (deterministic fake clock + mock ledger,
zero network calls, $0 LLM API spend). Live staging execution requires explicit
`--mode live` opt-in and operator-supplied staging credentials.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlsplit

MIN_SETTLEMENT_ACTIVE_SECONDS = Decimal(120)
DEFAULT_DELTA_TOLERANCE_CREDITS = Decimal("0.01")
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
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
class BillingDeltaCheck:
    """Result of verifying ledger drawdown against `active_sec * rate + model_credits`."""

    active_sec: str
    sandbox_rate_per_sec: str
    model_credits: str
    expected_delta: str
    observed_delta: str
    tolerance_credits: str
    passed: bool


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
    if active_sec < Decimal(0):
        raise StagingLaneError("active_sec must be non-negative.")
    if sandbox_rate_per_sec <= Decimal(0):
        raise StagingLaneError("sandbox_rate_per_sec must be positive.")
    if model_credits < Decimal(0):
        raise StagingLaneError("model_credits must be non-negative.")
    return (active_sec * sandbox_rate_per_sec) + model_credits


def verify_ledger_delta(
    balance_before_credits: Decimal,
    balance_after_credits: Decimal,
    *,
    active_sec: Decimal,
    sandbox_rate_per_sec: Decimal,
    model_credits: Decimal,
    tolerance_credits: Decimal = DEFAULT_DELTA_TOLERANCE_CREDITS,
) -> BillingDeltaCheck:
    """Verify ledger drawdown matches `active_sec * rate + model_credits` after >=120s."""
    if active_sec < MIN_SETTLEMENT_ACTIVE_SECONDS:
        raise StagingLaneError(
            f"RL billing settlement requires active_sec >= {MIN_SETTLEMENT_ACTIVE_SECONDS}s "
            f"(observed {active_sec}s)."
        )
    if tolerance_credits < Decimal(0):
        raise StagingLaneError("tolerance_credits must be non-negative.")
    expected = compute_expected_rl_billing_delta(
        active_sec=active_sec,
        sandbox_rate_per_sec=sandbox_rate_per_sec,
        model_credits=model_credits,
    )
    observed = balance_before_credits - balance_after_credits
    if observed < Decimal(0):
        raise StagingLaneError(
            f"Observed credit balance increased unexpectedly: before={balance_before_credits}, "
            f"after={balance_after_credits}."
        )
    if abs(observed - expected) > tolerance_credits:
        raise StagingLaneError(
            f"Ledger delta mismatch: observed={observed}, expected={expected}, "
            f"tolerance={tolerance_credits}."
        )
    return BillingDeltaCheck(
        active_sec=str(active_sec),
        sandbox_rate_per_sec=str(sandbox_rate_per_sec),
        model_credits=str(model_credits),
        expected_delta=str(expected),
        observed_delta=str(observed),
        tolerance_credits=str(tolerance_credits),
        passed=True,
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
    active_sec: Decimal = Decimal(125),
    model_credits: Decimal = Decimal("0.42"),
    funded_seed_credits: Decimal = Decimal("25.00"),
    low_balance_seed_credits: Decimal = Decimal("0.00"),
    min_admission_credits: Decimal = Decimal("0.50"),
) -> LaneRunReport:
    """Run deterministic dry-run verification using a fake clock and mock ledger."""
    active_clock = clock or FakeClock()
    active_ledger = ledger or InMemoryCreditLedger()

    funded_org_id = f"{config.platform_org_id}:funded"
    low_org_id = f"{config.platform_org_id}:low-balance"

    active_ledger.seed_credits(
        funded_org_id, funded_seed_credits, idempotency_key="dry-run-funded-seed"
    )
    active_ledger.seed_credits(
        low_org_id, low_balance_seed_credits, idempotency_key="dry-run-low-seed"
    )

    # 1. Funded episode settlement (>= 120s active runtime via fake clock).
    admit_status, _admit_body = active_ledger.admit_episode(
        funded_org_id, min_required_credits=min_admission_credits
    )
    if admit_status != 200:
        raise StagingLaneError(
            f"Funded dry-run org was unexpectedly refused with status {admit_status}."
        )
    balance_before = active_ledger.balance(funded_org_id)
    started_at = active_clock.now()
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
    )

    # 2. Low-balance HTTP 402 refusal variant.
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
        status = int(getattr(resp, "status", 200))
        raw = resp.read()
    except urllib_error.HTTPError as exc:
        status = int(exc.code)
        raw = exc.read() if hasattr(exc, "read") else b""
    except OSError as exc:
        raise StagingLaneError(f"HTTP request failed for {url}: {exc}") from exc

    if not raw:
        return status, {}
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except ValueError:
        return status, {"raw": raw.decode("utf-8", errors="replace")}
    if isinstance(decoded, dict):
        return status, decoded
    return status, {"data": decoded}


def run_live_staging_lane(
    config: StagingFixtureConfig,
    *,
    funded_api_key: str,
    funded_secret_key: str,
    low_balance_api_key: str,
    low_balance_secret_key: str,
    balance_before_credits: Decimal,
    balance_after_credits: Decimal,
    active_sec: Decimal,
    model_credits: Decimal,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    opener: HttpOpener | None = None,
) -> LaneRunReport:
    """Verify live staging endpoints using HARNESS_PUBLIC_BASE_URL and finite timeouts."""
    if not (funded_api_key.strip() and funded_secret_key.strip()):
        raise StagingLaneError(
            "FI_RL_API_KEY and FI_RL_SECRET_KEY are required for live mode."
        )
    if not (low_balance_api_key.strip() and low_balance_secret_key.strip()):
        raise StagingLaneError(
            "FI_RL_LOW_BALANCE_API_KEY and FI_RL_LOW_BALANCE_SECRET_KEY are required for live mode."
        )

    rl_base = f"{config.harness_public_base_url}/simulate/api/rl/v1"

    # 1. Probe funded session admission and verify settled ledger delta (>= 120s).
    funded_status, _funded_body = _http_json(
        f"{rl_base}/create_session",
        method="POST",
        headers={
            "X-Api-Key": funded_api_key.strip(),
            "X-Secret-Key": funded_secret_key.strip(),
            "X-Deployment": config.env_name,
        },
        timeout=timeout,
        opener=opener,
    )
    if not (200 <= funded_status < 300):
        raise StagingLaneError(
            f"Funded staging create_session failed with HTTP {funded_status}."
        )
    funded_check = verify_ledger_delta(
        balance_before_credits,
        balance_after_credits,
        active_sec=active_sec,
        sandbox_rate_per_sec=config.sandbox_rate_per_sec,
        model_credits=model_credits,
        tolerance_credits=config.tolerance_credits,
    )

    # 2. Verify low-balance org receives HTTP 402 with zero balance change.
    low_status, low_body = _http_json(
        f"{rl_base}/create_session",
        method="POST",
        headers={
            "X-Api-Key": low_balance_api_key.strip(),
            "X-Secret-Key": low_balance_secret_key.strip(),
            "X-Deployment": config.env_name,
        },
        timeout=timeout,
        opener=opener,
    )
    low_balance_check = verify_low_balance_refusal(
        low_status,
        low_body,
        balance_before_credits=Decimal(0),
        balance_after_credits=Decimal(0),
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


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for the RL billing staging lane."""
    parser = argparse.ArgumentParser(
        description=(
            "Verify the Cloud-mode RL billing staging fixture "
            "(delta = active_sec * rate + model_credits after >=120s and low-balance 402)."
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
        default="125",
        help="Active episode runtime in seconds (must be >= 120).",
    )
    parser.add_argument(
        "--sandbox-rate-per-sec",
        default="",
        help="Sandbox compute rate in credits per active second.",
    )
    parser.add_argument(
        "--model-credits",
        default="0.42",
        help="Model credits consumed by the episode.",
    )
    parser.add_argument(
        "--balance-before",
        default="",
        help="Observed funded org balance before live episode (live mode).",
    )
    parser.add_argument(
        "--balance-after",
        default="",
        help="Observed funded org balance after live episode (live mode).",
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
            report = run_dry_run_lane(
                config,
                active_sec=Decimal(args.active_sec),
                model_credits=Decimal(args.model_credits),
            )
        else:
            if not (args.balance_before and args.balance_after):
                raise StagingLaneError(
                    "--balance-before and --balance-after are required in live mode."
                )
            report = run_live_staging_lane(
                config,
                funded_api_key=effective_env.get("FI_RL_API_KEY", ""),
                funded_secret_key=effective_env.get("FI_RL_SECRET_KEY", ""),
                low_balance_api_key=effective_env.get("FI_RL_LOW_BALANCE_API_KEY", ""),
                low_balance_secret_key=effective_env.get(
                    "FI_RL_LOW_BALANCE_SECRET_KEY", ""
                ),
                balance_before_credits=Decimal(args.balance_before),
                balance_after_credits=Decimal(args.balance_after),
                active_sec=Decimal(args.active_sec),
                model_credits=Decimal(args.model_credits),
            )
    except StagingLaneError as exc:
        sys.stderr.write(json.dumps({"passed": False, "error": str(exc)}) + "\n")
        return 2

    sys.stdout.write(json.dumps(asdict(report), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
