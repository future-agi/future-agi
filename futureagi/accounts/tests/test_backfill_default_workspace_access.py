"""The one-shot command that adds members with no workspace to the default one.

All data here is synthetic. Count assertions compare against a run taken
before the test's rows exist, so rows other tests or migrations leave behind do
not change the outcome.
"""

import io
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.management.commands import backfill_default_workspace_access as cmd
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.workspace_membership import has_removed_workspace_membership
from accounts.utils import lock_account_and_membership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

COMMAND = "backfill_default_workspace_access"
COUNT_LINE = re.compile(r"^[A-Za-z][^:]*: \d+$")
MEMBER_WS_LEVEL = Level.get_default_ws_level(Level.MEMBER)
MEMBER_WS_ROLE = Level.to_ws_role(MEMBER_WS_LEVEL)
VIEWER_WS_ROLE = Level.to_ws_role(Level.get_default_ws_level(Level.VIEWER))
STARTED = "2026-01-01T00:00:00+00:00"


def _organization(*, with_default=True):
    organization = Organization.objects.create(
        name=f"Synthetic org {uuid.uuid4().hex[:8]}"
    )
    owner = _person(organization, OrganizationRoles.OWNER, Level.OWNER)
    default = None
    if with_default:
        default = Workspace.no_workspace_objects.create(
            name="Default Workspace",
            organization=organization,
            is_default=True,
            is_active=True,
            created_by=owner,
        )
    return organization, owner, default


def _person(organization, role, level, *, active=True):
    user = User.objects.create_user(
        email=f"synthetic-{uuid.uuid4().hex[:10]}@example.com",
        password="synthetic-pass-1",
        name=f"Synthetic {uuid.uuid4().hex[:6]}",
        organization=organization,
        organization_role=role,
        is_active=active,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return user


def _join(user, workspace, role, *, active=True):
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=workspace.organization
    )
    return WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=role,
        organization_membership=membership,
        is_active=active,
    )


def _team(organization, owner):
    return Workspace.no_workspace_objects.create(
        name=f"Team {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=owner,
    )


def _run(*args):
    out = io.StringIO()
    err = io.StringIO()
    call_command(COMMAND, *args, stdout=out, stderr=err)
    assert err.getvalue() == ""
    return out.getvalue()


def _counts(text):
    """Parse the output; every line is a mode line or ``label: integer``."""
    counts = {}
    for line in text.splitlines():
        if line in cmd.MODE_LINES:
            continue
        assert COUNT_LINE.match(line), line
        label, value = line.rsplit(": ", 1)
        counts[label] = int(value)
    return counts


def _delta(after, before, label):
    return after.get(label, 0) - before.get(label, 0)


def _rows(workspace, user):
    return WorkspaceMembership._base_manager.filter(workspace=workspace, user=user)


def _backup(tmp_path, name="backup.json"):
    return str(tmp_path / name)


def _org_memberships(user, organization):
    return OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    )


def _only(monkeypatch, organization, *, after_count=None):
    """Plan only ``organization``'s pairs and return them, in the plan's order.

    Batches then hold this test's rows only. ``after_count`` runs after the
    count and before any write, as a concurrent change would.
    """
    planned = []
    plan = cmd._plan

    def only():
        pairs, counts = plan()
        mine = [pair for pair in pairs if pair.organization_id == organization.id]
        planned[:] = mine
        if after_count is not None:
            after_count()
        return list(planned), counts

    monkeypatch.setattr(cmd, "_plan", only)
    return planned


def _apply_capturing(*args):
    """Run ``--apply`` expecting a failure; return the stdout printed before it."""
    stdout = io.StringIO()
    with pytest.raises(CommandError):
        call_command(COMMAND, "--apply", *args, stdout=stdout)
    return stdout.getvalue()


def test_dry_run_writes_nothing_and_prints_only_counts():
    before = _counts(_run())
    organization, owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    viewer = _person(organization, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER)
    stored = WorkspaceMembership._base_manager.count()

    out = _run()

    assert WorkspaceMembership._base_manager.count() == stored
    for value in (
        member.email,
        viewer.email,
        owner.email,
        member.name,
        viewer.name,
        str(member.id),
        str(viewer.id),
        str(owner.id),
        str(organization.id),
        organization.name,
        str(default.id),
    ):
        assert value not in out
    assert out.splitlines()[0] == cmd.DRY_RUN_LINE
    after = _counts(out)
    assert _delta(after, before, cmd.TO_ADD) == 2
    assert _delta(after, before, cmd.org_role_label("Member")) == 1
    assert _delta(after, before, cmd.org_role_label("Viewer")) == 1
    assert _delta(after, before, cmd.workspace_role_label(MEMBER_WS_ROLE)) == 1
    assert _delta(after, before, cmd.workspace_role_label(VIEWER_WS_ROLE)) == 1
    assert _delta(after, before, cmd.ADMIN_OR_ABOVE) == 1
    assert _delta(after, before, cmd.TO_ADD_ORGS) == 1
    assert _delta(after, before, cmd.bucket_label("2-5")) == 1


def test_apply_adds_exactly_the_missing_memberships(tmp_path):
    organization, owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    viewer = _person(organization, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER)
    stored = WorkspaceMembership._base_manager.count()

    counts = _counts(_run("--apply", "--backup-file", _backup(tmp_path)))

    added = WorkspaceMembership._base_manager.count() - stored
    assert added == counts[cmd.WRITTEN]
    assert counts[cmd.CONFLICT] == 0
    for user, role in ((member, MEMBER_WS_ROLE), (viewer, VIEWER_WS_ROLE)):
        row = _rows(default, user).get()
        assert row.is_active is True
        assert row.deleted is False
        # The role a first sign-in gives at this organization level.
        assert row.role == role
        assert row.level is None
        assert row.invited_by_id is None
        assert row.granted_by_id is None
        org_membership = OrganizationMembership.no_workspace_objects.get(
            user=user, organization=organization
        )
        assert row.organization_membership == org_membership
    assert not _rows(default, owner).exists()


