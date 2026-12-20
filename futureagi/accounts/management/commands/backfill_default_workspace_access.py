"""Add organization members below Admin who have no workspace to the default one.

An organization Member or Viewer (SSO-provisioned ones included) with no active
workspace membership in that organization reads nothing scoped to a workspace.
This command gives each of them an active membership in the organization's
default workspace, at the workspace role a first sign-in gives
(``APIKeyAuthentication._get_or_create_default_workspace``), through the same
``create_workspace_membership`` service. It never creates a default workspace:
an organization without one is skipped and counted. A member with any turned
off or soft-deleted workspace membership in the organization is skipped and
counted too (``has_removed_workspace_membership``).

The default run only counts. ``--apply`` first saves the rows it will write to
``--backup-file`` (a new file, mode 0600), each with the primary key and role it
will be written with, then writes them in batches, one transaction per batch.
``--rollback-file`` removes exactly those rows again, by primary key, and only
while each is still as written (counts only unless ``--apply`` is also given).
The output is counts only: no email, name or id is ever printed, and the backup
file is never printed.
"""

import json
import os
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import reduce
from operator import or_

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.workspace_membership import (
    create_workspace_membership,
    has_removed_workspace_membership,
    removed_workspace_membership_pairs,
)
from accounts.utils import lock_account_and_membership
from tfc.constants.levels import Level
from tfc.routers import force_primary

BACKUP_FORMAT = 2
DEFAULT_BATCH_SIZE = 50
# A batch holds its members' account and membership row locks until it
# commits, so its size is bounded.
MAX_BATCH_SIZE = 1000

DRY_RUN_LINE = "Dry run, nothing written."
APPLY_LINE = "Applying. The rows to write were saved to the backup file first."
ROLLBACK_DRY_RUN_LINE = "Rollback dry run, nothing removed."
ROLLBACK_APPLY_LINE = "Rollback applying."
MODE_LINES = frozenset(
    {DRY_RUN_LINE, APPLY_LINE, ROLLBACK_DRY_RUN_LINE, ROLLBACK_APPLY_LINE}
)

CHECKED = "active organization memberships checked"
ADMIN_OR_ABOVE = "at Admin or above (not changed)"
IN_A_WORKSPACE = "below Admin, already in a workspace (skipped)"
EARLIER_ROW = "below Admin, earlier row in the default workspace kept (skipped)"
EARLIER_REMOVAL = "below Admin, earlier removal from a workspace kept (skipped)"
NO_DEFAULT_PAIRS = "below Admin, organization has no default workspace (skipped)"
NO_DEFAULT_ORGS = "organizations with no default workspace (skipped)"
LEGACY_ONLY = "active accounts with no membership row for their organization"
TO_ADD = "memberships to add"
TO_ADD_ORGS = "organizations with memberships to add"
PLAN_LABELS = (
    CHECKED,
    ADMIN_OR_ABOVE,
    IN_A_WORKSPACE,
    EARLIER_ROW,
    EARLIER_REMOVAL,
    NO_DEFAULT_PAIRS,
    NO_DEFAULT_ORGS,
    LEGACY_ONLY,
)

WRITTEN = "memberships written"
CHANGED_SINCE_COUNT = "skipped at write time, changed since the count"
CONFLICT = "skipped at write time, added by another writer"
APPLY_LABELS = (WRITTEN, CHANGED_SINCE_COUNT, CONFLICT)

ROLLBACK_LISTED = "rows listed in the backup file"
ROLLBACK_MATCHED = "listed rows still as written"
ROLLBACK_DELETED = "rows removed"
ROLLBACK_KEPT = "listed rows kept (not found or changed since)"

ORG_BUCKETS = ((1, "1"), (5, "2-5"), (20, "6-20"), (100, "21-100"))
LARGEST_BUCKET = "over 100"
BUCKET_NAMES = (*(name for _, name in ORG_BUCKETS), LARGEST_BUCKET)


def org_role_label(name):
    return f"{TO_ADD}, organization role {name}"


