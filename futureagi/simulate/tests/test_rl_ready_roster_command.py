"""Tests for the rl_ready_roster management command (TH-13812)."""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import call_command

from simulate.services.rl_sessions import release_roster
from simulate.tests.test_rl_ready_releases import ready  # noqa: F401


@pytest.mark.django_db
def test_rl_ready_roster_prints_release_roster(ready):
    out = StringIO()
    call_command("rl_ready_roster", world=ready.environment.name, stdout=out)
    parsed = json.loads(out.getvalue())
    assert parsed == release_roster(ready)
