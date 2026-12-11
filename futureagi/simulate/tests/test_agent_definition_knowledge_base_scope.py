"""Organization scoping for linking a knowledge base on agent definitions.

Creating, editing, or updating an agent definition accepts a knowledge_base
only from the caller's organization (both with and without an active
workspace), and rejects a foreign, soft-deleted, or unknown id with the same
validation error without exposing internal exception details.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization
from model_hub.models.develop_dataset import KnowledgeBaseFile
from simulate.models import AgentDefinition
from simulate.serializers.agent_definition import AgentDefinitionUpdateSerializer
from simulate.views.agent_definition import (
    AgentDefinitionOperationsViewSet,
    CreateAgentDefinitionView,
    EditAgentDefinitionView,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

CREATE_URL = "/simulate/agent-definitions/create/"
EDIT_URL = "/simulate/agent-definitions/{}/edit/"
OPERATIONS_URL = "/simulate/api/agent-definition-operations/"
KB_NOT_FOUND = "Knowledge base not found in your organization."


def _call(
    method,
    view,
    path,
    payload,
    *,
    user,
    organization,
    workspace,
    **view_kwargs,
):
    clear_workspace_context()
    factory = APIRequestFactory()
    request = getattr(factory, method)(path, payload, format="json")
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    set_workspace_context(
        workspace=workspace,
        organization=organization,
        user=user,
    )
    try:
        response = view(request, **view_kwargs)
        if hasattr(response, "render"):
            response.render()
        return response
    finally:
        clear_workspace_context()


def _json(response):
    return json.loads(response.content.decode("utf-8"))


def _create_payload(name, *, knowledge_base=None):
    payload = {
        "agent_name": name,
        "agent_type": "text",
        "inbound": True,
        "commit_message": "Initial version",
        "languages": ["en"],
        "description": "Text agent for knowledge base scoping tests",
    }
    if knowledge_base is not None:
        payload["knowledge_base"] = knowledge_base
    return payload


def _operations_payload(name, *, knowledge_base=None):
    payload = {
        "agent_name": name,
        "agent_type": "text",
        "inbound": True,
        "languages": ["en"],
        "description": "Operations agent for knowledge base scoping tests",
    }
    if knowledge_base is not None:
        payload["knowledge_base"] = knowledge_base
    return payload


def _agent(organization, workspace, *, knowledge_base=None):
    clear_workspace_context()
    return AgentDefinition.no_workspace_objects.create(
        agent_name="Scoped KB Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for knowledge base scoping tests",
        organization=organization,
        workspace=workspace,
        knowledge_base=knowledge_base,
        languages=["en"],
    )


@pytest.fixture
def kb_scope(organization, user, workspace):
    clear_workspace_context()
    other_org = Organization.objects.create(name="Other KB Organization")
    own_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Own KB",
        organization=organization,
        workspace=workspace,
    )
    foreign_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Foreign KB",
        organization=other_org,
        workspace=None,
    )
    deleted_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Deleted Own KB",
        organization=organization,
        workspace=workspace,
        deleted=True,
    )
    return SimpleNamespace(
        org=organization,
        user=user,
        workspace=workspace,
        own_kb=own_kb,
        foreign_kb=foreign_kb,
        deleted_kb=deleted_kb,
    )


@pytest.mark.parametrize("with_workspace", [True, False])
def test_create_accepts_own_org_knowledge_base(kb_scope, with_workspace):
    ws = kb_scope.workspace if with_workspace else None
    response = _call(
        "post",
        CreateAgentDefinitionView.as_view(),
        CREATE_URL,
        _create_payload("Own KB Agent", knowledge_base=str(kb_scope.own_kb.id)),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    agent_id = _json(response)["agent"]["id"]
    stored = AgentDefinition.no_workspace_objects.get(pk=agent_id)
    assert stored.knowledge_base_id == kb_scope.own_kb.id


@pytest.mark.parametrize("with_workspace", [True, False])
def test_create_rejects_foreign_and_unknown_knowledge_base_with_same_error(
    kb_scope, with_workspace
):
    ws = kb_scope.workspace if with_workspace else None
    view = CreateAgentDefinitionView.as_view()
    foreign_name = f"Foreign Create {uuid.uuid4().hex[:8]}"
    unknown_name = f"Unknown Create {uuid.uuid4().hex[:8]}"

    foreign_resp = _call(
        "post",
        view,
        CREATE_URL,
        _create_payload(foreign_name, knowledge_base=str(kb_scope.foreign_kb.id)),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
    )
    unknown_resp = _call(
        "post",
        view,
        CREATE_URL,
        _create_payload(unknown_name, knowledge_base=str(uuid.uuid4())),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
    )

    assert foreign_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    foreign_body = _json(foreign_resp)
    unknown_body = _json(unknown_resp)
    assert foreign_body == unknown_body
    assert foreign_body["details"]["knowledge_base"] == [KB_NOT_FOUND]
    assert not AgentDefinition.no_workspace_objects.filter(
        agent_name__in=[foreign_name, unknown_name]
    ).exists()


def test_create_returns_generic_server_error_message(kb_scope):
    sentinel = "secret-constraint-detail-create"
    with patch.object(
        CreateAgentDefinitionView,
        "_create_agent",
        side_effect=RuntimeError(sentinel),
    ):
        response = _call(
            "post",
            CreateAgentDefinitionView.as_view(),
            CREATE_URL,
            _create_payload("Unexpected Create Error"),
            user=kb_scope.user,
            organization=kb_scope.org,
            workspace=kb_scope.workspace,
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert sentinel not in response.content.decode("utf-8")
    assert _json(response)["detail"] == "Failed to create agent definition"


@pytest.mark.parametrize("with_workspace", [True, False])
def test_edit_accepts_own_org_and_clearing_knowledge_base(kb_scope, with_workspace):
    ws = kb_scope.workspace if with_workspace else None
    agent = _agent(kb_scope.org, ws)
    view = EditAgentDefinitionView.as_view()
    path = EDIT_URL.format(agent.id)

    link_resp = _call(
        "put",
        view,
        path,
        {"knowledge_base": str(kb_scope.own_kb.id)},
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        agent_id=agent.id,
    )
    assert link_resp.status_code == status.HTTP_200_OK, link_resp.content
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id

    clear_resp = _call(
        "put",
        view,
        path,
        {"knowledge_base": None},
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        agent_id=agent.id,
    )
    assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.content
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id is None


@pytest.mark.parametrize("with_workspace", [True, False])
def test_edit_rejects_foreign_and_unknown_knowledge_base_with_same_error(
    kb_scope, with_workspace
):
    ws = kb_scope.workspace if with_workspace else None
    agent = _agent(kb_scope.org, ws, knowledge_base=kb_scope.own_kb)
    original_name = agent.agent_name
    view = EditAgentDefinitionView.as_view()
    path = EDIT_URL.format(agent.id)

    foreign_resp = _call(
        "put",
        view,
        path,
        {
            "agent_name": "Should Not Persist",
            "knowledge_base": str(kb_scope.foreign_kb.id),
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        agent_id=agent.id,
    )
    unknown_resp = _call(
        "put",
        view,
        path,
        {
            "agent_name": "Should Not Persist",
            "knowledge_base": str(uuid.uuid4()),
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        agent_id=agent.id,
    )

    assert foreign_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    foreign_body = _json(foreign_resp)
    unknown_body = _json(unknown_resp)
    assert foreign_body == unknown_body
    assert foreign_body["details"]["knowledge_base"] == [KB_NOT_FOUND]
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id
    assert stored.agent_name == original_name


def test_edit_returns_generic_server_error_message(kb_scope):
    agent = _agent(kb_scope.org, kb_scope.workspace)
    sentinel = "secret-constraint-detail-edit"
    with patch(
        "simulate.views.agent_definition.validate_agent_edit_changes",
        side_effect=RuntimeError(sentinel),
    ):
        response = _call(
            "put",
            EditAgentDefinitionView.as_view(),
            EDIT_URL.format(agent.id),
            {"agent_name": "Unexpected Edit Error"},
            user=kb_scope.user,
            organization=kb_scope.org,
            workspace=kb_scope.workspace,
            agent_id=agent.id,
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert sentinel not in response.content.decode("utf-8")
    assert _json(response)["detail"] == "Failed to update agent definition"


@pytest.mark.parametrize("with_workspace", [True, False])
def test_operations_create_scopes_knowledge_base_to_org(kb_scope, with_workspace):
    ws = kb_scope.workspace if with_workspace else None
    view = AgentDefinitionOperationsViewSet.as_view({"post": "create"})

    own_resp = _call(
        "post",
        view,
        OPERATIONS_URL,
        _operations_payload("Own Ops", knowledge_base=str(kb_scope.own_kb.id)),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
    )
    assert own_resp.status_code == status.HTTP_201_CREATED, own_resp.content
    created_id = _json(own_resp)["id"]
    stored = AgentDefinition.no_workspace_objects.get(pk=created_id)
    assert stored.knowledge_base_id == kb_scope.own_kb.id

    foreign_name = f"Foreign Ops {uuid.uuid4().hex[:8]}"
    unknown_name = f"Unknown Ops {uuid.uuid4().hex[:8]}"
    foreign_resp = _call(
        "post",
        view,
        OPERATIONS_URL,
        _operations_payload(
            foreign_name,
            knowledge_base=str(kb_scope.foreign_kb.id),
        ),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
    )
    unknown_resp = _call(
        "post",
        view,
        OPERATIONS_URL,
        _operations_payload(unknown_name, knowledge_base=str(uuid.uuid4())),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
    )

    assert foreign_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    foreign_body = _json(foreign_resp)
    unknown_body = _json(unknown_resp)
    assert foreign_body == unknown_body
    details = foreign_body.get("details", foreign_body)
    assert details["knowledge_base"] == [KB_NOT_FOUND]
    assert not AgentDefinition.no_workspace_objects.filter(
        agent_name__in=[foreign_name, unknown_name]
    ).exists()


@pytest.mark.parametrize("with_workspace", [True, False])
@pytest.mark.parametrize("method", ["put", "patch"])
def test_operations_update_and_patch_scope_knowledge_base_to_org(
    kb_scope, with_workspace, method
):
    ws = kb_scope.workspace if with_workspace else None
    agent = _agent(kb_scope.org, ws)
    action = "update" if method == "put" else "partial_update"
    view = AgentDefinitionOperationsViewSet.as_view({method: action})
    path = f"{OPERATIONS_URL}{agent.id}/"

    def _payload(kb_id):
        if method == "put":
            return _operations_payload("Updated Ops Agent", knowledge_base=kb_id)
        return {"knowledge_base": kb_id}

    own_resp = _call(
        method,
        view,
        path,
        _payload(str(kb_scope.own_kb.id)),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        pk=agent.id,
    )
    assert own_resp.status_code == status.HTTP_200_OK, own_resp.content
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id

    foreign_resp = _call(
        method,
        view,
        path,
        _payload(str(kb_scope.foreign_kb.id)),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        pk=agent.id,
    )
    unknown_resp = _call(
        method,
        view,
        path,
        _payload(str(uuid.uuid4())),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        pk=agent.id,
    )

    assert foreign_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    foreign_body = _json(foreign_resp)
    unknown_body = _json(unknown_resp)
    assert foreign_body == unknown_body
    details = foreign_body.get("details", foreign_body)
    assert details["knowledge_base"] == [KB_NOT_FOUND]
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id


def test_deleted_own_org_knowledge_base_is_rejected_like_unknown(kb_scope):
    agent = _agent(kb_scope.org, kb_scope.workspace)
    cases = [
        (
            "post",
            CreateAgentDefinitionView.as_view(),
            CREATE_URL,
            lambda kb_id: _create_payload("Deleted Create", knowledge_base=kb_id),
            {},
        ),
        (
            "put",
            EditAgentDefinitionView.as_view(),
            EDIT_URL.format(agent.id),
            lambda kb_id: {"knowledge_base": kb_id},
            {"agent_id": agent.id},
        ),
        (
            "post",
            AgentDefinitionOperationsViewSet.as_view({"post": "create"}),
            OPERATIONS_URL,
            lambda kb_id: _operations_payload("Deleted Ops", knowledge_base=kb_id),
            {},
        ),
    ]

    for method, view, path, build_payload, view_kwargs in cases:
        deleted_resp = _call(
            method,
            view,
            path,
            build_payload(str(kb_scope.deleted_kb.id)),
            user=kb_scope.user,
            organization=kb_scope.org,
            workspace=kb_scope.workspace,
            **view_kwargs,
        )
        unknown_resp = _call(
            method,
            view,
            path,
            build_payload(str(uuid.uuid4())),
            user=kb_scope.user,
            organization=kb_scope.org,
            workspace=kb_scope.workspace,
            **view_kwargs,
        )
        assert deleted_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert _json(deleted_resp) == _json(unknown_resp)


def test_update_serializer_scopes_knowledge_base_without_workspace(kb_scope):
    agent = _agent(kb_scope.org, None)
    request = APIRequestFactory().put("/")
    request.organization = kb_scope.org
    request.workspace = None
    request.user = kb_scope.user
    clear_workspace_context()
    set_workspace_context(
        workspace=None,
        organization=kb_scope.org,
        user=kb_scope.user,
    )
    try:
        own = AgentDefinitionUpdateSerializer(
            agent,
            data={"knowledge_base": str(kb_scope.own_kb.id)},
            partial=True,
            context={"request": request},
        )
        assert own.is_valid(), own.errors

        foreign = AgentDefinitionUpdateSerializer(
            agent,
            data={"knowledge_base": str(kb_scope.foreign_kb.id)},
            partial=True,
            context={"request": request},
        )
        unknown = AgentDefinitionUpdateSerializer(
            agent,
            data={"knowledge_base": str(uuid.uuid4())},
            partial=True,
            context={"request": request},
        )
        assert not foreign.is_valid()
        assert not unknown.is_valid()
        assert foreign.errors == unknown.errors
        assert foreign.errors["knowledge_base"] == [KB_NOT_FOUND]
    finally:
        clear_workspace_context()
