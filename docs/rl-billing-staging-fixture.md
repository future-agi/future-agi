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
  episode against a staging deployment (always closing the session via
  `delete_session` in `try/finally`), verifies a real positive ledger debit on
  the funded organization, and verifies HTTP `402` with unchanged real ledger
  balance on the low-balance organization. It **must only be run manually** by
  an operator with staging credentials and explicit paid-API authorization.
  Never run `--mode live` in CI or against production (`--mode live` enforces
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
   - **Funded org:** Seed sufficient credits (for example `25_000_000` micros =
     `$25.00`) using a deterministic `idempotency_key`.
   - **Low-balance org:** Create with `_skip_signup_credit = True` and `$0.00`
     (or below-floor) balance so admission returns HTTP `402` without a
     one-time signup grant masking the refusal.

> **Sandbox runtime billing note:** Any positive active runtime (`active_sec > 0`)
> is billable. `SANDBOX_FINAL_TICK_GRACE_SECONDS = 120` in
> `simulate/services/harness_usage.py` is the final-tick grace cap added to
> `last_alive_at` when computing `effective_end` for sandbox shutdowns; it is
> **not** a minimum episode runtime.

## Step 1 — Preflight Check

Run the built-in Django management command against the staging environment:

```bash
python manage.py rl_billing_preflight
```

Confirm the JSON report prints `"deployment_mode": "cloud"`,
`"billing_active": true`, `"callback_ready": true`, and `"ready": true`.

## Step 2 — Seed Ledger Credits (Staging Shell)

```python
from accounts.models.organization import Organization
from ee.usage.services import managed_credits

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

low_balance_org = Organization(name="rl-billing-staging-low-balance")
low_balance_org._skip_signup_credit = True
low_balance_org.save()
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

python3 scripts/rl_billing_staging_lane.py --mode live
```

> **API key scopes:** `GET /usage/ledger/v1/balance/` requires an organization
> Admin API key (`Level.ADMIN`), which also works on `/simulate/api/rl/v1/*`.
> If you prefer scoped `rl_trainer` keys in `FI_RL_*` (accepted only on RL
> endpoints), also export organization Admin keys in `FI_LEDGER_API_KEY` /
> `FI_LEDGER_SECRET_KEY` and `FI_LOW_BALANCE_LEDGER_API_KEY` /
> `FI_LOW_BALANCE_LEDGER_SECRET_KEY` for the ledger balance reads.

The live lane executes both end-to-end checks automatically (no manual balance
flags required):

1. **Funded episode (`active_sec > 0`):** Reads real funded org balance before
   from `GET /usage/ledger/v1/balance/`, opens an RL session
   (`POST /simulate/api/rl/v1/create_session`), runs one train-split episode
   (`tasks` -> `create` with `503 session_starting` boot polling -> `prompt` ->
   `delete`), always closes the session
   (`POST /simulate/api/rl/v1/delete_session`) in `try/finally`, polls
   `GET /usage/ledger/v1/balance/` until settlement lands, and verifies a real
   positive credit drawdown (`observed_delta > 0`, meeting the sandbox compute
   floor, or exact formula match if `--model-credits` is passed).
2. **Low-balance refusal (`402`):** Reads real low-balance org balance before
   from `GET /usage/ledger/v1/balance/`, attempts `create_session` with the
   low-balance organization credentials, reads real low-balance org balance
   after from `GET /usage/ledger/v1/balance/`, and verifies HTTP `402` with a
   recognized credit refusal code (`out_of_credits`,
   `managed_credits_exhausted`, `managed_credits_insufficient`, or
   `usage_limit`) and unchanged ledger balance.
