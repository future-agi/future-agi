"""Idempotently backfill org-wide LedgerCredentialBinding rows for existing funded orgs.

Newly created or newly funded organizations are auto-bound to enabled platform
``auto_bind_orgs`` credentials via signals and funding hooks. Organizations that
were already funded before a platform credential was provisioned (or before
``auto_bind_orgs=True`` was enabled) need a one-time backfill so hosted-sandbox
entitlement checks do not fail with ``403 org_not_permitted``.

Credentials whose ``systems`` includes ``ee_daemon`` are always refused/skipped
because daemon credentials require explicit per-workspace bindings.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet


def _has_auto_bind_orgs_field(model_cls: type[Any]) -> bool:
    return any(
        getattr(field, "name", None) == "auto_bind_orgs"
        for field in model_cls._meta.get_fields()
    )


def _is_ee_daemon_credential(credential: Any) -> bool:
    systems = getattr(credential, "systems", None) or []
    return "ee_daemon" in systems


def _select_eligible_credentials(
    credential_names: list[str],
) -> tuple[list[Any], int]:
    from ee.usage.models.billing_ledger import LedgerServiceCredential

    qs = LedgerServiceCredential.objects.filter(enabled=True).order_by(
        "created_at", "id"
    )
    if credential_names:
        qs = qs.filter(name__in=credential_names)
    elif _has_auto_bind_orgs_field(LedgerServiceCredential):
        qs = qs.filter(**{"auto_bind_orgs": True})

    eligible: list[Any] = []
    skipped_ee_daemon = 0
    for cred in qs:
        if _is_ee_daemon_credential(cred):
            skipped_ee_daemon += 1
            continue
        if not credential_names and not _has_auto_bind_orgs_field(
            LedgerServiceCredential
        ):
            systems = cred.systems or []
            products = cred.products or []
            if "omega_ee" not in systems or "sandboxes" not in products:
                continue
        eligible.append(cred)
    return eligible, skipped_ee_daemon


def _select_target_organizations(
    org_ids: list[uuid.UUID],
    *,
    include_unfunded: bool,
) -> QuerySet[Any]:
    from accounts.models.organization import Organization
    from ee.usage.models.managed_credits import (
        ManagedCreditAccount,
        ManagedCreditEntry,
    )

    qs = Organization.objects.all().order_by("id")
    if org_ids:
        qs = qs.filter(id__in=org_ids)
    if include_unfunded:
        return qs

    funded_account = ManagedCreditAccount.objects.filter(
        organization_id=OuterRef("pk")
    ).filter(
        Q(granted_total_micros__gt=0)
        | Q(promo_balance_micros__gt=0)
        | Q(commit_balance_micros__gt=0)
        | Q(purchased_balance_micros__gt=0)
    )
    funded_entry = ManagedCreditEntry.objects.filter(
        organization_id=OuterRef("pk"),
        amount_micros__gt=0,
    )
    return qs.filter(Exists(funded_account) | Exists(funded_entry))


def _ensure_org_binding(
    credential: Any,
    organization: Any,
    *,
    dry_run: bool,
) -> bool:
    """Return True if a binding was created (or would be created in dry_run)."""
    from ee.usage.models.billing_ledger import LedgerCredentialBinding

    if LedgerCredentialBinding.objects.filter(
        credential=credential,
        organization=organization,
        workspace_id__isnull=True,
    ).exists():
        return False
    if dry_run:
        return True
    with transaction.atomic():
        if LedgerCredentialBinding.objects.filter(
            credential=credential,
            organization=organization,
            workspace_id__isnull=True,
        ).exists():
            return False
        LedgerCredentialBinding.objects.create(
            credential=credential,
            organization=organization,
            workspace_id=None,
        )
        return True


class Command(BaseCommand):
    help = (
        "Idempotently backfill org-wide LedgerCredentialBinding rows for "
        "existing funded organizations against enabled platform credentials."
    )

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview missing bindings without writing to the database.",
        )
        parser.add_argument(
            "--org-id",
            action="append",
            default=[],
            dest="org_ids",
            help="Restrict backfill to one or more organization UUIDs (repeatable).",
        )
        parser.add_argument(
            "--credential-name",
            action="append",
            default=[],
            dest="credential_names",
            help="Restrict backfill to one or more LedgerServiceCredential names (repeatable).",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=200,
            help="Number of organizations to stream per database batch (default: 200).",
        )
        parser.add_argument(
            "--include-unfunded",
            action="store_true",
            help="Include organizations without existing managed credit funding.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        del args
        dry_run: bool = bool(options["dry_run"])
        batch_size: int = int(options["batch_size"])
        include_unfunded: bool = bool(options["include_unfunded"])
        credential_names: list[str] = [
            name.strip() for name in (options["credential_names"] or []) if name.strip()
        ]
        raw_org_ids: list[str] = [
            raw.strip() for raw in (options["org_ids"] or []) if raw.strip()
        ]

        if batch_size < 1:
            raise CommandError("--batch-size must be >= 1.")

        parsed_org_ids: list[uuid.UUID] = []
        for raw in raw_org_ids:
            try:
                parsed_org_ids.append(uuid.UUID(raw))
            except ValueError as exc:
                raise CommandError(f"Invalid --org-id UUID: {raw!r}") from exc

        credentials, skipped_ee_daemon = _select_eligible_credentials(credential_names)
        if not credentials:
            self.stdout.write(
                f"Done. credentials=0 organizations=0 created=0 would_create=0 "
                f"skipped_existing=0 skipped_ee_daemon={skipped_ee_daemon} "
                f"dry_run={dry_run}"
            )
            return

        orgs_qs = _select_target_organizations(
            parsed_org_ids, include_unfunded=include_unfunded
        )

        org_count = 0
        created = 0
        would_create = 0
        skipped_existing = 0

        for org in orgs_qs.iterator(chunk_size=batch_size):
            org_count += 1
            for cred in credentials:
                changed = _ensure_org_binding(cred, org, dry_run=dry_run)
                if not changed:
                    skipped_existing += 1
                    continue
                if dry_run:
                    would_create += 1
                    self.stdout.write(f"DRY {org.id} {cred.name}")
                else:
                    created += 1
                    self.stdout.write(f"OK {org.id} {cred.name}")

        self.stdout.write(
            f"Done. credentials={len(credentials)} organizations={org_count} "
            f"created={created} would_create={would_create} "
            f"skipped_existing={skipped_existing} "
            f"skipped_ee_daemon={skipped_ee_daemon} dry_run={dry_run}"
        )
