# RL Billing Cloud-Mode Staging Fixture & Verification Lane

This runbook documents the Cloud-mode staging fixture and verification lane for
RL environment billing settlement and low-balance admission refusals.

## Scope and Cost Guardrail

- Default execution (`--dry-run`) uses a deterministic fake clock (`>= 120s`)
  and an in-memory credit ledger. It makes **zero** network requests and incurs
  **$0** LLM API spend.
- Live staging verification (`--mode live`) submits a real episode against a
  staging deployment and **must only be run manually** by an operator with
  staging credentials and explicit paid-API authorization. Never run `--mode
  live` in CI or against production.

## Staging Fixture Requirements

Configure the staging stack with all four prerequisites below before running a
live smoke:

1. **Cloud billing active:** `CLOUD_DEPLOYMENT` is set (`DEV`, `US`, or `EU`)
   with the Cloud billing overlay installed so
   `simulate.services.harness_usage.is_cloud_billing_active()` returns `True`.
2. **HTTPS callback origin:** `HARNESS_PUBLIC_BASE_URL` is set to a public
   `https://` origin (no trailing slash required; validated by the same
   `public_base_url()` helper used by RL admission).
3. **Platform organization and shared gateway host:** The platform
   organization owns the simulator provider credentials, and
   `ALK_HOSTED_AGENTCC_BASE_URL` and `AGENTCC_GATEWAY_INTERNAL_URL` resolve to
   the same hostname so `simulate.services.rl_gateway_metering.shares_gateway_host()`
   enables per-session ephemeral metering keys.
4. **Ledger-seeded staging organizations:** Provision two dedicated staging
   organizations via `ee.usage.services.managed_credits.grant(...)`:
   - **Funded org:** Seed sufficient credits (for example `25_000_000` micros =
     `$25.00`) using a deterministic `idempotency_key`.
   - **Low-balance org:** Create with `_skip_signup_credit = True` and `$0.00`
     (or below-floor) balance so admission returns HTTP `402` without a
     one-time signup grant masking the refusal.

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

The dry-run lane verifies:

- Staging fixture validation (`HARNESS_PUBLIC_BASE_URL`, Cloud billing flag,
  platform org, shared gateway host).
- Funded episode ledger settlement after `active_sec >= 120`
  (`SANDBOX_FINAL_TICK_GRACE_SECONDS = 120`):
  `delta = active_sec * rate + model_credits`.
- Low-balance admission refusal: HTTP `402` (`out_of_credits` /
  `managed_credits_exhausted`) with zero credit debit.

## Step 4 — Operator-Gated Live Staging Smoke

Only after obtaining operator staging credentials and paid-API approval:

```bash
export CLOUD_DEPLOYMENT=DEV
export HARNESS_PUBLIC_BASE_URL="https://staging-platform.example.com"
export ALK_HOSTED_AGENTCC_BASE_URL="https://gateway.staging.example.com"
export AGENTCC_GATEWAY_INTERNAL_URL="https://gateway.staging.example.com"
export RL_PLATFORM_ORG_ID="<platform-org-uuid>"
export RL_ENV_NAME="<locked-staging-env-name>"
export FI_RL_API_KEY="<funded-org-rl-trainer-api-key>"
export FI_RL_SECRET_KEY="<funded-org-rl-trainer-secret-key>"
export FI_RL_LOW_BALANCE_API_KEY="<low-balance-org-rl-trainer-api-key>"
export FI_RL_LOW_BALANCE_SECRET_KEY="<low-balance-org-rl-trainer-secret-key>"
export RL_SANDBOX_RATE_PER_SEC="<catalog-sandbox-rate-per-second>"

python3 scripts/rl_billing_staging_lane.py --mode live
```

The live lane checks both:

1. **Funded episode (`>= 120s`):** Records ledger balance before and after a
   single train-split episode whose active runtime is at least `120s`, then
   verifies `balance_before - balance_after == active_sec * rate + model_credits`
   within tolerance.
2. **Low-balance refusal (`402`):** Attempts session creation with the
   low-balance organization credentials and verifies HTTP `402` with a
   recognized credit refusal code and unchanged ledger balance.
