# RL Billing Cloud-Mode Staging Fixture & Verification Lane

This runbook documents the Cloud-mode staging fixture and verification lane for
RL environment billing settlement and low-balance admission refusals.

## Scope and Cost Guardrail

- Default execution (`--dry-run`) uses a deterministic fake clock and an
  in-memory credit ledger that debits the computed expected amount and then
  checks it. It makes **zero** network requests, incurs **$0** LLM API spend,
  and verifies **only this script's own fixture config validation, refusal-path
  checks, and delta arithmetic** (it does not exercise live server billing).
- Live staging verification (`--mode live`) reads real organization credit
  balances from `GET /usage/ledger/v1/balance/`, runs one real train-split
  episode (`create_session` -> `tasks` -> `create` -> `prompt` -> bounded
  `call` steps -> `delete` -> `delete_session` in `try/finally`) against a
  staging deployment, polls `GET /usage/ledger/v1/balance/` and
  `GET /usage/ledger/v1/entries/` across the delayed settlement window
  (`120s` / `240s` retry), reconciles observed balance drawdown against
  `usage_debit` / gateway `spend` ledger entries when both are present (or
  falls back to the balance-drop check unless `--require-ledger-entries` is
  passed), and verifies HTTP `402` with unchanged real ledger balance on the
  low-balance organization. It **must only be run manually** by an operator
  with staging credentials and explicit paid-API authorization. Never run
  `--mode live` in CI or against production (`--mode live` enforces
  `CLOUD_DEPLOYMENT=DEV` and refuses `US`/`EU`).

## Staging Fixture Requirements

Configure the staging stack with all four prerequisites below before running a
live smoke:

1. **Cloud billing active:** `CLOUD_DEPLOYMENT` is set (`DEV` for staging;
   `--mode live` refuses non-`DEV` deployments such as `US` or `EU`) with the
   Cloud billing overlay installed so
   `simulate.services.harness_usage.is_cloud_billing_active()` returns `True`.
2. **HTTPS callback origin:** `HARNESS_PUBLIC_BASE_URL` is set to a public
   `https://` origin (no trailing slash required; validated by the same
   `public_base_url()` helper used by RL admission).
3. **Platform organization and shared gateway host:** The platform
   organization owns the simulator provider credentials, and
   `ALK_HOSTED_AGENTCC_BASE_URL` and `AGENTCC_GATEWAY_INTERNAL_URL` resolve to
   the same hostname so `simulate.services.rl_gateway_metering.gateways_match()`
   enables per-session ephemeral metering keys.
4. **Ledger-seeded staging organizations:** Provision two dedicated staging
   organizations via `ee.usage.services.managed_credits.grant(...)`:
   - **Funded org (ledger-path):** Seed sufficient credits (for example
     `25_000_000` micros = `$25.00`) using a deterministic `idempotency_key`,
     **and** configure its `ManagedCreditAccount` with `billing_path="ledger"`
     and a past UTC `cutover_at` (for example `timezone.now() - timedelta(minutes=5)`).
     Per `futureagi/simulate/services/rl_ledger.py`, RL settlement writes
     `ManagedCreditEntry(kind="usage_debit")` rows **only** for organizations on
     `billing_path="ledger"` with `occurred_at >= cutover_at`; legacy and
     pre-cutover organizations intentionally emit `0` ledger debits so they are
     never double-billed across the legacy invoice and managed-credit wallet.
   - **Low-balance org:** Configure **one** of the following refusal-enforcing
     profiles so RL admission actually returns HTTP `402` (per
     `ee/usage/services/balance_cache.py`, zero-balance ledger admission only
     refuses non-gateway event types when the org is `funding="prepaid_only"`
     and `billing_path="ledger"`, unless the legacy plan allowance itself is
     exhausted):
     - **Ledger prepaid-only profile (recommended):** Create the org with
       `_skip_signup_credit = True`, `$0.00` balance, and a
       `ManagedCreditAccount` row with `funding="prepaid_only"`,
       `billing_path="ledger"`, and a past UTC `cutover_at` (then refresh the
       balance cache so `admission_refusal` sees mode `"lp"` and `balance <= 0`).
     - **Legacy exhausted-allowance profile:** Keep `billing_path="legacy"` and
       exhaust the organization's RL/simulation plan allowance so
       `metering.check_usage` refuses with HTTP `402` (`usage_limit` /
       `out_of_credits`).

