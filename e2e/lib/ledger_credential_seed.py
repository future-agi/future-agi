"""Seed for SET-E2E-011: a billing-ledger service credential, or promotional credit.

Runs inside the backend container (lib/ledger-seed.ts copies it there) and uses the
product's own services, so every row matches what an operator's setup writes:

- SEED_ACTION=credential: ``usage_ingest.create_service_credential`` mints a
  credential bound to SEED_ORG_ID (every workspace). Its token is shown once, as
  the product shows it, and printed for the flow to send.
- SEED_ACTION=grant: ``managed_credits.grant`` gives SEED_ORG_ID SEED_GRANT_MICROS
  of promotional credit, staff-authorized as the staff credit API grants it.

Prints one JSON line.
"""

import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.e2e")
import django

django.setup()

from accounts.models.organization import Organization
from ee.usage.services import managed_credits, usage_ingest

org = Organization.objects.get(pk=os.environ["SEED_ORG_ID"])
action = os.environ["SEED_ACTION"]
suffix = os.environ["SEED_SUFFIX"]

if action == "credential":
    credential, token = usage_ingest.create_service_credential(
        f"e2e-sandbox-admission-{suffix}",
        systems=["omega_ee"],
        products=["sandbox"],
        bindings=[(org, None)],
    )
    print(json.dumps({"credential_id": str(credential.pk), "token": token}))
elif action == "grant":
    entry, created = managed_credits.grant(
        org,
        int(os.environ["SEED_GRANT_MICROS"]),
        idempotency_key=f"e2e-sandbox-admission-{suffix}",
        actor=None,
        note="SET-E2E-011 promotional credit",
        staff_authorized=True,
    )
    print(json.dumps({"entry_id": str(entry.pk), "created": created}))
else:
    raise SystemExit(f"unknown SEED_ACTION {action!r}")
