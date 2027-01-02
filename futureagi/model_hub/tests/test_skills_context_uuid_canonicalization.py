"""Tests for UUID canonicalization in ContextCredentialAuthentication."""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from model_hub.authentication.skills_context import ContextCredentialAuthentication
from model_hub.services.skills_hub.errors import SkillsHubError


def _make_request(
    *, headers: dict[str, str], query_params: dict[str, str] | None = None
):
    return SimpleNamespace(headers=headers, query_params=query_params or {})


@pytest.mark.parametrize(
    "formatter",
    [
        lambda u: str(u).upper(),
        lambda u: f"{{{u}}}",
        lambda u: f"urn:uuid:{u}",
        lambda u: u.hex,
        lambda u: u.hex.upper(),
    ],
)
def test_context_auth_accepts_noncanonical_same_org_and_workspace_uuids(formatter):
    """Alternate valid UUID spellings for the same org/workspace authenticate cleanly."""
    org_id = uuid4()
    ws_id = uuid4()
    principal = SimpleNamespace(
        scope=SimpleNamespace(organization_id=org_id, workspace_id=ws_id)
    )
    request = _make_request(
        headers={
            "Authorization": "Context valid-token",
            "X-Organization-Id": formatter(org_id),
            "X-Workspace-Id": formatter(ws_id),
        }
    )

    with patch(
        "model_hub.authentication.skills_context.authenticate_credential",
        return_value=principal,
    ):
        auth_user, auth_token = ContextCredentialAuthentication().authenticate(request)

    assert auth_user is principal
    assert auth_token is principal


@pytest.mark.parametrize(
    "bad_org", ["11111111-1111-4111-8111-111111111111", "not-a-uuid"]
)
def test_context_auth_still_rejects_different_or_malformed_org_uuid(bad_org):
    """A genuinely different or malformed organization UUID is still refused with 403."""
    org_id = uuid4()
    ws_id = uuid4()
    principal = SimpleNamespace(
        scope=SimpleNamespace(organization_id=org_id, workspace_id=ws_id)
    )
    request = _make_request(
        headers={
            "Authorization": "Context valid-token",
            "X-Organization-Id": bad_org,
            "X-Workspace-Id": str(ws_id),
        }
    )

    with (
        patch(
            "model_hub.authentication.skills_context.authenticate_credential",
            return_value=principal,
        ),
        pytest.raises(SkillsHubError) as exc_info,
    ):
        ContextCredentialAuthentication().authenticate(request)

    assert exc_info.value.status == 403
    assert exc_info.value.code == "invalid_credential_scope"