def workspace_role_label(role):
    return f"{TO_ADD}, workspace role {role}"


def bucket_label(name):
    return f"organizations with {name} to add"


@dataclass(frozen=True)
class _Pair:
    membership_id: uuid.UUID
    user_id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    org_level: int
    # Chosen before the write and saved to the backup file first, so that a
    # rollback removes this exact row and no other.
    row_id: uuid.UUID
    role: str


def _workspace_role(org_level):
    """The workspace role a first sign-in gives at ``org_level``."""
    return Level.to_ws_role(Level.get_default_ws_level(org_level))


def _bucket(count):
    for upper, name in ORG_BUCKETS:
        if count <= upper:
            return name
    return LARGEST_BUCKET


def _default_workspace_ids():
    """Organization id -> id of its active default workspace."""
    workspaces = Workspace.no_workspace_objects.filter(is_default=True, is_active=True)
    return dict(workspaces.values_list("organization_id", "id"))


def _pairs_in_a_workspace():
    """(user id, organization id) of every active workspace membership.

    The same test as the workspace fallback in authentication
    (``APIKeyAuthentication`` in ``accounts/authentication.py``).
    """
    memberships = WorkspaceMembership.no_workspace_objects.filter(
        is_active=True, workspace__is_active=True
    )
    return set(memberships.values_list("user_id", "workspace__organization_id"))


def _default_workspace_rows():
    """(workspace id, user id) of every default-workspace row, in any state.

    ``(workspace, user)`` is unique whatever ``deleted`` or ``is_active`` hold,
    so an earlier row blocks a new one. Such a row is an earlier removal and is
    left as it is.
    """
    rows = WorkspaceMembership._base_manager.filter(workspace__is_default=True)
    return set(rows.values_list("workspace_id", "user_id"))


def _legacy_only_accounts():
    """Active accounts whose organization link has no membership row at all.

    Authentication reads their level from ``User.organization_role``. They are
    outside the target set and are counted only.
    """
    any_membership = OrganizationMembership._base_manager.filter(
        user_id=OuterRef("pk"), organization_id=OuterRef("organization_id")
    )
    accounts = User.objects.filter(is_active=True, organization__isnull=False)
    return accounts.filter(~Exists(any_membership)).count()


def _plan():
    """Return the pairs to write and the counts of everything checked."""
    counts: Counter[str] = Counter()
    pairs = []
    defaults = _default_workspace_ids()
    in_a_workspace = _pairs_in_a_workspace()
    default_rows = _default_workspace_rows()
    removed = removed_workspace_membership_pairs()
    orgs_without_default = set()
    active = OrganizationMembership.no_workspace_objects.filter(
        is_active=True, user__is_active=True
    )
    memberships = active.only("id", "user", "organization", "level", "role")
    ordered = memberships.order_by("organization_id", "user_id")
    for membership in ordered.iterator(chunk_size=2000):
        counts[CHECKED] += 1
        org_level = membership.level_or_legacy
        if org_level >= Level.ADMIN:
            counts[ADMIN_OR_ABOVE] += 1
            continue
        if (membership.user_id, membership.organization_id) in in_a_workspace:
            counts[IN_A_WORKSPACE] += 1
            continue
        workspace_id = defaults.get(membership.organization_id)
        if workspace_id is None:
            counts[NO_DEFAULT_PAIRS] += 1
            orgs_without_default.add(membership.organization_id)
            continue
        if (workspace_id, membership.user_id) in default_rows:
            counts[EARLIER_ROW] += 1
            continue
        # A member turned off in any workspace here is not added back.
        if (membership.user_id, membership.organization_id) in removed:
            counts[EARLIER_REMOVAL] += 1
            continue
        pairs.append(
            _Pair(
                membership_id=membership.id,
                user_id=membership.user_id,
                organization_id=membership.organization_id,
                workspace_id=workspace_id,
                org_level=org_level,
                row_id=uuid.uuid4(),
                role=_workspace_role(org_level),
            )
        )
    counts[NO_DEFAULT_ORGS] = len(orgs_without_default)
    counts[LEGACY_ONLY] = _legacy_only_accounts()
    return pairs, counts


