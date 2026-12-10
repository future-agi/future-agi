"""Scenario creation only accepts personas the caller may use."""

import uuid
from types import SimpleNamespace

import pytest

from accounts.models import Organization
from simulate.models import Persona
from simulate.serializers.requests.scenarios import ScenarioCreateRequestSerializer


def _persona(persona_type, organization=None, workspace=None, **extra):
    return Persona.no_workspace_objects.create(
        persona_type=persona_type,
        organization=organization,
        workspace=workspace,
        name="Scope Persona",
        description="Synthetic persona",
        **extra,
    )


def _serializer(organization, user, personas):
    request = SimpleNamespace(organization=organization, user=user)
    return ScenarioCreateRequestSerializer(
        data={"name": "Scenario", "personas": [str(p) for p in personas]},
        context={"request": request},
    )


@pytest.mark.django_db
def test_own_and_built_in_personas_are_accepted(organization, workspace, user):
    own = _persona(Persona.PersonaType.WORKSPACE, organization, workspace)
    built_in = _persona(Persona.PersonaType.SYSTEM)

    serializer = _serializer(organization, user, [own.id, built_in.id])

    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
def test_another_organizations_persona_is_refused(organization, user):
    other = Organization.objects.create(name="Second organization")
    foreign = _persona(Persona.PersonaType.WORKSPACE, other)

    serializer = _serializer(organization, user, [foreign.id])

    assert not serializer.is_valid()
    assert "personas" in serializer.errors


@pytest.mark.django_db
def test_one_foreign_id_refuses_the_whole_list(organization, workspace, user):
    other = Organization.objects.create(name="Second organization")
    own = _persona(Persona.PersonaType.WORKSPACE, organization, workspace)
    foreign = _persona(Persona.PersonaType.WORKSPACE, other)

    serializer = _serializer(organization, user, [own.id, foreign.id])

    assert not serializer.is_valid()
    assert "personas" in serializer.errors


@pytest.mark.django_db
def test_unknown_and_deleted_personas_are_refused(organization, workspace, user):
    gone = _persona(
        Persona.PersonaType.WORKSPACE, organization, workspace, deleted=True
    )

    for ids in ([uuid.uuid4()], [gone.id]):
        serializer = _serializer(organization, user, ids)
        assert not serializer.is_valid()
        assert "personas" in serializer.errors