def test_a_second_apply_adds_nothing(tmp_path):
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _run("--apply", "--backup-file", _backup(tmp_path, "first.json"))
    stored = WorkspaceMembership._base_manager.count()

    second = _backup(tmp_path, "second.json")
    counts = _counts(_run("--apply", "--backup-file", second))

    assert WorkspaceMembership._base_manager.count() == stored
    assert counts[cmd.TO_ADD] == 0
    assert counts[cmd.WRITTEN] == 0
    assert _rows(default, member).count() == 1
    with open(second, encoding="utf-8") as handle:
        assert json.load(handle)["rows"] == []


def test_admins_owners_and_members_in_a_workspace_are_untouched(tmp_path):
    before = _counts(_run())
    organization, owner, default = _organization()
    team = _team(organization, owner)
    admin = _person(organization, OrganizationRoles.ADMIN, Level.ADMIN)
    legacy_admin = _person(organization, OrganizationRoles.ADMIN, None)
    in_team = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _join(in_team, team, OrganizationRoles.WORKSPACE_MEMBER)
    in_default = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _join(in_default, default, OrganizationRoles.WORKSPACE_VIEWER)
    inactive = _person(
        organization, OrganizationRoles.MEMBER, Level.MEMBER, active=False
    )
    removed = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _join(removed, default, OrganizationRoles.WORKSPACE_MEMBER, active=False)

    after = _counts(_run())
    _run("--apply", "--backup-file", _backup(tmp_path))

    assert _delta(after, before, cmd.ADMIN_OR_ABOVE) == 3
    assert _delta(after, before, cmd.IN_A_WORKSPACE) == 2
    assert _delta(after, before, cmd.EARLIER_ROW) == 1
    assert _delta(after, before, cmd.TO_ADD) == 0
    for user in (owner, admin, legacy_admin, in_team, inactive):
        assert not _rows(default, user).exists()
    assert _rows(team, in_team).get().role == OrganizationRoles.WORKSPACE_MEMBER
    kept = _rows(default, in_default).get()
    assert kept.role == OrganizationRoles.WORKSPACE_VIEWER
    # An earlier removal is not undone.
    assert _rows(default, removed).get().is_active is False


def test_older_rows_that_read_below_admin_are_added(tmp_path):
    organization, _owner, default = _organization()
    # Level 8 stored with a workspace role string reads as Member.
    stored_pair = _person(organization, OrganizationRoles.WORKSPACE_ADMIN, Level.ADMIN)
    legacy_viewer = _person(organization, OrganizationRoles.MEMBER_VIEW_ONLY, None)

    _run("--apply", "--backup-file", _backup(tmp_path))

    assert _rows(default, stored_pair).get().role == MEMBER_WS_ROLE
    assert _rows(default, legacy_viewer).get().role == VIEWER_WS_ROLE


def test_an_organization_without_a_default_workspace_is_skipped_and_counted(tmp_path):
    before = _counts(_run())
    organization, owner, _default = _organization(with_default=False)
    team = _team(organization, owner)
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)

    after = _counts(_run())
    _run("--apply", "--backup-file", _backup(tmp_path))

    assert _delta(after, before, cmd.NO_DEFAULT_ORGS) == 1
    assert _delta(after, before, cmd.NO_DEFAULT_PAIRS) == 1
    assert _delta(after, before, cmd.TO_ADD) == 0
    assert not Workspace.no_workspace_objects.filter(
        organization=organization, is_default=True
    ).exists()
    assert not _rows(team, member).exists()
    assert not WorkspaceMembership._base_manager.filter(user=member).exists()


def test_rollback_removes_exactly_the_written_rows(tmp_path):
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    viewer = _person(organization, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER)
    earlier = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    earlier_row = _join(earlier, default, OrganizationRoles.WORKSPACE_MEMBER)
    backup = _backup(tmp_path)
    _run("--apply", "--backup-file", backup)
    with open(backup, encoding="utf-8") as handle:
        payload = json.load(handle)
    written = len(payload["rows"])
    # A file that also lists a row this command did not write, with its real
    # primary key and role, so only its creation before the run keeps it.
    payload["rows"].append(
        {
            "id": str(earlier_row.pk),
            "user_id": str(earlier.id),
            "organization_id": str(organization.id),
            "workspace_id": str(default.id),
            "role": earlier_row.role,
            "level": None,
        }
    )
    listed = str(tmp_path / "listed.json")
    with open(listed, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)

    dry = _counts(_run("--rollback-file", listed))
    assert dry[cmd.ROLLBACK_MATCHED] == written
    assert dry[cmd.ROLLBACK_DELETED] == 0
    assert _rows(default, member).exists()

    out = _run("--rollback-file", listed, "--apply")

    counts = _counts(out)
    assert counts[cmd.ROLLBACK_LISTED] == written + 1
    assert counts[cmd.ROLLBACK_DELETED] == written
    assert counts[cmd.ROLLBACK_KEPT] == 1
    # Removed for real, so a later auto-join can add the member again.
    assert not _rows(default, member).exists()
    assert not _rows(default, viewer).exists()
    assert _rows(default, earlier).get().is_active is True
    for value in (member.email, str(member.id), str(organization.id)):
        assert value not in out


def test_rollback_keeps_a_row_changed_since(tmp_path):
    organization, owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    regranted = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    backup = _backup(tmp_path)
    _run("--apply", "--backup-file", backup)
    _rows(default, regranted).update(granted_by=owner)

    counts = _counts(_run("--rollback-file", backup, "--apply"))

    assert counts[cmd.ROLLBACK_KEPT] == 1
    assert not _rows(default, member).exists()
    assert _rows(default, regranted).exists()


