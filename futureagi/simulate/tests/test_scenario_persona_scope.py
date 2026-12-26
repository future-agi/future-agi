"""Scenario creation only accepts personas the caller may use."""

import uuid
from types import SimpleNamespace

import pytest

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, Persona
from simulate.serializers.requests.scenarios import ScenarioCreateRequestSerializer


def _persona(persona_type, organization=None, workspace=None, **extra):
    if persona_type == Persona.PersonaType.SYSTEM:
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            get_current_organization,
            get_current_workspace,
            set_workspace_context,
        )

        saved_workspace = get_current_workspace()
        saved_organization = get_current_organization()
        clear_workspace_context()
        try:
            return Persona.no_workspace_objects.create(
                persona_type=persona_type,
                organization=None,
                workspace=None,
                name="Scope Persona",
                description="Synthetic persona",
                **extra,
            )
        finally:
            set_workspace_context(
                workspace=saved_workspace, organization=saved_organization
            )
    return Persona.no_workspace_objects.create(
        persona_type=persona_type,
        organization=organization,
        workspace=workspace,
        name="Scope Persona",
        description="Synthetic persona",
        **extra,
    )


def _agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Scope Agent",
        description="Synthetic agent",
        agent_type="text",
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


def _serializer(organization, workspace, user, personas):
    request = SimpleNamespace(organization=organization, workspace=workspace, user=user)
    return ScenarioCreateRequestSerializer(
        data={
            "name": "Scenario",
            "kind": "graph",
            "graph": {"nodes": []},
            "agent_definition_id": str(_agent(organization, workspace).id),
            "personas": [str(p) for p in personas],
        },
        context={"request": request},
    )


@pytest.mark.django_db
def test_own_and_built_in_personas_are_accepted(organization, workspace, user):
    own = _persona(Persona.PersonaType.WORKSPACE, organization, workspace)
    built_in = _persona(Persona.PersonaType.SYSTEM)

    serializer = _serializer(organization, workspace, user, [own.id, built_in.id])

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["personas"] == [own.id, built_in.id]


@pytest.mark.django_db
def test_another_organizations_persona_is_refused(organization, workspace, user):
    other = Organization.objects.create(name="Second organization")
    foreign = _persona(Persona.PersonaType.WORKSPACE, other)

    serializer = _serializer(organization, workspace, user, [foreign.id])

    assert not serializer.is_valid()
    assert list(serializer.errors) == ["personas"]
    assert str(foreign.id) not in str(serializer.errors)


@pytest.mark.django_db
def test_same_organization_other_workspace_persona_is_refused(
    organization, workspace, user
):
    other_workspace = Workspace.no_workspace_objects.create(
        name="Scope Other Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    sibling = _persona(Persona.PersonaType.WORKSPACE, organization, other_workspace)

    serializer = _serializer(organization, workspace, user, [sibling.id])

    assert not serializer.is_valid()
    assert list(serializer.errors) == ["personas"]


@pytest.mark.django_db
def test_one_foreign_id_refuses_the_whole_list(organization, workspace, user):
    other = Organization.objects.create(name="Second organization")
    own = _persona(Persona.PersonaType.WORKSPACE, organization, workspace)
    foreign = _persona(Persona.PersonaType.WORKSPACE, other)

    serializer = _serializer(organization, workspace, user, [own.id, foreign.id])

    assert not serializer.is_valid()
    assert list(serializer.errors) == ["personas"]


@pytest.mark.django_db
def test_unknown_and_deleted_personas_are_refused(organization, workspace, user):
    gone = _persona(
        Persona.PersonaType.WORKSPACE, organization, workspace, deleted=True
    )

    for ids in ([uuid.uuid4()], [gone.id]):
        serializer = _serializer(organization, workspace, user, ids)
        assert not serializer.is_valid()
        assert list(serializer.errors) == ["personas"]