def _plan_lines(pairs, counts):
    lines = [(label, counts[label]) for label in PLAN_LABELS]
    lines.append((TO_ADD, len(pairs)))
    by_org_role = Counter(Level.to_org_string(pair.org_level) for pair in pairs)
    for name in sorted(by_org_role):
        lines.append((org_role_label(name), by_org_role[name]))
    by_ws_role = Counter(pair.role for pair in pairs)
    for role in sorted(by_ws_role):
        lines.append((workspace_role_label(role), by_ws_role[role]))
    per_org = Counter(pair.organization_id for pair in pairs)
    lines.append((TO_ADD_ORGS, len(per_org)))
    by_bucket = Counter(_bucket(count) for count in per_org.values())
    for name in BUCKET_NAMES:
        lines.append((bucket_label(name), by_bucket[name]))
    return lines


def _write_one(pair):
    """Write one planned membership after checking it again; return its label.

    Sign-ins keep auto-joining members while this runs, so every condition of
    the plan is read again inside the batch transaction. The account row and
    then the organization membership row are locked before those reads, in the
    order invite acceptance and role updates take, so a change by one of those
    paths either commits before the reads or waits until this batch commits.
    The membership is locked FOR NO KEY UPDATE, so a sign-in's foreign key
    check on it does not wait on that lock.
    """
    user = User.objects.filter(pk=pair.user_id).first()
    if user is None:
        return CHANGED_SINCE_COUNT
    membership = lock_account_and_membership(pair.organization_id, user, no_key=True)
    if (
        membership is None
        or membership.pk != pair.membership_id
        or not membership.is_active
        # Read after the lock; the lock does not keep the account row.
        or not User.objects.filter(pk=pair.user_id, is_active=True).exists()
    ):
        return CHANGED_SINCE_COUNT
    org_level = membership.level_or_legacy
    # The backup file holds the planned role; no other role is written.
    if org_level >= Level.ADMIN or _workspace_role(org_level) != pair.role:
        return CHANGED_SINCE_COUNT
    workspace = Workspace.no_workspace_objects.filter(
        pk=pair.workspace_id,
        organization_id=pair.organization_id,
        is_default=True,
        is_active=True,
    ).first()
    if workspace is None:
        return CHANGED_SINCE_COUNT
    in_a_workspace = WorkspaceMembership.no_workspace_objects.filter(
        user_id=pair.user_id,
        workspace__organization_id=pair.organization_id,
        workspace__is_active=True,
        is_active=True,
    ).exists()
    earlier_row = WorkspaceMembership._base_manager.filter(
        workspace=workspace, user_id=pair.user_id
    ).exists()
    if (
        in_a_workspace
        or earlier_row
        or has_removed_workspace_membership(pair.user_id, pair.organization_id)
    ):
        return CHANGED_SINCE_COUNT
    try:
        # A savepoint, so a concurrent insert of the same row does not end
        # the batch transaction.
        with transaction.atomic():
            # Exactly what the backup file lists: the planned primary key and
            # role, no level, no invited_by and no granted_by. A rollback
            # removes the row only while all of these still hold.
            create_workspace_membership(
                workspace=workspace,
                user=user,
                role=pair.role,
                organization_membership=membership,
                id=pair.row_id,
            )
    except IntegrityError:
        return CONFLICT
    return WRITTEN


def _write_backup(path, started_at, pairs):
    """Save the rows ``--apply`` will write to a new owner-only file."""
    payload = {
        "format": BACKUP_FORMAT,
        "started_at": started_at.isoformat(),
        "rows": [
            {
                "id": str(pair.row_id),
                "user_id": str(pair.user_id),
                "organization_id": str(pair.organization_id),
                "workspace_id": str(pair.workspace_id),
                "role": pair.role,
                "level": None,
            }
            for pair in pairs
        ],
    }
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise CommandError("The backup file already exists; give a new path.") from None
    except OSError as exc:
        raise CommandError(
            f"The backup file could not be created ({type(exc).__name__})."
        ) from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        # The umask can only narrow the mode; set it exactly all the same.
        os.fchmod(handle.fileno(), 0o600)
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())