> **Sandbox runtime, ledger entries & delayed settlement note:** Any positive
> active runtime (`active_sec > 0`) is billable.
> `SANDBOX_FINAL_TICK_GRACE_SECONDS = 120` in `simulate/services/harness_usage.py`
> is the final-tick grace cap added to `last_alive_at` when computing
> `effective_end` for sandbox shutdowns; it is **not** a minimum episode
> runtime. Sandbox runtime events (`sandbox_vcpu_seconds`,
> `sandbox_ram_gib_seconds`) are emitted as `UsageEvent`s when the sandbox is
> deleted (`simulate/services/rl_sessions.py`), while metered gateway
> model-usage settlement runs on a `120s` delay with a `240s` retry
> (`DEFAULT_SETTLE_DELAY_SECONDS = 120`, `delay * attempt` in
> `simulate/services/rl_gateway_metering.py`).
>
> On `dev`, `simulate/services/rl_ledger.py` writes atomic, idempotent
> `ManagedCreditEntry(kind="usage_debit")` rows for sandbox runtime
> (`sandbox_vcpu_seconds`, `sandbox_ram_gib_seconds`, `product="sandboxes"`) and
> RL episode usage (`product="simulate"`) **only** when the organization is on
> `billing_path="ledger"` with `occurred_at >= cutover_at` (legacy and
> pre-cutover organizations emit `0` ledger debits by design to prevent
> double-billing). `GET /usage/ledger/v1/entries/` exposes those `usage_debit`
> rows alongside gateway `spend` rows, and `GET /usage/ledger/v1/balance/`
> reports `billing_path` and `cutover_at`. The live lane defaults
> `--settle-timeout-sec` to `300` seconds; when `--require-ledger-entries` is
> passed, it verifies `billing_path == "ledger"` and `cutover_at <= now` up
> front (failing fast on legacy/pre-cutover fixtures) and requires both sandbox
> (`dimension` in `sandbox_*`) and model/episode debit rows to reconcile with
> the observed balance drop.

## Step 1 — Preflight Check

Run the built-in Django management command against the staging environment:

```bash
python manage.py rl_billing_preflight
```

Confirm the JSON report prints `"deployment_mode": "cloud"`,
`"billing_active": true`, `"callback_ready": true`, and `"ready": true`.

## Step 2 — Seed Ledger Credits & Configure Ledger-Path Fixture (Staging Shell)

```python
from datetime import timedelta

from django.utils import timezone

from accounts.models.organization import Organization
from ee.usage.models.managed_credits import ManagedCreditAccount
from ee.usage.services import balance_cache, managed_credits

cutover_at = timezone.now() - timedelta(minutes=5)

funded_org = Organization(name="rl-billing-staging-funded")
funded_org._skip_signup_credit = True
funded_org.save()
managed_credits.grant(
    funded_org,
    25_000_000,  # $25.00 in micros
    idempotency_key="staging-rl-billing-funded-seed-v1",
    actor=None,
    note="RL billing staging fixture funded org seed",
)
# Cut the funded staging org onto the ledger billing path with a past cutover_at:
# rl_ledger writes usage_debit rows only for ledger-path orgs with occurred_at >= cutover_at
# (legacy and pre-cutover orgs emit 0 ledger debits by design to prevent double-billing).
funded_account, _ = ManagedCreditAccount.objects.get_or_create(
    organization=funded_org
)
funded_account.billing_path = "ledger"
funded_account.cutover_at = cutover_at
funded_account.save(update_fields=["billing_path", "cutover_at"])

low_balance_org = Organization(name="rl-billing-staging-low-balance")
low_balance_org._skip_signup_credit = True
low_balance_org.save()

# Configure prepaid_only + billing_path=ledger + past cutover_at so
# balance_cache.admission_refusal enforces HTTP 402 at zero balance across all
# RL event types (alternatively, exhaust the org's legacy subscription allowance).
low_account, _ = ManagedCreditAccount.objects.get_or_create(
    organization=low_balance_org
)
low_account.funding = "prepaid_only"
low_account.billing_path = "ledger"
low_account.cutover_at = cutover_at
low_account.save(update_fields=["funding", "billing_path", "cutover_at"])
balance_cache.write(
    str(low_balance_org.pk),
    balance_micros=0,
    entry_seq=low_account.entry_seq,
    mode=balance_cache.MODE_LEDGER_PREPAID,
)
```

