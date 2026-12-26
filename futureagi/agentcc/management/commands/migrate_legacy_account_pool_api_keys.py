"""Management command to migrate/flag legacy non-OAuth account-pool rows to BYOK."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from agentcc.models.account_pool import AgentccAccountPoolRecord
from agentcc.services import gateway_client
from agentcc.services.account_pool_persistence import (
    OAUTH_AUTH_TYPES,
    _decrypt_payload,
)
from agentcc.services.gateway_client import GatewayClientError

NON_OAUTH_CREDENTIAL_KEYS = frozenset(
    {"api_key", "apikey", "key", "secret_key", "client_secret"}
)


def is_legacy_non_oauth_record(rec: AgentccAccountPoolRecord) -> bool:
    """Return True when a stored Connected Account row is legacy API-key or empty-auth."""
    auth_type = str(rec.auth_type or "").strip().lower()
    if not auth_type or auth_type not in OAUTH_AUTH_TYPES:
        return True
    creds = _decrypt_payload(rec.encrypted_credentials)
    return isinstance(creds, dict) and any(
        str(k).strip().lower() in NON_OAUTH_CREDENTIAL_KEYS and v
        for k, v in creds.items()
    )


def migrate_legacy_account_pool_records(
    *, dry_run: bool = False, org_id: str | None = None
) -> dict:
    """Find legacy API-key/empty-auth Connected Account rows, flag them for BYOK, and remove from gateway + mirror."""
    qs = AgentccAccountPoolRecord.objects.filter(deleted=False)
    if org_id:
        qs = qs.filter(organization_id=org_id)

    flagged = []
    removed_mirror = 0
    removed_gateway = 0
    gateway_errors = []

    client = None if dry_run else gateway_client.get_gateway_client()

    for rec in qs:
        if not is_legacy_non_oauth_record(rec):
            continue
        entry = {
            "id": rec.gateway_account_id,
            "organization_id": str(rec.organization_id),
            "provider": rec.provider,
            "label": rec.label,
            "auth_type": rec.auth_type or "",
            "target": "gateway_providers_byok",
        }
        flagged.append(entry)
        if dry_run:
            continue

        if client is None:
            gateway_errors.append(
                {
                    "id": rec.gateway_account_id,
                    "error": "gateway_client_unavailable",
                }
            )
            continue

        gateway_ok = False
        try:
            gw_status, _ = client.account_pools_request(
                "DELETE",
                f"/-/account-pools/{rec.gateway_account_id}",
                headers={
                    "X-Org-ID": str(rec.organization_id),
                    "X-User-ID": str(rec.owner_user_id or "system"),
                    "X-User-Role": "owner",
                    "X-Account-Pool-User-Id": str(rec.owner_user_id or "system"),
                    "X-Account-Pool-Role": "owner",
                },
                timeout=10.0,
            )
            if 200 <= gw_status < 300 or gw_status == 404:
                removed_gateway += 1
                gateway_ok = True
            else:
                gateway_errors.append(
                    {"id": rec.gateway_account_id, "status": gw_status}
                )
        except (GatewayClientError, OSError) as exc:
            gateway_errors.append({"id": rec.gateway_account_id, "error": str(exc)})

        if gateway_ok:
            rec.deleted = True
            rec.encrypted_credentials = b""
            rec.save(update_fields=["deleted", "encrypted_credentials"])
            removed_mirror += 1

    return {
        "dry_run": dry_run,
        "flagged_count": len(flagged),
        "removed_from_mirror": removed_mirror,
        "removed_from_gateway": removed_gateway,
        "gateway_errors": gateway_errors,
        "flagged_accounts": flagged,
    }


class Command(BaseCommand):
    help = (
        "Flag legacy API-key or empty-auth Connected Accounts for BYOK migration "
        "and remove them from the Connected Accounts mirror and gateway pool."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Delete matching legacy rows from the gateway pool and mirror (default is report-only).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report legacy rows without deleting from gateway or mirror (default).",
        )
        parser.add_argument(
            "--org-id",
            default=None,
            help="Limit migration to a single organization UUID.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run")) or not bool(options.get("apply"))
        summary = migrate_legacy_account_pool_records(
            dry_run=dry_run,
            org_id=options.get("org_id"),
        )
        self.stdout.write(json.dumps(summary, indent=2))
        if summary["gateway_errors"]:
            raise CommandError(
                f"{len(summary['gateway_errors'])} gateway account pool deletion(s) failed; "
                "affected mirror rows were left active."
            )