def _backup_row(row):
    """One listed row as ``(id, user id, organization id, workspace id, role)``.

    This command writes every row with no level, so any other level means the
    file is not one of its backups.
    """
    if not isinstance(row["role"], str) or row["level"] is not None:
        raise ValueError("not a listed row")
    return (
        uuid.UUID(row["id"]),
        uuid.UUID(row["user_id"]),
        uuid.UUID(row["organization_id"]),
        uuid.UUID(row["workspace_id"]),
        row["role"],
    )


def _read_backup(path):
    """Return ``(started_at, rows)`` from a backup file this command wrote."""
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        if payload.get("format") != BACKUP_FORMAT:
            raise ValueError("unknown format")
        started_at = datetime.fromisoformat(payload["started_at"])
        rows = [_backup_row(row) for row in payload["rows"]]
    except OSError as exc:
        raise CommandError(
            f"The rollback file could not be read ({type(exc).__name__})."
        ) from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise CommandError(
            "The rollback file is not a backup this command wrote."
        ) from None
    if timezone.is_naive(started_at):
        raise CommandError("The rollback file is not a backup this command wrote.")
    return started_at, rows


def _rows_as_written(started_at, rows):
    """The listed rows that are still exactly as this command wrote them.

    Each must be the very row written (the primary key chosen before the
    write), for the listed member, workspace and organization, with the role
    written and no level, still in the default workspace, active, with no
    inviter and no grantor, and created after the run started. A row whose role
    or level was changed since, or a row another writer added for the same
    member, does not match.
    """
    listed = reduce(
        or_,
        (
            Q(
                pk=row_id,
                user_id=user_id,
                workspace_id=workspace_id,
                workspace__organization_id=organization_id,
                role=role,
            )
            for row_id, user_id, organization_id, workspace_id, role in rows
        ),
    )
    return WorkspaceMembership.no_workspace_objects.filter(
        listed,
        level__isnull=True,
        workspace__is_default=True,
        invited_by__isnull=True,
        granted_by__isnull=True,
        is_active=True,
        created_at__gte=started_at,
    )


