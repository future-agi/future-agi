"""Provider key lookup ordering and outside-organization workspace warnings.

Covers ``LiteLLMModelManager._find_api_key_entry`` and ``get_provider_api_key``:
- Duplicate saved keys at workspace or organization scope resolve to the most
  recently saved row (``-updated_at``, ``-created_at``, ``-id``) rather than
  the most recently created row.
- Naming a workspace outside the organization emits the warning
  ``provider_key_workspace_outside_organization`` and returns no key.
- Request-workspace isolation stays intact: naming a sibling workspace in the
  same organization while another workspace is bound returns no key without
  emitting an outside-organization warning.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import litellm
import pytest
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.run_prompt.litellm_models import (
    LiteLLMModelManager,
    MissingProviderKeyError,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.develop_dataset import Dataset, Row
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.tests.sign_in import password_sign_in

pytestmark = pytest.mark.django_db

PREVIEW_URL = "/model-hub/develops/preview_run_prompt_column/"
API_KEYS_URL = "/model-hub/api-keys/"
MODEL = "gpt-4o-mini"
PROVIDER = "openai"
OLDER_INITIAL_KEY = "synthetic-older-initial-key"
NEWER_CREATED_KEY = "synthetic-newer-created-key"
RESAVED_OLDER_KEY = "synthetic-resaved-older-key"
WORKSPACE_KEY = "synthetic-workspace-key"
ORG_KEY = "synthetic-organization-key"
OTHER_ORG_KEY = "synthetic-other-org-key"
COMPLETED = "Completed preview output"


def _completion_response() -> litellm.ModelResponse:
    return litellm.ModelResponse(
        id="synthetic-provider-key-completion",
        model=MODEL,
        choices=[
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": COMPLETED},
            }
        ],
        usage={"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9},
    )


def _preview_payload(dataset: Dataset) -> dict[str, Any]:
    return {
        "dataset_id": str(dataset.id),
        "name": "Provider key lookup fixture",
        "first_n_rows": 1,
        "config": {
            "model": MODEL,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
            ],
            "output_format": "string",
        },
    }


def _create_provider_key(
    organization: Organization,
    *,
    key: str,
    workspace: Workspace | None = None,
    created_at: Any = None,
    updated_at: Any = None,
    deleted: bool = False,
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
    updates: dict[str, Any] = {}
    if workspace is None:
        updates["workspace"] = None
    if created_at is not None:
        updates["created_at"] = created_at
    if updated_at is not None:
        updates["updated_at"] = updated_at
    if deleted:
        updates["deleted"] = True
    if updates:
        ApiKey._base_manager.filter(pk=row.pk).update(**updates)
        row.refresh_from_db()
    return row


def _dataset_with_row(organization: Organization, workspace: Workspace) -> Dataset:
    dataset = Dataset.objects.create(
        name=f"Provider key dataset {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    Row.objects.create(dataset=dataset, order=0)
    return dataset


def _other_org_workspace(user: Any) -> tuple[Organization, Workspace]:
    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Other Provider Org {suffix}")
    other_ws = Workspace.objects.create(
        name=f"Other Provider Workspace {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return other_org, other_ws


@pytest.fixture
def provider_completion(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", mock)
    return mock


def test_duplicate_workspace_keys_pick_most_recently_saved_via_preview_route(
    user: Any,
    organization: Organization,
    workspace: Workspace,
    provider_completion: MagicMock,
) -> None:
    """Re-saving an older duplicate workspace key makes it win on live previews."""
    now = timezone.now()
    older = _create_provider_key(
        organization,
        workspace=workspace,
        key=OLDER_INITIAL_KEY,
        created_at=now - timedelta(minutes=10),
        updated_at=now - timedelta(minutes=10),
    )
    _create_provider_key(
        organization,
        workspace=workspace,
        key=NEWER_CREATED_KEY,
        created_at=now - timedelta(minutes=5),
        updated_at=now - timedelta(minutes=5),
    )
    dataset = _dataset_with_row(organization, workspace)
    client = password_sign_in(user, workspace)

    patch_resp = client.patch(
        f"{API_KEYS_URL}{older.id}/",
        {"key": RESAVED_OLDER_KEY},
        format="json",
    )
    assert patch_resp.status_code == 200, patch_resp.data

    preview_resp = client.post(PREVIEW_URL, _preview_payload(dataset), format="json")

    assert preview_resp.status_code == 200, preview_resp.json()
    assert preview_resp.json()["result"]["responses"] == [COMPLETED]
    provider_completion.assert_called_once()
    assert provider_completion.call_args.kwargs["api_key"] == RESAVED_OLDER_KEY


def test_duplicate_organization_fallback_keys_pick_most_recently_saved(
    user: Any,
    organization: Organization,
    workspace: Workspace,
    provider_completion: MagicMock,
) -> None:
    """Org-level fallback picks the most recently updated duplicate row."""
    non_default_ws = Workspace.objects.create(
        name=f"Fallback Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    now = timezone.now()
    _create_provider_key(
        organization,
        workspace=None,
        key=RESAVED_OLDER_KEY,
        created_at=now - timedelta(minutes=10),
        updated_at=now - timedelta(minutes=1),
    )
    _create_provider_key(
        organization,
        workspace=None,
        key=NEWER_CREATED_KEY,
        created_at=now - timedelta(minutes=5),
        updated_at=now - timedelta(minutes=5),
    )
    dataset = _dataset_with_row(organization, non_default_ws)
    client = password_sign_in(user, non_default_ws)

    preview_resp = client.post(PREVIEW_URL, _preview_payload(dataset), format="json")

    assert preview_resp.status_code == 200, preview_resp.json()
    assert preview_resp.json()["result"]["responses"] == [COMPLETED]
    provider_completion.assert_called_once()
    assert provider_completion.call_args.kwargs["api_key"] == RESAVED_OLDER_KEY

    clear_workspace_context()
    resolved = LiteLLMModelManager(MODEL).get_provider_api_key(
        organization.id, PROVIDER, workspace_id=None
    )
    assert resolved == RESAVED_OLDER_KEY


def test_duplicate_keys_tie_break_deleted_exclusion_and_workspace_precedence(
    organization: Organization,
    workspace: Workspace,
) -> None:
    """Ties break by created_at then id; deleted keys skip; workspace beats org."""
    clear_workspace_context()
    now = timezone.now()

    tie_time = now - timedelta(minutes=2)
    older_created = _create_provider_key(
        organization,
        workspace=workspace,
        key="synthetic-tie-older-created",
        created_at=now - timedelta(minutes=10),
        updated_at=tie_time,
    )
    newer_created = _create_provider_key(
        organization,
        workspace=workspace,
        key="synthetic-tie-newer-created",
        created_at=now - timedelta(minutes=5),
        updated_at=tie_time,
    )
    _create_provider_key(
        organization,
        workspace=workspace,
        key="synthetic-newer-but-deleted",
        created_at=now,
        updated_at=now,
        deleted=True,
    )
    _create_provider_key(
        organization,
        workspace=None,
        key=ORG_KEY,
        created_at=now + timedelta(minutes=1),
        updated_at=now + timedelta(minutes=1),
    )

    manager = LiteLLMModelManager(MODEL)
    assert (
        manager.get_provider_api_key(organization.id, PROVIDER, workspace.id)
        == "synthetic-tie-newer-created"
    )

    # Identical updated_at and created_at break deterministically by -id.
    ApiKey._base_manager.filter(pk=older_created.pk).update(created_at=tie_time)
    ApiKey._base_manager.filter(pk=newer_created.pk).update(created_at=tie_time)
    expected_winner = (
        older_created if older_created.id > newer_created.id else newer_created
    )
    assert (
        manager.get_provider_api_key(organization.id, PROVIDER, workspace.id)
        == expected_winner.actual_key
    )


@pytest.mark.parametrize(
    "context_mode",
    ["no-context", "other-org-context", "same-org-context"],
)
def test_outside_organization_workspace_warns_and_returns_no_key(
    user: Any,
    organization: Organization,
    workspace: Workspace,
    context_mode: str,
) -> None:
    """Naming a workspace outside the organization warns and returns no key."""
    other_org, other_ws = _other_org_workspace(user)
    _create_provider_key(organization, workspace=workspace, key=WORKSPACE_KEY)
    _create_provider_key(organization, workspace=None, key=ORG_KEY)
    _create_provider_key(other_org, workspace=other_ws, key=OTHER_ORG_KEY)

    if context_mode == "no-context":
        clear_workspace_context()
    elif context_mode == "other-org-context":
        set_workspace_context(workspace=other_ws, organization=other_org)
    else:
        set_workspace_context(workspace=workspace, organization=organization)

    manager = LiteLLMModelManager(MODEL)
    with capture_logs() as logs:
        with pytest.raises(MissingProviderKeyError):
            manager.get_provider_api_key(organization.id, PROVIDER, other_ws.id)

    warnings = [
        entry
        for entry in logs
        if entry.get("event") == "provider_key_workspace_outside_organization"
    ]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["organization_id"] == str(organization.id)
    assert warnings[0]["workspace_id"] == str(other_ws.id)
    assert warnings[0]["provider"] == PROVIDER


def test_unknown_workspace_id_warns_outside_organization_and_returns_no_key(
    organization: Organization,
) -> None:
    """A workspace id that does not exist in the organization warns and fails."""
    _create_provider_key(organization, workspace=None, key=ORG_KEY)
    clear_workspace_context()
    missing_workspace_id = uuid.uuid4()

    manager = LiteLLMModelManager(MODEL)
    with capture_logs() as logs:
        with pytest.raises(MissingProviderKeyError):
            manager.get_provider_api_key(
                organization.id, PROVIDER, missing_workspace_id
            )

    warnings = [
        entry
        for entry in logs
        if entry.get("event") == "provider_key_workspace_outside_organization"
    ]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["organization_id"] == str(organization.id)
    assert warnings[0]["workspace_id"] == str(missing_workspace_id)
    assert warnings[0]["provider"] == PROVIDER


def test_mismatched_request_workspace_guard_returns_no_key_without_outside_org_warning(
    user: Any,
    organization: Organization,
    workspace: Workspace,
) -> None:
    """A differing request workspace still answers no key without false warnings."""
    sibling_ws = Workspace.objects.create(
        name=f"Sibling Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_org, other_ws = _other_org_workspace(user)
    _create_provider_key(organization, workspace=workspace, key=WORKSPACE_KEY)
    _create_provider_key(organization, workspace=sibling_ws, key=NEWER_CREATED_KEY)
    _create_provider_key(organization, workspace=None, key=ORG_KEY)

    manager = LiteLLMModelManager(MODEL)

    # Request bound to default workspace asking for sibling workspace in same org.
    set_workspace_context(workspace=workspace, organization=organization)
    with capture_logs() as sibling_logs:
        with pytest.raises(MissingProviderKeyError):
            manager.get_provider_api_key(organization.id, PROVIDER, sibling_ws.id)
    assert not [
        entry
        for entry in sibling_logs
        if entry.get("event") == "provider_key_workspace_outside_organization"
    ]

    # Request bound to another org's workspace asking for a valid workspace of org.
    set_workspace_context(workspace=other_ws, organization=other_org)
    with capture_logs() as cross_request_logs:
        with pytest.raises(MissingProviderKeyError):
            manager.get_provider_api_key(organization.id, PROVIDER, workspace.id)
    assert not [
        entry
        for entry in cross_request_logs
        if entry.get("event") == "provider_key_workspace_outside_organization"
    ]

    # Matching request workspace resolves normally with zero warnings.
    set_workspace_context(workspace=workspace, organization=organization)
    with capture_logs() as ok_logs:
        resolved = manager.get_provider_api_key(organization.id, PROVIDER, workspace.id)
    assert resolved == WORKSPACE_KEY
    assert not [entry for entry in ok_logs if entry.get("log_level") == "warning"]