def test_backup_file_is_owner_only_and_never_overwritten(tmp_path):
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    backup = _backup(tmp_path)

    out = _run("--apply", "--backup-file", backup)

    assert os.stat(backup).st_mode & 0o777 == 0o600
    assert str(member.id) not in out
    with open(backup, encoding="utf-8") as handle:
        rows = json.load(handle)["rows"]
    listed = next(row for row in rows if row["user_id"] == str(member.id))
    written = _rows(default, member).get()
    # The primary key and role were saved before the write and match it.
    assert listed == {
        "id": str(written.pk),
        "user_id": str(member.id),
        "organization_id": str(organization.id),
        "workspace_id": str(default.id),
        "role": written.role,
        "level": None,
    }
    later = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    with pytest.raises(CommandError):
        _run("--apply", "--backup-file", backup)
    assert not _rows(default, later).exists()


def test_write_errors_are_reported_without_row_values(tmp_path, monkeypatch):
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    detail = f"Key (user_id)=({member.id}) {member.email} {organization.id}"
    values = (str(member.id), member.email, str(organization.id))

    def conflict(**kwargs):
        raise IntegrityError(detail)

    monkeypatch.setattr(cmd, "create_workspace_membership", conflict)
    out = _run("--apply", "--backup-file", _backup(tmp_path, "conflict.json"))
    assert _counts(out)[cmd.CONFLICT] >= 1
    for value in values:
        assert value not in out

    def broken(**kwargs):
        raise RuntimeError(detail)

    monkeypatch.setattr(cmd, "create_workspace_membership", broken)
    stdout = io.StringIO()
    with pytest.raises(CommandError) as raised:
        call_command(
            COMMAND,
            "--apply",
            "--backup-file",
            _backup(tmp_path, "broken.json"),
            stdout=stdout,
        )
    _counts(stdout.getvalue())
    for value in values:
        assert value not in str(raised.value)
        assert value not in stdout.getvalue()
    assert not _rows(default, member).exists()


def test_apply_needs_a_backup_file():
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)

    with pytest.raises(CommandError):
        _run("--apply")

    assert not _rows(default, member).exists()


def _listed_row(**changes):
    row = {
        "id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "organization_id": str(uuid.uuid4()),
        "workspace_id": str(uuid.uuid4()),
        "role": MEMBER_WS_ROLE,
        "level": None,
    }
    row.update(changes)
    return row


@pytest.mark.parametrize(
    "payload",
    [
        {"rows": []},
        # The first file shape: no primary key, role or level per row.
        {
            "format": 1,
            "started_at": STARTED,
            "rows": [
                {
                    "user_id": str(uuid.uuid4()),
                    "organization_id": str(uuid.uuid4()),
                    "workspace_id": str(uuid.uuid4()),
                }
            ],
        },
        {"format": 2, "started_at": STARTED, "rows": [_listed_row(id=None)]},
        {"format": 2, "started_at": STARTED, "rows": [_listed_row(level=3)]},
        {"format": 2, "started_at": STARTED, "rows": [_listed_row(role=None)]},
    ],
)
def test_a_rollback_file_of_another_shape_is_refused(tmp_path, payload):
    other = tmp_path / "other.json"
    other.write_text(json.dumps(payload), encoding="utf-8")
    stored = WorkspaceMembership._base_manager.count()

    with pytest.raises(CommandError):
        _run("--rollback-file", str(other), "--apply")

    assert WorkspaceMembership._base_manager.count() == stored


def test_rollback_keeps_a_row_whose_role_or_level_was_changed_in_place(
    tmp_path, monkeypatch
):
    organization, _owner, default = _organization()
    untouched = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    role_changed = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    level_changed = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _only(monkeypatch, organization)
    backup = _backup(tmp_path)
    _run("--apply", "--backup-file", backup)
    assert MEMBER_WS_ROLE != VIEWER_WS_ROLE
    # An admin's edit in place sets no inviter and no grantor.
    _rows(default, role_changed).update(role=VIEWER_WS_ROLE)
    _rows(default, level_changed).update(level=MEMBER_WS_LEVEL)

    counts = _counts(_run("--rollback-file", backup, "--apply"))

    assert counts[cmd.ROLLBACK_LISTED] == 3
    assert counts[cmd.ROLLBACK_DELETED] == 1
    assert counts[cmd.ROLLBACK_KEPT] == 2
    assert not _rows(default, untouched).exists()
    assert _rows(default, role_changed).get().role == VIEWER_WS_ROLE
    assert _rows(default, level_changed).get().level == MEMBER_WS_LEVEL


def test_rollback_never_removes_a_row_another_writer_added(tmp_path, monkeypatch):
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _only(monkeypatch, organization)
    backup = _backup(tmp_path)
    _run("--apply", "--backup-file", backup)
    with open(backup, encoding="utf-8") as handle:
        started_at = datetime.fromisoformat(json.load(handle)["started_at"])
    written = _rows(default, member).get()
    # The member is removed, and another writer adds them again after the run
    # started: same member, workspace and role, no level, inviter or grantor.
    _rows(default, member).delete()
    again = _join(member, default, written.role)
    assert again.pk != written.pk
    assert again.created_at >= started_at
    assert again.level is None
    assert again.invited_by_id is None
    assert again.granted_by_id is None

    counts = _counts(_run("--rollback-file", backup, "--apply"))

    assert counts[cmd.ROLLBACK_LISTED] == 1
    assert counts[cmd.ROLLBACK_DELETED] == 0
    assert counts[cmd.ROLLBACK_KEPT] == 1
    assert _rows(default, member).get().pk == again.pk


ROW_CHECKS = ("is_active", "deleted", "invited_by", "granted_by", "role", "level")


