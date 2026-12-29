"""Organization and workspace scoping for agent definition knowledge bases.

Creating, editing, updating, versioning, or restoring an agent definition
accepts a knowledge_base only from the agent's own organization and workspace
(never widened by a request without a workspace or a fallback workspace), and
returns the same 400 validation envelope for foreign, other-workspace,
soft-deleted, or unknown ids while keeping server error responses sanitized.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate
from structlog.testing import capture_logs

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import KnowledgeBaseFile
from simulate.models import AgentDefinition, AgentVersion
from simulate.serializers.agent_definition import AgentDefinitionUpdateSerializer
from simulate.services.agent_definition import KNOWLEDGE_BASE_NOT_FOUND
from simulate.views.agent_definition import (
    AgentDefinitionOperationsViewSet,
    CreateAgentDefinitionView,
    EditAgentDefinitionView,
)
from simulate.views.agent_version import (
    CreateAgentVersionView,
    RestoreAgentVersionView,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.services.observability_switch import ObservabilityProjectError

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

CREATE_URL = "/simulate/agent-definitions/create/"
EDIT_URL = "/simulate/agent-definitions/{}/edit/"
VERSION_CREATE_URL = "/simulate/agent-definitions/{}/versions/create/"
VERSION_RESTORE_URL = "/simulate/agent-definitions/{}/versions/{}/restore/"
OPERATIONS_URL = "/simulate/api/agent-definition-operations/"
OBS_PROJECT_ERROR = "observability project could not be created"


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


def _assert_kb_refused(body):
    assert body["code"] == "does_not_exist"
    details = body.get("details", body)
    assert details["knowledge_base"] == [KNOWLEDGE_BASE_NOT_FOUND]


def _assert_error_logged(records, event):
    matching = [record for record in records if record.get("event") == event]
    assert len(matching) == 1
    assert matching[0]["log_level"] == "error"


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


def _version_with_snapshot_kb(agent, kb_id):
    clear_workspace_context()
    version = agent.create_version(
        description="Snapshot version",
        commit_message="Snapshot",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    snapshot = version.create_snapshot(commit_message="Snapshot")
    snapshot["knowledge_base"] = str(kb_id) if kb_id is not None else None
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(
        configuration_snapshot=snapshot,
    )
    return AgentVersion.no_workspace_objects.get(pk=version.pk)


@pytest.fixture
def kb_scope(organization, user, workspace):
    clear_workspace_context()
    other_org = Organization.objects.create(name="Other KB Organization")
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other KB Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    own_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Own KB",
        organization=organization,
        workspace=workspace,
    )
    other_ws_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Other Workspace KB",
        organization=organization,
        workspace=other_workspace,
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
        other_workspace=other_workspace,
        own_kb=own_kb,
        other_ws_kb=other_ws_kb,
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
def test_create_rejects_foreign_other_workspace_and_unknown_kb_with_same_error(
    kb_scope, with_workspace
):
    ws = kb_scope.workspace if with_workspace else None
    view = CreateAgentDefinitionView.as_view()
    foreign_name = f"Foreign Create {uuid.uuid4().hex[:8]}"
    other_ws_name = f"Other WS Create {uuid.uuid4().hex[:8]}"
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
    other_ws_resp = _call(
        "post",
        view,
        CREATE_URL,
        _create_payload(
            other_ws_name,
            knowledge_base=str(kb_scope.other_ws_kb.id),
        ),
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
    assert other_ws_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    foreign_body = _json(foreign_resp)
    other_ws_body = _json(other_ws_resp)
    unknown_body = _json(unknown_resp)
    assert foreign_body == unknown_body
    assert other_ws_body == unknown_body
    _assert_kb_refused(foreign_body)
    assert not AgentDefinition.no_workspace_objects.filter(
        agent_name__in=[foreign_name, other_ws_name, unknown_name]
    ).exists()


def test_create_user_workspace_fallback_scopes_knowledge_base(kb_scope):
    kb_scope.user.workspace = kb_scope.other_workspace
    try:
        for view, path, build_payload, id_key in (
            (
                CreateAgentDefinitionView.as_view(),
                CREATE_URL,
                _create_payload,
                "agent",
            ),
            (
                AgentDefinitionOperationsViewSet.as_view({"post": "create"}),
                OPERATIONS_URL,
                _operations_payload,
                None,
            ),
        ):
            ok_name = f"Fallback OK {uuid.uuid4().hex[:8]}"
            ok_resp = _call(
                "post",
                view,
                path,
                build_payload(
                    ok_name,
                    knowledge_base=str(kb_scope.other_ws_kb.id),
                ),
                user=kb_scope.user,
                organization=kb_scope.org,
                workspace=None,
            )
            assert ok_resp.status_code == status.HTTP_201_CREATED, ok_resp.content
            body = _json(ok_resp)
            agent_id = body[id_key]["id"] if id_key else body["id"]
            stored = AgentDefinition.no_workspace_objects.get(pk=agent_id)
            assert stored.workspace_id == kb_scope.other_workspace.id
            assert stored.knowledge_base_id == kb_scope.other_ws_kb.id

            bad_name = f"Fallback Default KB {uuid.uuid4().hex[:8]}"
            bad_resp = _call(
                "post",
                view,
                path,
                build_payload(bad_name, knowledge_base=str(kb_scope.own_kb.id)),
                user=kb_scope.user,
                organization=kb_scope.org,
                workspace=None,
            )
            unknown_resp = _call(
                "post",
                view,
                path,
                build_payload(bad_name, knowledge_base=str(uuid.uuid4())),
                user=kb_scope.user,
                organization=kb_scope.org,
                workspace=None,
            )
            assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST
            assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
            bad_body = _json(bad_resp)
            assert bad_body == _json(unknown_resp)
            _assert_kb_refused(bad_body)
            assert not AgentDefinition.no_workspace_objects.filter(
                agent_name=bad_name
            ).exists()
    finally:
        delattr(kb_scope.user, "workspace")


def test_create_returns_generic_server_error_message(kb_scope):
    sentinel = "secret-constraint-detail-create"
    with (
        patch.object(
            CreateAgentDefinitionView,
            "_create_agent",
            side_effect=RuntimeError(sentinel),
        ),
        capture_logs() as records,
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
    _assert_error_logged(records, "create_agent_definition_failed")

    with (
        patch.object(
            CreateAgentDefinitionView,
            "_create_agent",
            side_effect=ObservabilityProjectError(OBS_PROJECT_ERROR),
        ),
        capture_logs() as project_records,
    ):
        project_resp = _call(
            "post",
            CreateAgentDefinitionView.as_view(),
            CREATE_URL,
            _create_payload("Observability Project Create Error"),
            user=kb_scope.user,
            organization=kb_scope.org,
            workspace=kb_scope.workspace,
        )

    assert project_resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert OBS_PROJECT_ERROR in _json(project_resp)["detail"]
    _assert_error_logged(project_records, "create_agent_definition_failed")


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
def test_edit_rejects_foreign_other_workspace_and_unknown_kb_with_same_error(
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
    other_ws_resp = _call(
        "put",
        view,
        path,
        {
            "agent_name": "Should Not Persist",
            "knowledge_base": str(kb_scope.other_ws_kb.id),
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
    assert other_ws_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    foreign_body = _json(foreign_resp)
    other_ws_body = _json(other_ws_resp)
    unknown_body = _json(unknown_resp)
    assert foreign_body == unknown_body
    assert other_ws_body == unknown_body
    _assert_kb_refused(foreign_body)
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id
    assert stored.agent_name == original_name


def test_edit_in_other_workspace_rejects_default_workspace_kb(kb_scope):
    agent = _agent(kb_scope.org, kb_scope.other_workspace)
    view = EditAgentDefinitionView.as_view()
    path = EDIT_URL.format(agent.id)

    own_ws_resp = _call(
        "put",
        view,
        path,
        {"knowledge_base": str(kb_scope.other_ws_kb.id)},
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=kb_scope.other_workspace,
        agent_id=agent.id,
    )
    assert own_ws_resp.status_code == status.HTTP_200_OK, own_ws_resp.content
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.other_ws_kb.id

    default_kb_resp = _call(
        "put",
        view,
        path,
        {"knowledge_base": str(kb_scope.own_kb.id)},
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=kb_scope.other_workspace,
        agent_id=agent.id,
    )
    unknown_resp = _call(
        "put",
        view,
        path,
        {"knowledge_base": str(uuid.uuid4())},
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=kb_scope.other_workspace,
        agent_id=agent.id,
    )
    assert default_kb_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    default_body = _json(default_kb_resp)
    assert default_body == _json(unknown_resp)
    _assert_kb_refused(default_body)
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.other_ws_kb.id


def test_edit_returns_generic_server_error_message(kb_scope):
    agent = _agent(kb_scope.org, kb_scope.workspace)
    sentinel = "secret-constraint-detail-edit"
    with (
        patch(
            "simulate.views.agent_definition.validate_agent_edit_changes",
            side_effect=RuntimeError(sentinel),
        ),
        capture_logs() as records,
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
    _assert_error_logged(records, "update_agent_definition_failed")

    with (
        patch(
            "simulate.views.agent_definition.validate_agent_edit_changes",
            side_effect=ObservabilityProjectError(OBS_PROJECT_ERROR),
        ),
        capture_logs() as project_records,
    ):
        project_resp = _call(
            "put",
            EditAgentDefinitionView.as_view(),
            EDIT_URL.format(agent.id),
            {"agent_name": "Observability Project Edit Error"},
            user=kb_scope.user,
            organization=kb_scope.org,
            workspace=kb_scope.workspace,
            agent_id=agent.id,
        )

    assert project_resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert OBS_PROJECT_ERROR in _json(project_resp)["detail"]
    _assert_error_logged(project_records, "update_agent_definition_failed")


@pytest.mark.parametrize("with_workspace", [True, False])
def test_operations_create_scopes_knowledge_base_to_agent_workspace(
    kb_scope, with_workspace
):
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
    other_ws_name = f"Other WS Ops {uuid.uuid4().hex[:8]}"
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
    other_ws_resp = _call(
        "post",
        view,
        OPERATIONS_URL,
        _operations_payload(
            other_ws_name,
            knowledge_base=str(kb_scope.other_ws_kb.id),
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
    assert other_ws_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    foreign_body = _json(foreign_resp)
    other_ws_body = _json(other_ws_resp)
    unknown_body = _json(unknown_resp)
    assert foreign_body == unknown_body
    assert other_ws_body == unknown_body
    _assert_kb_refused(foreign_body)
    assert not AgentDefinition.no_workspace_objects.filter(
        agent_name__in=[foreign_name, other_ws_name, unknown_name]
    ).exists()


@pytest.mark.parametrize("with_workspace", [True, False])
@pytest.mark.parametrize("method", ["put", "patch"])
def test_operations_update_and_patch_scope_knowledge_base_to_agent_workspace(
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
    other_ws_resp = _call(
        method,
        view,
        path,
        _payload(str(kb_scope.other_ws_kb.id)),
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
    assert other_ws_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    foreign_body = _json(foreign_resp)
    other_ws_body = _json(other_ws_resp)
    unknown_body = _json(unknown_resp)
    assert foreign_body == unknown_body
    assert other_ws_body == unknown_body
    _assert_kb_refused(foreign_body)
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id


@pytest.mark.parametrize("method", ["put", "patch"])
def test_operations_owner_without_workspace_scopes_update_to_agent_workspace(
    kb_scope, method
):
    agent = _agent(kb_scope.org, kb_scope.other_workspace)
    action = "update" if method == "put" else "partial_update"
    view = AgentDefinitionOperationsViewSet.as_view({method: action})
    path = f"{OPERATIONS_URL}{agent.id}/"

    def _payload(kb_id):
        if method == "put":
            return _operations_payload("Owner No WS Update", knowledge_base=kb_id)
        return {"knowledge_base": kb_id}

    own_ws_resp = _call(
        method,
        view,
        path,
        _payload(str(kb_scope.other_ws_kb.id)),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=None,
        pk=agent.id,
    )
    assert own_ws_resp.status_code == status.HTTP_200_OK, own_ws_resp.content
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.other_ws_kb.id

    default_kb_resp = _call(
        method,
        view,
        path,
        _payload(str(kb_scope.own_kb.id)),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=None,
        pk=agent.id,
    )
    foreign_resp = _call(
        method,
        view,
        path,
        _payload(str(kb_scope.foreign_kb.id)),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=None,
        pk=agent.id,
    )
    unknown_resp = _call(
        method,
        view,
        path,
        _payload(str(uuid.uuid4())),
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=None,
        pk=agent.id,
    )

    assert default_kb_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert foreign_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    default_body = _json(default_kb_resp)
    unknown_body = _json(unknown_resp)
    assert default_body == unknown_body
    assert _json(foreign_resp) == unknown_body
    _assert_kb_refused(default_body)
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.other_ws_kb.id


@pytest.mark.parametrize("with_workspace", [True, False])
def test_create_version_scopes_knowledge_base_to_agent_workspace(
    kb_scope, with_workspace
):
    ws = kb_scope.workspace if with_workspace else None
    agent = _agent(kb_scope.org, ws)
    view = CreateAgentVersionView.as_view()
    path = VERSION_CREATE_URL.format(agent.id)

    own_resp = _call(
        "post",
        view,
        path,
        {
            "knowledge_base": str(kb_scope.own_kb.id),
            "commit_message": "Link own KB",
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        agent_id=agent.id,
    )
    assert own_resp.status_code == status.HTTP_201_CREATED, own_resp.content
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id
    version_count = AgentVersion.no_workspace_objects.filter(
        agent_definition=agent
    ).count()

    other_ws_resp = _call(
        "post",
        view,
        path,
        {
            "knowledge_base": str(kb_scope.other_ws_kb.id),
            "commit_message": "Other workspace KB",
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        agent_id=agent.id,
    )
    foreign_resp = _call(
        "post",
        view,
        path,
        {
            "knowledge_base": str(kb_scope.foreign_kb.id),
            "commit_message": "Foreign org KB",
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        agent_id=agent.id,
    )
    unknown_resp = _call(
        "post",
        view,
        path,
        {
            "knowledge_base": str(uuid.uuid4()),
            "commit_message": "Unknown KB",
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=ws,
        agent_id=agent.id,
    )

    assert other_ws_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert foreign_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    other_ws_body = _json(other_ws_resp)
    unknown_body = _json(unknown_resp)
    assert other_ws_body == unknown_body
    assert _json(foreign_resp) == unknown_body
    _assert_kb_refused(other_ws_body)
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id
    assert (
        AgentVersion.no_workspace_objects.filter(agent_definition=agent).count()
        == version_count
    )


def test_create_version_in_other_workspace_rejects_default_workspace_kb(kb_scope):
    agent = _agent(kb_scope.org, kb_scope.other_workspace)
    view = CreateAgentVersionView.as_view()
    path = VERSION_CREATE_URL.format(agent.id)

    own_ws_resp = _call(
        "post",
        view,
        path,
        {
            "knowledge_base": str(kb_scope.other_ws_kb.id),
            "commit_message": "Own non-default KB",
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=kb_scope.other_workspace,
        agent_id=agent.id,
    )
    assert own_ws_resp.status_code == status.HTTP_201_CREATED, own_ws_resp.content
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.other_ws_kb.id

    default_kb_resp = _call(
        "post",
        view,
        path,
        {
            "knowledge_base": str(kb_scope.own_kb.id),
            "commit_message": "Default workspace KB",
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=kb_scope.other_workspace,
        agent_id=agent.id,
    )
    unknown_resp = _call(
        "post",
        view,
        path,
        {
            "knowledge_base": str(uuid.uuid4()),
            "commit_message": "Unknown KB",
        },
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=kb_scope.other_workspace,
        agent_id=agent.id,
    )
    assert default_kb_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown_resp.status_code == status.HTTP_400_BAD_REQUEST
    default_body = _json(default_kb_resp)
    assert default_body == _json(unknown_resp)
    _assert_kb_refused(default_body)
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.other_ws_kb.id


def test_restore_from_snapshot_clears_out_of_scope_knowledge_base(kb_scope):
    agent = _agent(kb_scope.org, kb_scope.workspace, knowledge_base=kb_scope.own_kb)
    for bad_kb in (kb_scope.foreign_kb, kb_scope.other_ws_kb, kb_scope.deleted_kb):
        AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
            knowledge_base=kb_scope.own_kb,
        )
        version = _version_with_snapshot_kb(agent, bad_kb.id)
        restored = version.restore_from_snapshot(
            organization_id=kb_scope.org.id,
            workspace=kb_scope.workspace,
        )
        assert restored.knowledge_base_id is None
        stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
        assert stored.knowledge_base_id is None

    valid_version = _version_with_snapshot_kb(agent, kb_scope.own_kb.id)
    restored_valid = valid_version.restore_from_snapshot(
        organization_id=kb_scope.org.id,
        workspace=kb_scope.workspace,
    )
    assert restored_valid.knowledge_base_id == kb_scope.own_kb.id
    stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
    assert stored.knowledge_base_id == kb_scope.own_kb.id

    other_agent = _agent(
        kb_scope.org,
        kb_scope.other_workspace,
        knowledge_base=kb_scope.other_ws_kb,
    )
    default_kb_version = _version_with_snapshot_kb(other_agent, kb_scope.own_kb.id)
    restore_view = RestoreAgentVersionView.as_view()
    restore_resp = _call(
        "post",
        restore_view,
        VERSION_RESTORE_URL.format(other_agent.id, default_kb_version.id),
        {},
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=kb_scope.other_workspace,
        agent_id=other_agent.id,
        version_id=default_kb_version.id,
    )
    assert restore_resp.status_code == status.HTTP_200_OK, restore_resp.content
    stored_other = AgentDefinition.no_workspace_objects.get(pk=other_agent.pk)
    assert stored_other.knowledge_base_id is None

    own_ws_version = _version_with_snapshot_kb(other_agent, kb_scope.other_ws_kb.id)
    ok_restore = _call(
        "post",
        restore_view,
        VERSION_RESTORE_URL.format(other_agent.id, own_ws_version.id),
        {},
        user=kb_scope.user,
        organization=kb_scope.org,
        workspace=kb_scope.other_workspace,
        agent_id=other_agent.id,
        version_id=own_ws_version.id,
    )
    assert ok_restore.status_code == status.HTTP_200_OK, ok_restore.content
    stored_other = AgentDefinition.no_workspace_objects.get(pk=other_agent.pk)
    assert stored_other.knowledge_base_id == kb_scope.other_ws_kb.id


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
        (
            "post",
            CreateAgentVersionView.as_view(),
            VERSION_CREATE_URL.format(agent.id),
            lambda kb_id: {
                "knowledge_base": kb_id,
                "commit_message": "Deleted KB",
            },
            {"agent_id": agent.id},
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
        deleted_body = _json(deleted_resp)
        assert deleted_body == _json(unknown_resp)
        _assert_kb_refused(deleted_body)


def test_update_serializer_scopes_knowledge_base_to_agent_workspace(kb_scope):
    legacy_agent = _agent(kb_scope.org, None)
    other_ws_agent = _agent(kb_scope.org, kb_scope.other_workspace)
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
            legacy_agent,
            data={"knowledge_base": str(kb_scope.own_kb.id)},
            partial=True,
            context={"request": request},
        )
        assert own.is_valid(), own.errors

        for bad_kb_id in (
            str(kb_scope.other_ws_kb.id),
            str(kb_scope.foreign_kb.id),
        ):
            bad = AgentDefinitionUpdateSerializer(
                legacy_agent,
                data={"knowledge_base": bad_kb_id},
                partial=True,
                context={"request": request},
            )
            unknown = AgentDefinitionUpdateSerializer(
                legacy_agent,
                data={"knowledge_base": str(uuid.uuid4())},
                partial=True,
                context={"request": request},
            )
            assert not bad.is_valid()
            assert not unknown.is_valid()
            assert bad.errors == unknown.errors
            assert bad.errors["knowledge_base"] == [KNOWLEDGE_BASE_NOT_FOUND]

        other_ok = AgentDefinitionUpdateSerializer(
            other_ws_agent,
            data={"knowledge_base": str(kb_scope.other_ws_kb.id)},
            partial=True,
            context={"request": request},
        )
        assert other_ok.is_valid(), other_ok.errors

        other_bad = AgentDefinitionUpdateSerializer(
            other_ws_agent,
            data={"knowledge_base": str(kb_scope.own_kb.id)},
            partial=True,
            context={"request": request},
        )
        assert not other_bad.is_valid()
        assert other_bad.errors["knowledge_base"] == [KNOWLEDGE_BASE_NOT_FOUND]
    finally:
        clear_workspace_context()
