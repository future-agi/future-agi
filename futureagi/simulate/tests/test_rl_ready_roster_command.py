"""Tests for the rl_ready_roster management command (TH-13812)."""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from simulate.services.rl_sessions import release_roster
from simulate.tests.test_rl_ready_releases import ready  # noqa: F401


@pytest.mark.django_db
def test_rl_ready_roster_prints_release_roster(ready, tmp_path):  # noqa: F811
    pinned = tmp_path / "ready_environments.json"
    pinned.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": ready.environment.name,
                        "environment": ready.environment.digest,
                        "suite": ready.digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    out = StringIO()
    call_command(
        "rl_ready_roster",
        world=ready.environment.name,
        pinned=str(pinned),
        stdout=out,
    )
    parsed = json.loads(out.getvalue())
    assert parsed == release_roster(ready)


@pytest.mark.django_db
def test_rl_ready_roster_refuses_digest_mismatch(ready, tmp_path):  # noqa: F811
    pinned = tmp_path / "ready_environments.json"
    pinned.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": ready.environment.name,
                        "environment": "sha256:" + "0" * 64,
                        "suite": ready.digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CommandError, match="digest mismatch"):
        call_command(
            "rl_ready_roster", world=ready.environment.name, pinned=str(pinned)
        )


def test_rl_ready_roster_is_startup_safe_and_uses_pinned_default():
    from model_hub.apps import guarded_management_command
    from simulate.management.commands.rl_ready_roster import Command
    from simulate.services.ready_environments import PINNED

    assert (
        guarded_management_command(
            ["manage.py", "rl_ready_roster", "--world", "retail"]
        )
        is None
    )
    parser = Command().create_parser("manage.py", "rl_ready_roster")
    assert parser.get_default("pinned") == str(PINNED)
    assert PINNED.exists()