@pytest.mark.parametrize("check", [*ROW_CHECKS, "is_default", "organization"])
def test_each_rollback_check_keeps_a_changed_row(tmp_path, monkeypatch, check):
    organization, owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _only(monkeypatch, organization)
    backup = _backup(tmp_path)
    _run("--apply", "--backup-file", backup)
    rows = _rows(default, member)
    written = rows.get()
    changed = {
        "is_active": False,
        "deleted": True,
        "invited_by": owner,
        "granted_by": owner,
        "role": VIEWER_WS_ROLE,
        "level": MEMBER_WS_LEVEL,
    }
    rollback_file = backup
    if check in ROW_CHECKS:
        rows.update(**{check: changed[check]})
    elif check == "is_default":
        Workspace.no_workspace_objects.filter(pk=default.pk).update(is_default=False)
    else:
        other, _other_owner, _other_default = _organization()
        with open(backup, encoding="utf-8") as handle:
            payload = json.load(handle)
        payload["rows"][0]["organization_id"] = str(other.id)
        rollback_file = str(tmp_path / "other-organization.json")
        with open(rollback_file, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    kept = _counts(_run("--rollback-file", rollback_file, "--apply"))

    assert kept[cmd.ROLLBACK_LISTED] == 1
    assert kept[cmd.ROLLBACK_DELETED] == 0
    assert kept[cmd.ROLLBACK_KEPT] == 1
    assert rows.get().pk == written.pk

    # With the change undone, the same backup removes the row.
    if check in ROW_CHECKS:
        rows.update(**{check: getattr(written, check)})
    elif check == "is_default":
        Workspace.no_workspace_objects.filter(pk=default.pk).update(is_default=True)
    removed = _counts(_run("--rollback-file", backup, "--apply"))

    assert removed[cmd.ROLLBACK_DELETED] == 1
    assert not rows.exists()


def test_a_conflict_on_one_row_keeps_the_rest_of_its_batch(tmp_path, monkeypatch):
    organization, _owner, default = _organization()
    one = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    two = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    planned = _only(monkeypatch, organization)
    create = cmd.create_workspace_membership

    def racing(**kwargs):
        # Another writer adds the first pair's row after the write-time
        # re-check, so the real insert fails on the (workspace, user) key.
        # It is the first pair, so without the per-row savepoint the failed
        # insert would end the batch transaction before the second pair.
        if kwargs["user"].pk == planned[0].user_id:
            WorkspaceMembership.no_workspace_objects.create(
                workspace=kwargs["workspace"],
                user=kwargs["user"],
                role=kwargs["role"],
                organization_membership=kwargs["organization_membership"],
            )
        return create(**kwargs)

    monkeypatch.setattr(cmd, "create_workspace_membership", racing)
    out = _run("--apply", "--batch-size", "2", "--backup-file", _backup(tmp_path))

    counts = _counts(out)
    assert len(planned) == 2
    assert counts[cmd.CONFLICT] == 1
    assert counts[cmd.WRITTEN] == 1
    second = one if planned[1].user_id == one.pk else two
    assert _rows(default, second).get().pk == planned[1].row_id


def _fail_on_second_pair(monkeypatch, planned):
    create = cmd.create_workspace_membership

    def failing(**kwargs):
        if kwargs["user"].pk == planned[1].user_id:
            raise RuntimeError("synthetic failure")
        return create(**kwargs)

    monkeypatch.setattr(cmd, "create_workspace_membership", failing)


def test_a_failed_batch_writes_none_of_its_rows(tmp_path, monkeypatch):
    organization, _owner, default = _organization()
    one = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    two = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    planned = _only(monkeypatch, organization)
    _fail_on_second_pair(monkeypatch, planned)

    out = _apply_capturing("--batch-size", "2", "--backup-file", _backup(tmp_path))

    assert len(planned) == 2
    assert _counts(out)[cmd.WRITTEN] == 0
    # The first pair's insert went through and was rolled back with the batch.
    assert not _rows(default, one).exists()
    assert not _rows(default, two).exists()


def test_batches_before_a_failed_one_are_kept(tmp_path, monkeypatch):
    organization, _owner, default = _organization()
    _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    planned = _only(monkeypatch, organization)
    _fail_on_second_pair(monkeypatch, planned)

    out = _apply_capturing("--batch-size", "1", "--backup-file", _backup(tmp_path))

    assert len(planned) == 2
    assert f"{cmd.WRITTEN}: 1" in out.splitlines()
    _counts(out)
    kept = WorkspaceMembership._base_manager.get(pk=planned[0].row_id)
    assert kept.user_id == planned[0].user_id
    assert not WorkspaceMembership._base_manager.filter(
        workspace=default, user_id=planned[1].user_id
    ).exists()


def _by_pk(pk):
    return WorkspaceMembership._base_manager.filter(pk=pk)


def test_a_retry_runs_rows_are_not_removed_by_the_first_runs_rollback(
    tmp_path, monkeypatch
):
    organization, _owner, _default = _organization()
    _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    planned = _only(monkeypatch, organization)
    create = cmd.create_workspace_membership
    _fail_on_second_pair(monkeypatch, planned)
    first = _backup(tmp_path, "first.json")
    _apply_capturing("--batch-size", "1", "--backup-file", first)
    first_pairs = list(planned)
    # The retry, with the failure gone and a new backup file, writes the
    # second pair under a new primary key, after the first run started.
    monkeypatch.setattr(cmd, "create_workspace_membership", create)
    retry_file = _backup(tmp_path, "retry.json")
    retry = _counts(_run("--apply", "--backup-file", retry_file))
    assert retry[cmd.WRITTEN] == 1
    assert [pair.user_id for pair in planned] == [first_pairs[1].user_id]
    retry_row_id = planned[0].row_id
    assert retry_row_id != first_pairs[1].row_id

    counts = _counts(_run("--rollback-file", first, "--apply"))

    assert counts[cmd.ROLLBACK_LISTED] == 2
    assert counts[cmd.ROLLBACK_DELETED] == 1
    assert counts[cmd.ROLLBACK_KEPT] == 1
    assert not _by_pk(first_pairs[0].row_id).exists()
    assert _by_pk(retry_row_id).exists()


def _lock_positions(queries, model, clause):
    """Positions of the captured statements that lock rows of ``model``."""
    table = f'"{model._meta.db_table}"'
    return [
        i
        for i, query in enumerate(queries.captured_queries)
        if table in query["sql"] and clause in query["sql"]
    ]


def _statement_positions(queries, prefix):
    return [
        i
        for i, query in enumerate(queries.captured_queries)
        if query["sql"].startswith(prefix)
    ]


def test_apply_locks_account_then_membership_before_insert(tmp_path, monkeypatch):
    organization, _owner, _default = _organization()
    _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _only(monkeypatch, organization)

    with CaptureQueriesContext(connection) as queries:
        counts = _counts(_run("--apply", "--backup-file", _backup(tmp_path)))

    sql = [query["sql"] for query in queries.captured_queries]
    # The account row, then the organization membership row, both FOR NO KEY
    # UPDATE. A plain FOR UPDATE on the membership would make a sign-in's key
    # check wait on the batch.
    account = _lock_positions(queries, User, "FOR NO KEY UPDATE")
    membership = _lock_positions(queries, OrganizationMembership, "FOR NO KEY UPDATE")
    plain = _lock_positions(queries, OrganizationMembership, "FOR UPDATE")
    table = WorkspaceMembership._meta.db_table
    inserts = _statement_positions(queries, f'INSERT INTO "{table}"')
    assert counts[cmd.WRITTEN] == 1
    assert account, sql
    assert membership, sql
    assert not plain, sql
    assert inserts, sql
    assert account[0] < membership[0] < inserts[0], sql


def test_rollback_locks_the_rows_before_removing_them(tmp_path, monkeypatch):
    organization, _owner, _default = _organization()
    _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _only(monkeypatch, organization)
    backup = _backup(tmp_path)
    _run("--apply", "--backup-file", backup)

    with CaptureQueriesContext(connection) as queries:
        counts = _counts(_run("--rollback-file", backup, "--apply"))

    sql = [query["sql"] for query in queries.captured_queries]
    locks = _lock_positions(queries, WorkspaceMembership, "FOR UPDATE")
    table = WorkspaceMembership._meta.db_table
    deletes = _statement_positions(queries, f'DELETE FROM "{table}"')
    assert counts[cmd.ROLLBACK_DELETED] == 1
    assert locks, sql
    assert deletes, sql
    assert locks[0] < deletes[0], sql


THREAD_TIMEOUT_S = 30


def _run_in_thread(target):
    """Run ``target`` on its own database connection; return its outcome."""
    outcome = {}

    def runner():
        try:
            outcome["value"] = target()
        except Exception as exc:  # noqa: BLE001 - surfaced to the test thread
            outcome["error"] = exc
        finally:
            connection.close()

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    return thread, outcome


def _command_in_thread(*args):
    def command():
        out = io.StringIO()
        call_command(COMMAND, *args, stdout=out)
        return out.getvalue()

    return _run_in_thread(command)


def _apply_in_thread(backup):
    return _command_in_thread("--apply", "--backup-file", backup)


def _wait_for_a_lock_waiter(timeout=THREAD_TIMEOUT_S):
    """Poll, on the test's own connection, until a session waits on a lock."""
    deadline = time.monotonic() + timeout
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return True
            time.sleep(0.05)
    return False


@pytest.mark.django_db(transaction=True)
def test_a_sign_in_beside_the_batch_does_not_deadlock(tmp_path, monkeypatch):
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    org_membership = _org_memberships(member, organization).get()
    planned = _only(monkeypatch, organization)
    create = cmd.create_workspace_membership
    locked = threading.Event()
    release_apply = threading.Event()
    key_held = threading.Event()
    release_sign_in = threading.Event()
    table = OrganizationMembership._meta.db_table

    def paused(**kwargs):
        # The batch holds the account and membership locks and has read
        # everything again; its insert is next.
        locked.set()
        release_apply.wait(THREAD_TIMEOUT_S)
        return create(**kwargs)

    def sign_in():
        # A first sign-in auto-joins the same member: its insert takes the
        # (workspace, user) key, then its foreign key check takes FOR KEY
        # SHARE on the organization membership row.
        with transaction.atomic():
            row = WorkspaceMembership.no_workspace_objects.create(
                user=member,
                workspace=default,
                role=MEMBER_WS_ROLE,
                organization_membership=org_membership,
            )
            with connection.cursor() as cursor:
                cursor.execute(
                    f'SELECT 1 FROM "{table}" WHERE id = %s::uuid FOR KEY SHARE',
                    [str(org_membership.pk)],
                )
            key_held.set()
            release_sign_in.wait(THREAD_TIMEOUT_S)
        return row.pk

    monkeypatch.setattr(cmd, "create_workspace_membership", paused)
    signing_in = None
    applying, apply_outcome = _apply_in_thread(_backup(tmp_path))
    try:
        assert locked.wait(THREAD_TIMEOUT_S), apply_outcome
        signing_in, sign_in_outcome = _run_in_thread(sign_in)
        held_beside_batch = key_held.wait(THREAD_TIMEOUT_S)
        release_apply.set()
        # The batch's insert now waits on the sign-in's uncommitted key.
        insert_waited = _wait_for_a_lock_waiter()
        applying.join(0.5)
        waited_for_commit = applying.is_alive()
    finally:
        release_apply.set()
        release_sign_in.set()
        applying.join(THREAD_TIMEOUT_S)
        if signing_in is not None:
            signing_in.join(THREAD_TIMEOUT_S)

    assert not applying.is_alive(), "the batch did not finish"
    assert not signing_in.is_alive(), "the sign-in did not finish"
    # Neither side failed, with a deadlock or anything else.
    assert "error" not in apply_outcome, apply_outcome.get("error")
    assert "error" not in sign_in_outcome, sign_in_outcome.get("error")
    assert held_beside_batch, "the sign-in's key check waited on the batch"
    assert insert_waited, "the batch's insert never waited on the sign-in"
    assert waited_for_commit, apply_outcome
    # The batch finished once the sign-in committed, and kept its row.
    counts = _counts(apply_outcome["value"])
    assert counts[cmd.CONFLICT] == 1
    assert counts[cmd.WRITTEN] == 0
    row = _rows(default, member).get()
    assert row.pk == sign_in_outcome["value"]
    assert row.pk != planned[0].row_id


@pytest.mark.django_db(transaction=True)
def test_a_role_change_committed_before_the_write_is_skipped(tmp_path, monkeypatch):
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    planned = _only(monkeypatch, organization)
    changed = threading.Event()
    release_change = threading.Event()

    def role_change():
        # An admin promotes the member, with the locks a role update takes
        # (the account row, then the membership row FOR UPDATE), and commits
        # only when released.
        with transaction.atomic():
            row = lock_account_and_membership(
                organization, User.objects.get(pk=member.pk)
            )
            OrganizationMembership.no_workspace_objects.filter(pk=row.pk).update(
                role=OrganizationRoles.ADMIN, level=Level.ADMIN
            )
            changed.set()
            release_change.wait(THREAD_TIMEOUT_S)

    applying = None
    changing, change_outcome = _run_in_thread(role_change)
    try:
        assert changed.wait(THREAD_TIMEOUT_S), change_outcome
        # The count reads the committed Member level and plans the row; the
        # write then waits on the role change's account lock.
        applying, apply_outcome = _apply_in_thread(_backup(tmp_path))
        blocked = _wait_for_a_lock_waiter()
        applying.join(0.5)
        waited = applying.is_alive()
    finally:
        release_change.set()
        changing.join(THREAD_TIMEOUT_S)
        if applying is not None:
            applying.join(THREAD_TIMEOUT_S)

    assert not changing.is_alive(), "the role change did not finish"
    assert not applying.is_alive(), "the batch did not finish"
    assert "error" not in change_outcome, change_outcome.get("error")
    assert "error" not in apply_outcome, apply_outcome.get("error")
    assert blocked, "the batch never waited on the role change"
    assert waited, apply_outcome
    assert len(planned) == 1
    assert planned[0].role == MEMBER_WS_ROLE
    counts = _counts(apply_outcome["value"])
    assert counts[cmd.WRITTEN] == 0
    assert counts[cmd.CHANGED_SINCE_COUNT] == 1
    assert not _rows(default, member).exists()


@pytest.mark.django_db(transaction=True)
def test_an_admin_edit_racing_the_rollback_is_kept(tmp_path, monkeypatch):
    organization, _owner, default = _organization()
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _only(monkeypatch, organization)
    backup = _backup(tmp_path)
    _run("--apply", "--backup-file", backup)
    written = _rows(default, member).get()
    edited = threading.Event()
    release_edit = threading.Event()

    def admin_edit():
        # An admin sets the member's workspace level; the row stays locked,
        # with the edit uncommitted, until released.
        with transaction.atomic():
            rows = WorkspaceMembership.no_workspace_objects.filter(pk=written.pk)
            changed = rows.update(level=MEMBER_WS_LEVEL)
            edited.set()
            release_edit.wait(THREAD_TIMEOUT_S)
        return changed

    rolling_back = None
    editing, edit_outcome = _run_in_thread(admin_edit)
    try:
        assert edited.wait(THREAD_TIMEOUT_S), edit_outcome
        # The rollback still reads the row as written, then waits on its lock.
        rolling_back, rollback_outcome = _command_in_thread(
            "--rollback-file", backup, "--apply"
        )
        blocked = _wait_for_a_lock_waiter()
        rolling_back.join(0.5)
        waited = rolling_back.is_alive()
    finally:
        release_edit.set()
        editing.join(THREAD_TIMEOUT_S)
        if rolling_back is not None:
            rolling_back.join(THREAD_TIMEOUT_S)

    assert not editing.is_alive(), "the admin edit did not finish"
    assert not rolling_back.is_alive(), "the rollback did not finish"
    assert "error" not in edit_outcome, edit_outcome.get("error")
    assert "error" not in rollback_outcome, rollback_outcome.get("error")
    assert blocked, "the rollback never waited on the admin edit"
    assert waited, rollback_outcome
    # The admin edit committed first and wins: the rollback, once it got the
    # lock, found the row changed and kept it.
    assert edit_outcome["value"] == 1
    counts = _counts(rollback_outcome["value"])
    assert counts[cmd.ROLLBACK_LISTED] == 1
    assert counts[cmd.ROLLBACK_MATCHED] == 0
    assert counts[cmd.ROLLBACK_DELETED] == 0
    assert counts[cmd.ROLLBACK_KEPT] == 1
    row = _rows(default, member).get()
    assert row.pk == written.pk
    assert row.level == MEMBER_WS_LEVEL


def test_each_batch_is_written_in_account_id_order(tmp_path, monkeypatch):
    organization, _owner, _default = _organization()
    for _ in range(3):
        _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    plan = cmd._plan
    write_one = cmd._write_one
    order = []

    def reversed_plan():
        pairs, counts = plan()
        mine = [pair for pair in pairs if pair.organization_id == organization.id]
        return sorted(mine, key=lambda pair: pair.user_id, reverse=True), counts

    def recording(pair):
        order.append(pair.user_id)
        return write_one(pair)

    monkeypatch.setattr(cmd, "_plan", reversed_plan)
    monkeypatch.setattr(cmd, "_write_one", recording)
    _run("--apply", "--batch-size", "3", "--backup-file", _backup(tmp_path))

    assert len(order) == 3
    assert order == sorted(order)


@pytest.mark.parametrize("size", ["0", str(cmd.MAX_BATCH_SIZE + 1)])
def test_batch_size_is_bounded(size):
    with pytest.raises(CommandError):
        _run("--batch-size", size)


def test_rows_changed_after_the_count_are_skipped_at_write_time(tmp_path, monkeypatch):
    organization, owner, default = _organization()
    team = _team(organization, owner)
    names = (
        "control",
        "inactive",
        "removed",
        "promoted",
        "viewer",
        "account_off",
        "joined",
        "earlier",
    )
    people = {
        name: _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
        for name in names
    }

    def change():
        # One change per write-time check, each made after the count.
        _org_memberships(people["inactive"], organization).update(is_active=False)
        _org_memberships(people["removed"], organization).update(deleted=True)
        _org_memberships(people["promoted"], organization).update(
            role=OrganizationRoles.ADMIN, level=Level.ADMIN
        )
        # Still below Admin, but the role to write is no longer the planned one.
        _org_memberships(people["viewer"], organization).update(
            role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.VIEWER
        )
        User.objects.filter(pk=people["account_off"].pk).update(is_active=False)
        _join(people["joined"], team, OrganizationRoles.WORKSPACE_MEMBER)
        _join(people["earlier"], default, MEMBER_WS_ROLE, active=False)

    planned = _only(monkeypatch, organization, after_count=change)
    counts = _counts(_run("--apply", "--backup-file", _backup(tmp_path)))

    assert len(planned) == len(names)
    assert counts[cmd.WRITTEN] == 1
    assert counts[cmd.CHANGED_SINCE_COUNT] == len(names) - 1
    assert counts[cmd.CONFLICT] == 0
    assert _rows(default, people["control"]).get().is_active is True
    for name in names[1:-1]:
        assert not _rows(default, people[name]).exists()
    assert _rows(default, people["earlier"]).get().is_active is False


def test_a_membership_replaced_or_moved_after_the_count_is_skipped(
    tmp_path, monkeypatch
):
    organization, _owner, _default = _organization()
    replaced = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    moved = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    elsewhere, _other_owner, _other_default = _organization()
    other = _person(elsewhere, OrganizationRoles.MEMBER, Level.MEMBER)

    def change():
        # The planned row is soft-deleted and a new one takes its place.
        _org_memberships(replaced, organization).update(deleted=True)
        OrganizationMembership.no_workspace_objects.create(
            user=replaced,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        # The planned row now belongs to another account.
        _org_memberships(moved, organization).update(user=other)

    planned = _only(monkeypatch, organization, after_count=change)
    counts = _counts(_run("--apply", "--backup-file", _backup(tmp_path)))

    assert len(planned) == 2
    assert counts[cmd.WRITTEN] == 0
    assert counts[cmd.CHANGED_SINCE_COUNT] == 2
    for user in (replaced, moved, other):
        assert not WorkspaceMembership._base_manager.filter(user=user).exists()


def test_inactive_and_soft_deleted_org_memberships_are_not_selected(tmp_path):
    before = _counts(_run())
    organization, _owner, _default = _organization()
    inactive = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    removed = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _org_memberships(inactive, organization).update(is_active=False)
    _org_memberships(removed, organization).update(deleted=True)

    after = _counts(_run())
    _run("--apply", "--backup-file", _backup(tmp_path))

    # Only the Owner's membership is checked; neither of these two is.
    assert _delta(after, before, cmd.CHECKED) == 1
    assert _delta(after, before, cmd.TO_ADD) == 0
    assert _delta(after, before, cmd.LEGACY_ONLY) == 0
    for user in (inactive, removed):
        assert not WorkspaceMembership._base_manager.filter(user=user).exists()


# Each way a member's workspace membership is turned off, written to the row
# exactly as that path writes it. ``row`` is the member's active row in a team
# workspace; ``workspace`` is that team workspace.


def _removed_with_delete_flag(row, workspace):
    # DeleteUserAPIView, workspace level (workspace_management.py).
    row.is_active = False
    row.deleted = True
    row.save()


def _removed_by_manage_team(row, workspace):
    # ManageTeamView.delete with a workspace (workspace_management.py).
    row.is_active = False
    row.save()


def _removed_from_workspace_members(row, workspace):
    # WorkspaceMembershipView.delete (accounts/views/workspace.py).
    row.is_active = False
    row.save()


def _removed_from_managed_workspaces(row, workspace):
    # MemberRemoveAPIView by a Workspace Admin (rbac_views.py).
    WorkspaceMembership._base_manager.filter(
        user_id=row.user_id,
        workspace_id__in={workspace.id},
        is_active=True,
        deleted=False,
    ).update(is_active=False)


def _revoked_by_role_update(row, workspace):
    # The workspace-access revoke of a role update (member_role_service.py).
    WorkspaceMembership._base_manager.filter(pk=row.pk, is_active=True).update(
        is_active=False, deleted=True, deleted_at=timezone.now()
    )


def _removed_by_workspace_member_remove(row, workspace):
    # WorkspaceMemberRemoveAPIView (rbac_views.py): the model's soft delete.
    row.delete()


def _workspace_deleted(row, workspace):
    # Deleting the workspace (accounts/views/workspace.py): the workspace and
    # every row in it are turned off; nothing is marked deleted.
    workspace.is_active = False
    workspace.save()
    WorkspaceMembership.no_workspace_objects.filter(workspace=workspace).update(
        is_active=False
    )


REMOVALS = [
    _removed_with_delete_flag,
    _removed_by_manage_team,
    _removed_from_workspace_members,
    _removed_from_managed_workspaces,
    _revoked_by_role_update,
    _removed_by_workspace_member_remove,
    _workspace_deleted,
]


@pytest.mark.parametrize("remove", REMOVALS, ids=lambda remove: remove.__name__)
def test_a_member_with_an_earlier_removal_is_skipped_and_counted(tmp_path, remove):
    before = _counts(_run())
    organization, owner, default = _organization()
    team = _team(organization, owner)
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    remove(_join(member, team, OrganizationRoles.WORKSPACE_MEMBER), team)

    after = _counts(_run())
    _run("--apply", "--backup-file", _backup(tmp_path))

    assert _delta(after, before, cmd.EARLIER_REMOVAL) == 1
    assert _delta(after, before, cmd.TO_ADD) == 0
    assert not _rows(default, member).exists()


def test_a_never_assigned_member_is_still_planned_beside_a_removed_one(tmp_path):
    before = _counts(_run())
    organization, owner, default = _organization()
    team = _team(organization, owner)
    never_assigned = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    removed = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    _removed_by_manage_team(
        _join(removed, team, OrganizationRoles.WORKSPACE_MEMBER), team
    )

    out = _run()
    _run("--apply", "--backup-file", _backup(tmp_path))

    after = _counts(out)
    # The dry run prints the new line with the other plan counts.
    assert f"{cmd.EARLIER_REMOVAL}: {after[cmd.EARLIER_REMOVAL]}" in out.splitlines()
    assert _delta(after, before, cmd.EARLIER_REMOVAL) == 1
    assert _delta(after, before, cmd.TO_ADD) == 1
    assert _rows(default, never_assigned).get().role == MEMBER_WS_ROLE
    assert not _rows(default, removed).exists()


@pytest.mark.parametrize("remove", REMOVALS, ids=lambda remove: remove.__name__)
def test_a_removal_after_the_count_is_skipped_at_write_time(
    tmp_path, monkeypatch, remove
):
    organization, owner, default = _organization()
    team = _team(organization, owner)
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    row = {}

    def change():
        # Joined and then turned off after the count, so only the write-time
        # check can see it.
        row["row"] = _join(member, team, OrganizationRoles.WORKSPACE_MEMBER)
        remove(row["row"], team)

    planned = _only(monkeypatch, organization, after_count=change)
    counts = _counts(_run("--apply", "--backup-file", _backup(tmp_path)))

    assert len(planned) == 1
    assert counts[cmd.WRITTEN] == 0
    assert counts[cmd.CHANGED_SINCE_COUNT] == 1
    assert not _rows(default, member).exists()


@pytest.mark.parametrize(
    "remove",
    [_removed_by_manage_team, _removed_with_delete_flag],
    ids=lambda remove: remove.__name__,
)
def test_a_removal_in_another_organization_does_not_skip_this_one(tmp_path, remove):
    before = _counts(_run())
    organization, _owner, default = _organization()
    elsewhere, other_owner, _other_default = _organization()
    other_team = _team(elsewhere, other_owner)
    member = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    # The member was in a team of another organization, was removed from it,
    # and has since left that organization. Nothing of theirs is in this one.
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=elsewhere,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    remove(_join(member, other_team, OrganizationRoles.WORKSPACE_MEMBER), other_team)
    _org_memberships(member, elsewhere).update(is_active=False)

    assert has_removed_workspace_membership(member.id, elsewhere.id)
    assert not has_removed_workspace_membership(member.id, organization.id)

    after = _counts(_run())
    _run("--apply", "--backup-file", _backup(tmp_path))

    assert _delta(after, before, cmd.TO_ADD) == 1
    assert _delta(after, before, cmd.EARLIER_REMOVAL) == 0
    assert _rows(default, member).get().role == MEMBER_WS_ROLE


def test_rollback_keeps_rows_reactivated_by_org_or_workspace_admin(tmp_path):
    """Reactivating a deactivated backfilled row marks it as admin-granted so
    a later backfill rollback leaves the reactivated row intact."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    from accounts.views.rbac_views import MemberReactivateAPIView

    organization, owner, default = _organization()
    org_reactivated = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    ws_reactivated = _person(
        organization, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER
    )
    untouched = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)

    ws_admin = _person(organization, OrganizationRoles.MEMBER, Level.MEMBER)
    ws_admin_row = _join(ws_admin, default, OrganizationRoles.WORKSPACE_ADMIN)
    ws_admin_row.level = Level.WORKSPACE_ADMIN
    ws_admin_row.save(update_fields=["level"])

    backup = _backup(tmp_path)
    _run("--apply", "--backup-file", backup)
    assert _rows(default, org_reactivated).filter(is_active=True).exists()
    assert _rows(default, ws_reactivated).filter(is_active=True).exists()
    assert _rows(default, untouched).filter(is_active=True).exists()

    # Deactivate both backfilled members (simulating org removal and workspace removal)
    _org_memberships(org_reactivated, organization).update(is_active=False)
    _rows(default, org_reactivated).update(is_active=False)
    _rows(default, ws_reactivated).update(is_active=False)

    factory = APIRequestFactory()
    view = MemberReactivateAPIView.as_view()

    # 1. Org-level admin reactivates org_reactivated
    req1 = factory.post(
        "/accounts/members/reactivate/",
        {"user_id": str(org_reactivated.id)},
        format="json",
    )
    force_authenticate(req1, user=owner)
    req1.organization = organization
    resp1 = view(req1)
    assert resp1.status_code == 200, getattr(resp1, "data", resp1.status_code)

    # 2. Workspace-level admin reactivates ws_reactivated
    req2 = factory.post(
        "/accounts/members/reactivate/",
        {"user_id": str(ws_reactivated.id)},
        format="json",
    )
    force_authenticate(req2, user=ws_admin)
    req2.organization = organization
    req2.workspace = default
    resp2 = view(req2)
    assert resp2.status_code == 200, getattr(resp2, "data", resp2.status_code)

    # Run rollback: untouched backfilled row is removed; both admin-reactivated rows stay
    _run("--rollback-file", backup, "--apply")

    assert _rows(default, org_reactivated).filter(is_active=True).exists()
    assert _rows(default, ws_reactivated).filter(is_active=True).exists()
    assert not _rows(default, untouched).exists()
