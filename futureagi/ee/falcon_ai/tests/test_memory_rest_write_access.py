"""Shared memories changed over REST need current writer authority.

The memory endpoints apply the rule the save and delete tools apply. A
read-only member of the workspace lists its memories but cannot create,
overwrite or delete one: each such request is refused with 403 and one
sentence, whatever memory it names, and nothing is stored or removed. A
writer changes memories of the request's own workspace only; a memory of
another workspace or organization is answered like one that does not exist.

Requests go straight to the view. The organization and workspace of the
request and the per-request context are set from one choice, the way sign-in
sets them.
"""

import uuid
from unittest.mock import Mock

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.falcon_ai import views_memory
from ee.falcon_ai.models import FalconMemory
from ee.falcon_ai.tests import test_memory_write_access as tool_route
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

scope_state = tool_route.scope_state
scope_no_egress = tool_route.scope_no_egress
memory_state = tool_route.memory_state
snapshot = tool_route.snapshot
downgrade = tool_route.downgrade

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.parametrize("scope_state", ["absent"], indirect=True),
]

LIST_URL = "/falcon-ai/memory/"
SENTENCE = "Workspace write access is required to change shared memories."
NOT_FOUND = "Memory not found"
OPERATIONS = ["create", "update", "delete"]


def send(method, user, organization, workspace, data=None, memory_id=None):
    """A request straight to the memory view, made in the given context."""
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        factory = APIRequestFactory()
        if memory_id is None:
            view, kwargs, path = views_memory.MemoryListView, {}, LIST_URL
        else:
            view = views_memory.MemoryDeleteView
            kwargs = {"memory_id": memory_id}
            path = f"{LIST_URL}{memory_id}/"
        if method == "post":
            request = factory.post(path, data, format="json")
        else:
            request = getattr(factory, method)(path)
        force_authenticate(request, user=user)
        request.organization = organization
        request.workspace = workspace
        return view.as_view()(request, **kwargs)
    finally:
        clear_workspace_context()


def change(state, operation, user, organization=None, workspace=None, memory=None):
    """Create, overwrite or delete a memory as ``user``."""
    organization = state.org if organization is None else organization
    workspace = state.private if workspace is None else workspace
    if operation == "delete":
        target = state.memory if memory is None else memory
        return send("delete", user, organization, workspace, memory_id=target.pk)
    key = "new-memory" if operation == "create" else state.memory.key
    data = {"key": key, "value": "replacement value"}
    return send("post", user, organization, workspace, data)


def other_workspace(state):
    workspace = Workspace.objects.create(
        name="Another workspace", organization=state.org, created_by=state.owner
    )
    memory = FalconMemory.no_workspace_objects.create(
        organization=state.org,
        workspace=workspace,
        key="other-setup",
        value="another workspace's value",
        source="user",
        created_by=state.owner,
    )
    return workspace, memory


def other_organization(state):
    organization = Organization.objects.create(name="Another organization")
    workspace = Workspace.objects.create(
        name="Another organization's workspace",
        organization=organization,
        created_by=state.owner,
    )
    memory = FalconMemory.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        key="other-setup",
        value="another organization's value",
        source="user",
        created_by=state.owner,
    )
    return organization, workspace, memory


def refused(response):
    return response.status_code == 403 and response.data["detail"] == SENTENCE


def test_memory_urls_reach_the_memory_views(memory_state):
    memory_id = memory_state.memory.pk
    assert resolve(LIST_URL).func.view_class is views_memory.MemoryListView
    detail = resolve(f"{LIST_URL}{memory_id}/").func.view_class
    assert detail is views_memory.MemoryDeleteView


# A read-only member is refused, and nothing changes.


@pytest.mark.parametrize("operation", OPERATIONS)
def test_read_only_member_cannot_change_shared_memory(memory_state, operation):
    state = memory_state
    downgrade(state)
    before = snapshot()

    response = change(state, operation, state.member)

    assert snapshot() == before
    assert response.status_code == 403
    assert response.data["detail"] == SENTENCE


