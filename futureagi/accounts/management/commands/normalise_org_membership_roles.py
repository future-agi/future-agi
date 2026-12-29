"""Check and normalise OrganizationMembership.role strings against stored Level."""

from __future__ import annotations

from collections import Counter
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models.organization_membership import OrganizationMembership
from tfc.constants.levels import Level


def expected_org_role_for_level(level: int | None) -> str | None:
    """Return the canonical OrganizationMembership.role string for ``level``, or None."""
    if level is None:
        return None
    return Level.LEVEL_TO_ORG_STRING.get(level)


def find_mismatched_org_memberships(
    queryset=None,
    *,
    chunk_size: int = 500,
) -> tuple[list[tuple[OrganizationMembership, str]], int, int]:
    """Scan organization memberships and return ``(mismatches, scanned, unknown_level)``.

    Each entry in ``mismatches`` is ``(membership, expected_role_string)``.
    Rows with ``level=None`` or an unrecognised integer level are counted in
    ``unknown_level`` and never modified.
    """
    qs = queryset if queryset is not None else OrganizationMembership.all_objects.all()
    mismatches: list[tuple[OrganizationMembership, str]] = []
    scanned = 0
    unknown_level = 0
    for row in (
        qs.only("id", "level", "role").order_by("id").iterator(chunk_size=chunk_size)
    ):
        scanned += 1
        expected = expected_org_role_for_level(row.level)
        if expected is None:
            unknown_level += 1
            continue
        if row.role != expected:
            mismatches.append((row, expected))
    return mismatches, scanned, unknown_level


def normalise_org_membership_roles(
    *,
    apply: bool = False,
    batch_size: int = 500,
    queryset=None,
) -> dict[str, Any]:
    """Check (and optionally normalise) OrganizationMembership.role strings.

    When ``apply`` is False (default), performs a read-only check and returns
    summary counts without modifying any rows. When ``apply`` is True, updates
    mismatched rows in bounded ``batch_size`` transactions using ``bulk_update``.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    mismatches, scanned, unknown_level = find_mismatched_org_memberships(
        queryset=queryset,
        chunk_size=batch_size,
    )
    transitions: Counter[str] = Counter()
    to_update: list[OrganizationMembership] = []
    for row, expected in mismatches:
        transitions[f"{row.role}->{expected} (level={row.level})"] += 1
        if apply:
            row.role = expected
            to_update.append(row)

    updated = 0
    if apply and to_update:
        for start in range(0, len(to_update), batch_size):
            chunk = to_update[start : start + batch_size]
            with transaction.atomic():
                OrganizationMembership._base_manager.bulk_update(chunk, ["role"])
            updated += len(chunk)

    return {
        "scanned": scanned,
        "mismatched": len(mismatches),
        "updated": updated,
        "unknown_level": unknown_level,
        "by_transition": dict(sorted(transitions.items())),
    }


class Command(BaseCommand):
    help = (
        "Check or normalise OrganizationMembership.role strings to match their "
        "stored integer level. Runs in read-only dry-run mode unless --apply is passed."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Write normalised role strings to the database in batches.",
        )
        parser.add_argument(
            "--check",
            action="store_true",
            default=False,
            help="Exit with an error if any mismatched rows remain.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=500,
            help="Number of rows per bulk_update transaction (default: 500).",
        )
        parser.add_argument(
            "--active-only",
            action="store_true",
            default=False,
            help="Only scan non-deleted OrganizationMembership rows.",
        )

    def handle(self, *args, **options):
        apply_changes: bool = options["apply"]
        check_mode: bool = options["check"]
        batch_size: int = options["batch_size"]
        active_only: bool = options["active_only"]

        if batch_size < 1:
            raise CommandError("--batch-size must be at least 1")

        queryset = (
            OrganizationMembership.no_workspace_objects.filter(deleted=False)
            if active_only
            else OrganizationMembership.all_objects.all()
        )
        summary = normalise_org_membership_roles(
            apply=apply_changes,
            batch_size=batch_size,
            queryset=queryset,
        )
        mode = "APPLY" if apply_changes else "DRY-RUN"
        self.stdout.write(
            f"[{mode}] scanned={summary['scanned']} "
            f"mismatched={summary['mismatched']} "
            f"updated={summary['updated']} "
            f"unknown_level={summary['unknown_level']}"
        )
        for label, count in summary["by_transition"].items():
            self.stdout.write(f"  {label}: {count}")

        remaining = summary["mismatched"] - summary["updated"]
        if check_mode and remaining > 0:
            raise CommandError(
                f"Found {remaining} OrganizationMembership row(s) with role != level."
            )