## Step 3 — Run Deterministic Dry-Run Verification ($0 Spend)

```bash
python3 scripts/rl_billing_staging_lane.py --dry-run
```

The dry-run lane makes zero network requests and verifies only the script's own:

- Staging fixture configuration validation (`HARNESS_PUBLIC_BASE_URL`, Cloud
  deployment flag, platform org, shared gateway host).
- Ledger delta formula arithmetic (`delta = active_sec * rate + model_credits`
  for any positive `active_sec > 0`).
- Low-balance refusal validation (`HTTP 402` with a recognized credit refusal
  code and zero credit debit).

## Step 4 — Operator-Gated Live Staging Smoke

Only after obtaining operator staging credentials and paid-API approval:

```bash
export CLOUD_DEPLOYMENT=DEV
export HARNESS_PUBLIC_BASE_URL="https://staging-platform.example.com"
export ALK_HOSTED_AGENTCC_BASE_URL="https://gateway.staging.example.com"
export AGENTCC_GATEWAY_INTERNAL_URL="https://gateway.staging.example.com"
export RL_PLATFORM_ORG_ID="<platform-org-uuid>"
export RL_ENV_NAME="<locked-staging-env-name>"
export FI_RL_API_KEY="<funded-org-admin-api-key>"
export FI_RL_SECRET_KEY="<funded-org-admin-secret-key>"
export FI_RL_LOW_BALANCE_API_KEY="<low-balance-org-admin-api-key>"
export FI_RL_LOW_BALANCE_SECRET_KEY="<low-balance-org-admin-secret-key>"
export RL_SANDBOX_RATE_PER_SEC="<catalog-sandbox-rate-per-second>"

python3 scripts/rl_billing_staging_lane.py --mode live --require-ledger-entries
```

> **API key scopes:** `GET /usage/ledger/v1/balance/` and
> `GET /usage/ledger/v1/entries/` require an organization Admin API key
> (`Level.ADMIN`), which also works on `/simulate/api/rl/v1/*`.
> If you prefer scoped `rl_trainer` keys in `FI_RL_*` (accepted only on RL
> endpoints), also export organization Admin keys in `FI_LEDGER_API_KEY` /
> `FI_LEDGER_SECRET_KEY` and `FI_LOW_BALANCE_LEDGER_API_KEY` /
> `FI_LOW_BALANCE_LEDGER_SECRET_KEY` for the ledger balance and entries reads.

The live lane executes both end-to-end checks automatically (no manual balance
flags required):

1. **Funded episode (`active_sec > 0`):** Reads real funded org balance before
   from `GET /usage/ledger/v1/balance/`, opens an RL session
   (`POST /simulate/api/rl/v1/create_session`), runs one train-split episode
   (`tasks` -> `create` with `503 session_starting` boot polling -> `prompt` ->
   bounded `call` steps via `POST /simulate/api/rl/v1/call` capped by
   `--max-call-steps` -> `delete`), always closes the session
   (`POST /simulate/api/rl/v1/delete_session`) in `try/finally`, polls
   `GET /usage/ledger/v1/balance/` and `GET /usage/ledger/v1/entries/` up to
   `--settle-timeout-sec` (default `300s`, covering the `120s` / `240s`
   model-usage settlement window), reconciles rated `usage_debit` / gateway
   `spend` ledger entries against the observed balance drawdown when both
   appear (or when `--require-ledger-entries` is passed), and otherwise
   verifies the observed balance drop against the expected sandbox compute
   floor (or explicit `--model-credits`).
2. **Low-balance refusal (`402`):** Reads real low-balance org balance before
   from `GET /usage/ledger/v1/balance/`, attempts `create_session` with the
   low-balance organization credentials, reads real low-balance org balance
   after from `GET /usage/ledger/v1/balance/`, and verifies HTTP `402` with a
   recognized credit refusal code (`out_of_credits`,
   `managed_credits_exhausted`, `managed_credits_insufficient`, or
   `usage_limit`) and unchanged ledger balance.