class Command(BaseCommand):
    help = (
        "Add active organization members below Admin who have no workspace "
        "membership to their organization's default workspace. Counts only "
        "unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the changes. Without it the command only counts.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help=f"Rows per transaction, at most {MAX_BATCH_SIZE}.",
        )
        parser.add_argument(
            "--backup-file",
            help=(
                "New file (mode 0600) that lists the rows --apply will write. "
                "Required with --apply."
            ),
        )
        parser.add_argument(
            "--rollback-file",
            help=(
                "Backup file of an earlier --apply. Removes the rows it lists "
                "that are still as written (counts only unless --apply)."
            ),
        )

    def handle(self, *args, **options):
        # Every read, the plan and the write-time checks included, goes to the
        # primary database the writes go to, never to a replica.
        with force_primary():
            self._handle(options)

    def _handle(self, options):
        batch_size = options["batch_size"]
        if not 1 <= batch_size <= MAX_BATCH_SIZE:
            raise CommandError(f"--batch-size must be from 1 to {MAX_BATCH_SIZE}.")
        if options["rollback_file"]:
            if options["backup_file"]:
                raise CommandError("--backup-file is not used with --rollback-file.")
            self._rollback(options["rollback_file"], options["apply"], batch_size)
            return
        if options["apply"] and not options["backup_file"]:
            raise CommandError("--backup-file is required with --apply.")
        if options["backup_file"] and not options["apply"]:
            raise CommandError("--backup-file is only used with --apply.")

        pairs, counts = _plan()
        if not options["apply"]:
            self.stdout.write(DRY_RUN_LINE)
            self._write_lines(_plan_lines(pairs, counts))
            return

        # Taken before any write: every row this run writes is created after
        # it, which is one of the checks a rollback makes.
        started_at = timezone.now()
        _write_backup(options["backup_file"], started_at, pairs)
        self.stdout.write(APPLY_LINE)
        self._write_lines(_plan_lines(pairs, counts))
        self._apply(pairs, batch_size)

    def _write_lines(self, lines):
        for label, value in lines:
            self.stdout.write(f"{label}: {value}")

    def _apply(self, pairs, batch_size):
        totals: Counter[str] = Counter()
        for number, start in enumerate(range(0, len(pairs), batch_size), start=1):
            batch_counts: Counter[str] = Counter()
            try:
                with transaction.atomic():
                    # Accounts are locked in id order, as other multi-account
                    # lockers take them.
                    batch = pairs[start : start + batch_size]
                    for pair in sorted(batch, key=lambda item: item.user_id):
                        batch_counts[_write_one(pair)] += 1
            except Exception as exc:  # noqa: BLE001 - only the class is reported
                # Any error's text can carry row values, so only its class is
                # reported, whatever failed.
                self._write_lines((label, totals[label]) for label in APPLY_LABELS)
                raise CommandError(
                    f"Batch {number} failed ({type(exc).__name__}) and was rolled "
                    "back; earlier batches are kept. Keep this backup file and "
                    "re-run with a new one."
                ) from None
            totals.update(batch_counts)
        self._write_lines((label, totals[label]) for label in APPLY_LABELS)

    def _rollback(self, path, apply, batch_size):
        started_at, rows = _read_backup(path)
        matched = 0
        deleted = 0
        label = WorkspaceMembership._meta.label
        for number, start in enumerate(range(0, len(rows), batch_size), start=1):
            batch = rows[start : start + batch_size]
            try:
                with transaction.atomic():
                    as_written = _rows_as_written(started_at, batch)
                    batch_deleted = 0
                    if not apply:
                        batch_matched = as_written.count()
                    else:
                        # Lock the matching rows first. The delete reads the
                        # rows and then removes them by primary key, so an
                        # edit committed between the two would otherwise be
                        # removed too. A row changed before the lock is taken
                        # no longer matches and is not locked.
                        for_update = as_written.select_for_update(of=("self",))
                        locked = [row.pk for row in for_update]
                        batch_matched = len(locked)
                        # A real delete, not a soft one: a soft-deleted row
                        # would still hold the (workspace, user) unique key and
                        # block the member's next auto-join.
                        locked_rows = as_written.filter(pk__in=locked)
                        _total, per_model = locked_rows.delete()
                        batch_deleted = per_model.get(label, 0)
                        # The delete's audit signal swallows its own database
                        # errors, which can leave this transaction unusable
                        # without raising. This read fails then (and confirms
                        # the delete otherwise), so a batch never reports rows
                        # removed that its commit would drop.
                        if transaction.get_rollback() or as_written.exists():
                            raise RuntimeError("rollback batch not confirmed")
            except Exception as exc:  # noqa: BLE001 - only the class is reported
                self._write_rollback_lines(apply, len(rows), matched, deleted)
                raise CommandError(
                    f"Rollback batch {number} failed ({type(exc).__name__}) and "
                    "was rolled back; earlier batches are kept. Re-run the "
                    "rollback with the same file."
                ) from None
            matched += batch_matched
            deleted += batch_deleted
        self._write_rollback_lines(apply, len(rows), matched, deleted)

    def _write_rollback_lines(self, apply, listed, matched, deleted):
        self.stdout.write(ROLLBACK_APPLY_LINE if apply else ROLLBACK_DRY_RUN_LINE)
        self._write_lines(
            [
                (ROLLBACK_LISTED, listed),
                (ROLLBACK_MATCHED, matched),
                (ROLLBACK_DELETED, deleted),
                (ROLLBACK_KEPT, listed - matched),
            ]
        )
