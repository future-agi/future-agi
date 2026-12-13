"""Regression tests for omega_rollout CLI status org listing and claims import (OME-2122)."""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models import Organization


@pytest.mark.django_db
def test_omega_rollout_status_lists_organizations_and_claims_imports():
    from omega_rollout.claims import rollout_claims_for

    assert callable(rollout_claims_for)

    org = Organization.objects.create(name="SelfHost Org")
    out = StringIO()
    call_command("omega_rollout", "status", stdout=out)
    payload = json.loads(out.getvalue())

    assert "organizations" in payload
    assert {"id": str(org.id), "name": "SelfHost Org"} in payload["organizations"]
