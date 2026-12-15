"""Tests for one-off non-ASCII email renormalization and support re-key command."""

from __future__ import annotations

import io
import json
import uuid

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models import User
from accounts.services.email_canonicalization import canonicalize_email_ascii_only


def _make_user(email: str, *, config: dict | None = None) -> User:
    return User.objects.create_user(
        email=email,
        password="ValidPassword123!",
        config=config or {},
    )


@pytest.mark.unit
def test_canonicalize_email_folds_ascii_only_and_preserves_non_ascii_case():
    assert (
        canonicalize_email_ascii_only("Üser.Name@Example.COM")
        == "Üser.name@example.com"
    )
    assert (
        canonicalize_email_ascii_only("  Älice.BOB@München.DE ")
        == "Älice.bob@münchen.de"
    )
    assert (
        canonicalize_email_ascii_only("Plain.ASCII@Example.COM")
        == "plain.ascii@example.com"
    )


@pytest.mark.django_db
def test_dry_run_is_counts_only_and_makes_no_writes():
    tag = uuid.uuid4().hex[:8]
    stored = f"üser.{tag}@example.com"
    canonical = f"Üser.{tag}@example.com"
    user = _make_user(
        stored, config={"original_invite_address": f"Üser.{tag}@EXAMPLE.COM"}
    )

    out = io.StringIO()
    call_command("renormalize_non_ascii_emails", stdout=out)
    payload = json.loads(out.getvalue())

    assert payload["mode"] == "dry_run"
    assert payload["updatable"] >= 1
    assert payload["collisions"] == 0
    assert stored not in out.getvalue()
    assert canonical not in out.getvalue()

    user.refresh_from_db()
    assert user.email == stored


@pytest.mark.django_db
def test_apply_requires_backup_file_and_writes_backup_and_verifies_readback(tmp_path):
    tag = uuid.uuid4().hex[:8]
    stored = f"üser.{tag}@example.com"
    user = _make_user(
        stored, config={"original_invite_address": f"Üser.{tag}@EXAMPLE.COM"}
    )

    with pytest.raises(CommandError, match="backup"):
        call_command("renormalize_non_ascii_emails", "--apply")

    backup_file = tmp_path / "backup.json"
    out = io.StringIO()
    call_command(
        "renormalize_non_ascii_emails",
        "--apply",
        "--backup-file",
        str(backup_file),
        stdout=out,
    )
    payload = json.loads(out.getvalue())
    assert payload["mode"] == "apply"
    assert payload["updated"] == 1
    assert payload["readback_verified"] is True

    user.refresh_from_db()
    assert user.email == f"Üser.{tag}@example.com"

    backup_data = json.loads(backup_file.read_text())
    assert any(
        entry["user_id"] == str(user.id) and entry["previous_email"] == stored
        for entry in backup_data["records"]
    )


@pytest.mark.django_db
def test_collisions_are_counted_and_never_auto_merged(tmp_path):
    tag = uuid.uuid4().hex[:8]
    existing = _make_user(f"Üser.{tag}@example.com")
    colliding = _make_user(
        f"üser.{tag}@example.com",
        config={"original_invite_address": f"Üser.{tag}@EXAMPLE.COM"},
    )
    dup_a = _make_user(
        f"ä1.{tag}@example.com",
        config={"original_invite_address": f"Äsame.{tag}@EXAMPLE.COM"},
    )
    dup_b = _make_user(
        f"ä2.{tag}@example.com",
        config={"original_invite_address": f"Äsame.{tag}@example.com"},
    )

    backup_file = tmp_path / "collision_backup.json"
    out = io.StringIO()
    call_command(
        "renormalize_non_ascii_emails",
        "--apply",
        "--backup-file",
        str(backup_file),
        stdout=out,
    )
    payload = json.loads(out.getvalue())
    assert payload["collisions"] >= 3
    assert payload["updated"] == 0

    existing.refresh_from_db()
    colliding.refresh_from_db()
    dup_a.refresh_from_db()
    dup_b.refresh_from_db()
    assert existing.email == f"Üser.{tag}@example.com"
    assert colliding.email == f"üser.{tag}@example.com"
    assert dup_a.email == f"ä1.{tag}@example.com"
    assert dup_b.email == f"ä2.{tag}@example.com"


@pytest.mark.django_db
def test_support_rekey_path_updates_single_user_and_blocks_collisions(tmp_path):
    tag = uuid.uuid4().hex[:8]
    user = _make_user(f"ömer.{tag}@example.com")
    other = _make_user(f"Ömer.taken.{tag}@example.com")

    out_dry = io.StringIO()
    call_command(
        "renormalize_non_ascii_emails",
        "--rekey-user",
        str(user.id),
        "--target-email",
        f"Ömer.{tag}@EXAMPLE.COM",
        stdout=out_dry,
    )
    assert json.loads(out_dry.getvalue())["mode"] == "dry_run"
    user.refresh_from_db()
    assert user.email == f"ömer.{tag}@example.com"

    backup_file = tmp_path / "support_backup.json"
    with pytest.raises(CommandError, match="collision"):
        call_command(
            "renormalize_non_ascii_emails",
            "--rekey-user",
            str(user.id),
            "--target-email",
            other.email,
            "--apply",
            "--backup-file",
            str(backup_file),
        )

    out_apply = io.StringIO()
    call_command(
        "renormalize_non_ascii_emails",
        "--rekey-user",
        str(user.id),
        "--target-email",
        f"Ömer.{tag}@EXAMPLE.COM",
        "--apply",
        "--backup-file",
        str(backup_file),
        stdout=out_apply,
    )
    result = json.loads(out_apply.getvalue())
    assert result["updated"] == 1
    assert result["readback_verified"] is True
    user.refresh_from_db()
    assert user.email == f"Ömer.{tag}@example.com"
