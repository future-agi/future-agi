"""Provider keys resolve per workspace, with the organization key as fallback.

* Resolution looks for the workspace's own key, then the organization-level
  key (no workspace), in every workspace context, default or not, and never
  returns another workspace's key. Duplicate rows at one scope resolve to the
  most recently saved one; a workspace key wins over a newer organization key.
* A workspace outside the organization asked for gets no key and no fallback,
  even when that organization has an organization-level key.
* A save from the default workspace writes the default workspace's own key and
  leaves the organization-level key untouched.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from agentic_eval.core_evals.run_prompt.litellm_models import (
    LiteLLMModelManager,
    MissingProviderKeyError,
)
from model_hub.models.api_key import ApiKey
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

API_KEYS_URL = "/model-hub/api-keys/"
PROVIDER = "openai"
ORG_KEY = "synthetic-org-fallback-key"
WORKSPACE_KEY = "synthetic-workspace-key"
OTHER_WORKSPACE_KEY = "synthetic-other-workspace-key"
NEW_KEY = "synthetic-new-default-workspace-key"


def _key(organization, key, *, workspace=None, updated_at=None):
    """A saved provider key at exactly the given scope.

    Saving fills an empty workspace from the thread-local context, so an
    organization-level row is forced back to no workspace with a queryset
    update (which skips save() and the save signals)."""
    row = ApiKey.no_workspace_objects.create(
        organization=organization, workspace=workspace, provider=PROVIDER, key=key
    )
    changes = {}
    if workspace is None:
        changes["workspace"] = None
    if updated_at is not None:
        changes["updated_at"] = updated_at
    if changes:
        ApiKey.no_workspace_objects.filter(pk=row.pk).update(**changes)
    return ApiKey.no_workspace_objects.get(pk=row.pk)


def _manager(organization):
    return LiteLLMModelManager("synthetic-model", organization_id=organization.id)


@pytest.fixture
def secondary_workspace(organization, user):
    from accounts.models import Workspace

    return Workspace.objects.create(
        name="provider-key-secondary", organization=organization, created_by=user
    )


@pytest.fixture
def third_workspace(organization, user):
    from accounts.models import Workspace

    return Workspace.objects.create(
        name="provider-key-third", organization=organization, created_by=user
    )


@pytest.fixture(params=["no-context", "default-context", "secondary-context"])
def context(request, organization, user, workspace, secondary_workspace):
    """The thread-local workspace context resolution runs under. The default
    manager narrowed to it, which used to hide the organization key outside
    the default workspace."""
    if request.param == "no-context":
        # As in a background worker (the user fixture leaves the default
        # workspace in context).
        clear_workspace_context()
    elif request.param == "default-context":
        set_workspace_context(
            workspace=workspace, organization=organization, user=user
        )
    elif request.param == "secondary-context":
        set_workspace_context(
            workspace=secondary_workspace, organization=organization, user=user
        )
    return request.param


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_workspace_without_its_own_key_gets_the_organization_key(
    organization, secondary_workspace, context
):
    _key(organization, ORG_KEY)

    resolved = _manager(organization).get_provider_api_key(
        organization.id, PROVIDER, workspace_id=secondary_workspace.id
    )

    assert resolved == ORG_KEY


@pytest.mark.django_db
def test_workspace_with_its_own_key_gets_that_key(
    organization, secondary_workspace, context
):
    _key(organization, ORG_KEY)
    _key(organization, WORKSPACE_KEY, workspace=secondary_workspace)

    resolved = _manager(organization).get_provider_api_key(
        organization.id, PROVIDER, workspace_id=secondary_workspace.id
    )

    assert resolved == WORKSPACE_KEY


@pytest.mark.django_db
def test_default_workspace_key_does_not_replace_the_organization_key_elsewhere(
    organization, workspace, secondary_workspace, context
):
    _key(organization, ORG_KEY)
    _key(organization, WORKSPACE_KEY, workspace=workspace)

    resolved = _manager(organization).get_provider_api_key(
        organization.id, PROVIDER, workspace_id=secondary_workspace.id
    )

    assert resolved == ORG_KEY


@pytest.fixture
def workspaces_enabled(organization, workspace):
    """The organization uses workspaces, so its default workspace is looked up."""
    from accounts.models import Organization

    assert workspace.is_default
    Organization.objects.filter(pk=organization.pk).update(ws_enabled=True)


@pytest.mark.django_db
@pytest.mark.parametrize("default_key", [True, False])
def test_no_workspace_asks_the_default_workspace_key_then_the_organization_key(
    organization,
    workspace,
    secondary_workspace,
    workspaces_enabled,
    context,
    default_key,
):
    # Asked with no workspace (workspace_id=None), whatever workspace the request
    # is in, including a secondary one: the default workspace's key if there is
    # one, else the organization-level key. Another workspace's key never counts.
    _key(organization, ORG_KEY)
    _key(organization, OTHER_WORKSPACE_KEY, workspace=secondary_workspace)
    if default_key:
        _key(organization, WORKSPACE_KEY, workspace=workspace)

    resolved = _manager(organization).get_provider_api_key(
        organization.id, PROVIDER, workspace_id=None
    )

    assert resolved == (WORKSPACE_KEY if default_key else ORG_KEY)


@pytest.mark.django_db
def test_another_workspaces_key_is_never_returned(
    organization, secondary_workspace, third_workspace, context
):
    _key(organization, OTHER_WORKSPACE_KEY, workspace=third_workspace)
    manager = _manager(organization)

    with pytest.raises(MissingProviderKeyError):
        manager.get_provider_api_key(
            organization.id, PROVIDER, workspace_id=secondary_workspace.id
        )

    _key(organization, ORG_KEY)

    assert (
        manager.get_provider_api_key(
            organization.id, PROVIDER, workspace_id=secondary_workspace.id
        )
        == ORG_KEY
    )


@pytest.mark.django_db
def test_another_organizations_key_is_never_returned(
    organization, secondary_workspace, context
):
    from accounts.models import Organization

    other = Organization.objects.create(name="provider-key-other-org")
    _key(other, ORG_KEY)

    with pytest.raises(MissingProviderKeyError):
        _manager(organization).get_provider_api_key(
            organization.id, PROVIDER, workspace_id=secondary_workspace.id
        )


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["workspace", "organization"])
def test_duplicate_keys_resolve_to_the_most_recently_saved(
    organization, secondary_workspace, context, scope
):
    # The first row is the most recently saved but the older one by creation,
    # so the creation-order default would pick the other row.
    now = timezone.now()
    workspace = secondary_workspace if scope == "workspace" else None
    _key(organization, "synthetic-newest-save", workspace=workspace, updated_at=now)
    _key(
        organization,
        "synthetic-older-save",
        workspace=workspace,
        updated_at=now - timedelta(hours=1),
    )

    resolved = _manager(organization).get_provider_api_key(
        organization.id, PROVIDER, workspace_id=secondary_workspace.id
    )

    assert resolved == "synthetic-newest-save"


@pytest.mark.django_db
def test_soft_deleted_keys_are_ignored(organization, secondary_workspace, context):
    _key(organization, ORG_KEY)
    deleted = _key(organization, WORKSPACE_KEY, workspace=secondary_workspace)
    ApiKey.no_workspace_objects.filter(pk=deleted.pk).update(deleted=True)

    resolved = _manager(organization).get_provider_api_key(
        organization.id, PROVIDER, workspace_id=secondary_workspace.id
    )

    assert resolved == ORG_KEY


@pytest.mark.django_db
def test_workspace_key_beats_a_newer_organization_key(
    organization, secondary_workspace, context
):
    now = timezone.now()
    _key(
        organization,
        WORKSPACE_KEY,
        workspace=secondary_workspace,
        updated_at=now - timedelta(hours=1),
    )
    _key(organization, ORG_KEY, updated_at=now)

    resolved = _manager(organization).get_provider_api_key(
        organization.id, PROVIDER, workspace_id=secondary_workspace.id
    )

    assert resolved == WORKSPACE_KEY


# ---------------------------------------------------------------------------
# A workspace of another organization
# ---------------------------------------------------------------------------


@pytest.fixture
def other_org_workspace(user):
    """Organization B and one of its workspaces; the user fixture's profile
    organization is A."""
    from accounts.models import Organization, Workspace

    other = Organization.objects.create(name="provider-key-org-b")
    return Workspace.objects.create(
        name="provider-key-org-b-workspace", organization=other, created_by=user
    )


@pytest.mark.django_db
@pytest.mark.parametrize("org_b_key", ["none", "workspace", "organization"])
def test_workspace_of_another_organization_gets_no_key_and_no_fallback(
    organization, other_org_workspace, context, org_b_key
):
    # Organization A asks with organization B's workspace: no key at all,
    # neither A's fallback nor anything of B's.
    other = other_org_workspace.organization
    _key(organization, ORG_KEY)
    if org_b_key == "workspace":
        _key(other, OTHER_WORKSPACE_KEY, workspace=other_org_workspace)
    elif org_b_key == "organization":
        _key(other, OTHER_WORKSPACE_KEY)
    manager = _manager(organization)

    assert (
        manager._find_api_key_entry(organization.id, other_org_workspace.id, PROVIDER)
        is None
    )
    with pytest.raises(MissingProviderKeyError):
        manager.get_provider_api_key(
            organization.id, PROVIDER, workspace_id=other_org_workspace.id
        )


# ---------------------------------------------------------------------------
# Saving from the default workspace (pins the existing create scope)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_default_workspace_save_creates_its_own_key_and_keeps_the_org_key(
    auth_client, organization, workspace
):
    org_row = _key(organization, ORG_KEY)

    response = auth_client.post(
        API_KEYS_URL, {"provider": PROVIDER, "key": NEW_KEY}, format="json"
    )

    assert response.status_code == 200, response.data
    saved = ApiKey.no_workspace_objects.get(id=response.data["result"]["id"])
    assert saved.pk != org_row.pk
    assert saved.workspace_id == workspace.id
    assert saved.organization_id == organization.id
    assert saved.actual_key == NEW_KEY
    org_after = ApiKey.no_workspace_objects.get(pk=org_row.pk)
    assert org_after.workspace_id is None
    assert org_after.key == org_row.key
    assert org_after.actual_key == ORG_KEY
    assert org_after.updated_at == org_row.updated_at


@pytest.mark.django_db
def test_default_workspace_save_updates_its_own_key_and_keeps_the_org_key(
    auth_client, organization, workspace
):
    org_row = _key(organization, ORG_KEY)
    workspace_row = _key(organization, WORKSPACE_KEY, workspace=workspace)

    response = auth_client.post(
        API_KEYS_URL, {"provider": PROVIDER, "key": NEW_KEY}, format="json"
    )

    assert response.status_code == 200, response.data
    assert response.data["result"]["id"] == str(workspace_row.pk)
    workspace_after = ApiKey.no_workspace_objects.get(pk=workspace_row.pk)
    assert workspace_after.workspace_id == workspace.id
    assert workspace_after.actual_key == NEW_KEY
    org_after = ApiKey.no_workspace_objects.get(pk=org_row.pk)
    assert org_after.workspace_id is None
    assert org_after.key == org_row.key
    assert org_after.actual_key == ORG_KEY
    assert org_after.updated_at == org_row.updated_at
    assert (
        ApiKey.no_workspace_objects.filter(
            organization=organization, provider=PROVIDER
        ).count()
        == 2
    )
