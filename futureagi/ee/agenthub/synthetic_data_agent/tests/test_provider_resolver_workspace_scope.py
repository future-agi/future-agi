"""Synthetic-data BYOK keys resolve like execution's provider key lookup.

``_lookup_org_byok_key`` must use the workspace's own key, else the
organization-level key (saved with no workspace), and never a key saved in a
sibling workspace. It runs both in the request-time preflight (workspace
context bound) and in the Celery task (no workspace context), so both cases are
covered with real ``ApiKey`` rows.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from ee.agenthub.synthetic_data_agent.provider_resolver import (
    SyntheticDataCredentialsError,
    _lookup_org_byok_key,
    resolve_synthetic_llm_config,
)
from model_hub.models.api_key import ApiKey
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db

PROVIDER = "openai"
SIBLING_KEY = "synthetic-sibling-workspace-key"
WORKSPACE_KEY = "synthetic-own-workspace-key"
ORG_KEY = "synthetic-organization-key"


@pytest.fixture(autouse=True)
def clean_provider_env(monkeypatch):
    for var in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def _save_key(
    organization: Organization, *, key: str, workspace: Workspace | None
) -> ApiKey:
    row = ApiKey(
        organization=organization,
        workspace=workspace,
        provider=PROVIDER,
        key=key,
    )
    if workspace is None:
        row.disable_auto_workspace_assignment = True
    row.save()
    if workspace is None:
        ApiKey._base_manager.filter(pk=row.pk).update(workspace=None)
        row.refresh_from_db()
    return row


def _sibling_workspace(user: Any, organization: Organization) -> Workspace:
    return Workspace.objects.create(
        name=f"Sibling Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _bind(context: str, organization: Organization, workspace: Workspace) -> None:
    clear_workspace_context()
    if context == "request":
        set_workspace_context(workspace=workspace, organization=organization)


@pytest.mark.parametrize("context", ["task", "request"])
def test_sibling_workspace_key_is_never_used(user, organization, workspace, context):
    sibling = _sibling_workspace(user, organization)
    _save_key(organization, key=SIBLING_KEY, workspace=sibling)
    _bind(context, organization, workspace)

    try:
        assert (
            _lookup_org_byok_key(PROVIDER, str(organization.id), str(workspace.id))
            is None
        )
        # No workspace id: the organization's default workspace, not the sibling.
        assert _lookup_org_byok_key(PROVIDER, str(organization.id), None) is None
        with pytest.raises(SyntheticDataCredentialsError):
            resolve_synthetic_llm_config(
                model_name="vertex_ai/gemini-3.7-flash",
                provider="vertex_ai",
                organization_id=str(organization.id),
                workspace_id=str(workspace.id),
            )
    finally:
        clear_workspace_context()


@pytest.mark.parametrize("context", ["task", "request"])
def test_organization_level_key_is_used_when_workspace_has_none(
    user, organization, workspace, context
):
    _save_key(organization, key=ORG_KEY, workspace=None)
    _bind(context, organization, workspace)

    try:
        assert (
            _lookup_org_byok_key(PROVIDER, str(organization.id), str(workspace.id))
            == ORG_KEY
        )
        resolved = resolve_synthetic_llm_config(
            model_name="vertex_ai/gemini-3.7-flash",
            provider="vertex_ai",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )
        assert resolved.provider == PROVIDER
        assert resolved.api_key == ORG_KEY
        assert resolved.source == "org_byok_fallback"
    finally:
        clear_workspace_context()


@pytest.mark.parametrize("context", ["task", "request"])
def test_workspace_key_wins_over_organization_key(
    user, organization, workspace, context
):
    _save_key(organization, key=ORG_KEY, workspace=None)
    _save_key(organization, key=WORKSPACE_KEY, workspace=workspace)
    sibling = _sibling_workspace(user, organization)
    _save_key(organization, key=SIBLING_KEY, workspace=sibling)
    _bind(context, organization, workspace)

    try:
        assert (
            _lookup_org_byok_key(PROVIDER, str(organization.id), str(workspace.id))
            == WORKSPACE_KEY
        )
    finally:
        clear_workspace_context()
