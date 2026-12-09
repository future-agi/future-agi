"""FA-1 repair r1, S3b: a key that has a deployment grant is fixed, so the
console cannot rotate it into an unscoped successor that is no grant.

The grant key is a plain user key; only its grant row marks it. Rotation is
the console's own command (create with ``rotates_key_id`` and
``revoke_rotated_key``), which needs real commits, so this file is
transactional as the rotation suites are.
"""

import secrets
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

from agentcc.models import AgentccAPIKey, AgentccDeploymentGrant
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.tests.test_key_rotation_commit_boundary import no_remote, request_fixture
from agentcc.tests.test_key_rotation_ownership import (  # noqa: F401
    KEYS,
    isolated_gateway,
    key_for,
)

pytestmark = pytest.mark.django_db(transaction=True)


def _grant_of(actor, organization, workspace):
    parent = key_for(actor, organization, expires_at=timezone.now() + timedelta(days=90))
    AgentccEEAgentKey.objects.create(
        organization=organization, workspace=workspace, api_key=parent
    )
    grant_key = key_for(actor, organization)
    grant = AgentccDeploymentGrant.objects.create(
        api_key=grant_key,
        parent_key=parent,
        organization=organization,
        workspace=workspace,
        deployment_id="dep-1",
        spend_cap_micros=1_000_000,
        expires_at=timezone.now() + timedelta(days=7),
        idempotency_key_sha256=secrets.token_hex(32),
        request_sha256=secrets.token_hex(32),
    )
    return grant


@pytest.mark.parametrize("revoke_rotated_key", [False, True])
def test_console_rotation_of_a_grant_key_is_refused(
    organization, workspace, isolated_gateway, revoke_rotated_key  # noqa: F811
):
    actor, _, client, _ = request_fixture(organization, workspace)
    grant = _grant_of(actor, organization, workspace)
    before = AgentccAPIKey.unscoped_objects.count()
    body = {"name": "replacement", "rotates_key_id": str(grant.api_key_id)}
    if revoke_rotated_key:
        body["revoke_rotated_key"] = True
    response = client.post(KEYS, body, format="json")
    assert response.status_code == 403, response.content[:300]
    grant.api_key.refresh_from_db()
    grant.refresh_from_db()
    assert grant.api_key.status == AgentccAPIKey.ACTIVE
    assert grant.revoked_at is None
    assert AgentccAPIKey.unscoped_objects.count() == before
    no_remote(isolated_gateway)