@pytest.mark.parametrize(
    "target", ["own-workspace", "other-workspace", "other-organization", "unknown"]
)
def test_read_only_member_gets_one_answer_for_every_memory_id(memory_state, target):
    state = memory_state
    _, same_org_memory = other_workspace(state)
    _, _, foreign_memory = other_organization(state)
    downgrade(state)
    memory = {
        "own-workspace": state.memory,
        "other-workspace": same_org_memory,
        "other-organization": foreign_memory,
        "unknown": FalconMemory(id=uuid.uuid4()),
    }[target]
    before = snapshot()

    response = change(state, "delete", state.member, memory=memory)

    assert snapshot() == before
    assert response.status_code == 403
    assert response.data["detail"] == SENTENCE


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "revocation",
    ["inactive-user", "workspace-of-another-organization", "writer-check-error"],
)
def test_rest_memory_changes_fail_closed(
    memory_state, monkeypatch, operation, revocation
):
    state = memory_state
    workspace = state.private
    memory = state.memory
    if revocation == "inactive-user":
        User.objects.filter(pk=state.member.pk).update(is_active=False)
        assert state.member.is_active  # The signed-in principal is stale.
    elif revocation == "workspace-of-another-organization":
        _, workspace, memory = other_organization(state)
    else:
        monkeypatch.setattr(
            User,
            "can_write_to_workspace",
            Mock(side_effect=RuntimeError("test failure")),
        )
    before = snapshot()

    response = change(
        state, operation, state.member, workspace=workspace, memory=memory
    )

    assert snapshot() == before
    assert refused(response)


def test_delete_without_a_workspace_changes_nothing(memory_state):
    state = memory_state
    assert state.member.can_write_to_workspace(state.private)
    before = snapshot()

    response = send("delete", state.member, state.org, None, memory_id=state.memory.pk)

    assert snapshot() == before
    assert refused(response)


# What a read-only member and a writer still do.


def test_read_only_member_still_lists_shared_memories(memory_state):
    state = memory_state
    downgrade(state)
    before = snapshot()

    response = send("get", state.member, state.org, state.private)

    assert response.status_code == 200
    rows = [(row["key"], row["value"]) for row in response.data["results"]]
    assert rows == [(state.memory.key, state.memory.value)]
    assert snapshot() == before


def writer(state, actor):
    if actor == "org-owner":
        return state.owner
    if actor == "workspace-admin":
        WorkspaceMembership._base_manager.filter(pk=state.grant.pk).update(
            role=OrganizationRoles.WORKSPACE_ADMIN, level=Level.WORKSPACE_ADMIN
        )
    elif actor == "org-admin":
        OrganizationMembership._base_manager.filter(pk=state.membership.pk).update(
            role=OrganizationRoles.ADMIN, level=Level.ADMIN
        )
        WorkspaceMembership._base_manager.filter(pk=state.grant.pk).delete()
    return state.member


@pytest.mark.parametrize(
    "actor", ["member", "workspace-admin", "org-admin", "org-owner"]
)
@pytest.mark.parametrize("operation", OPERATIONS)
def test_writer_can_change_shared_memory(memory_state, actor, operation):
    state = memory_state
    user = writer(state, actor)
    assert User.objects.get(pk=user.pk).can_write_to_workspace(state.private)

    response = change(state, operation, user)

    rows = FalconMemory._base_manager.filter(
        workspace=state.private, organization=state.org
    )
    if operation == "delete":
        assert response.status_code == 204
        assert not rows.exists()
        return
    assert response.status_code == (201 if operation == "create" else 200)
    key = "new-memory" if operation == "create" else state.memory.key
    memory = rows.get(key=key)
    assert memory.value == "replacement value"
    assert memory.created_by_id == user.pk
    assert memory.source == "user"
    assert rows.count() == (2 if operation == "create" else 1)
    if operation == "create":
        state.memory.refresh_from_db()
        assert state.memory.value == "other writer's original value"
        assert state.memory.created_by_id == state.owner.pk


def stored(memory):
    """Every stored field of the memory, read anew."""
    return list(FalconMemory._base_manager.filter(pk=memory.pk).values())


@pytest.mark.parametrize("target", ["other-workspace", "other-organization"])
def test_writer_cannot_delete_another_workspaces_memory(memory_state, target):
    state = memory_state
    if target == "other-workspace":
        _, memory = other_workspace(state)
    else:
        _, _, memory = other_organization(state)
    before = stored(memory)
    missing = FalconMemory(id=uuid.uuid4())

    response = change(state, "delete", state.member, memory=memory)
    unknown = change(state, "delete", state.member, memory=missing)

    assert before and stored(memory) == before
    assert response.status_code == 404
    assert response.data["detail"] == NOT_FOUND
    assert unknown.status_code == response.status_code
    assert unknown.data["detail"] == response.data["detail"]


@pytest.mark.parametrize("target", ["other-workspace", "other-organization"])
def test_writer_post_never_overwrites_another_workspaces_memory(memory_state, target):
    state = memory_state
    if target == "other-workspace":
        _, memory = other_workspace(state)
    else:
        _, _, memory = other_organization(state)
    before = stored(memory)
    data = {"key": memory.key, "value": "replacement value"}

    response = send("post", state.member, state.org, state.private, data)

    assert before and stored(memory) == before
    assert response.status_code == 201
    created = FalconMemory._base_manager.get(workspace=state.private, key=memory.key)
    assert created.pk != memory.pk
    assert created.organization_id == state.org.pk
    assert created.value == "replacement value"
