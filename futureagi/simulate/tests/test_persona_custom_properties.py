"""Persona custom_properties validation supports both single and multiple values."""

from __future__ import annotations

import pytest

from simulate.models.persona import Persona
from simulate.serializers.persona import PersonaCreateSerializer


def _payload(custom_properties):
    return {
        "name": "Multi-value Persona",
        "description": "Persona with custom properties",
        "simulation_type": "text",
        "language": ["en"],
        "location": [Persona.LocationChoices.choices[0][0]],
        "personality": [Persona.PersonalityChoices.choices[0][0]],
        "communication_style": [Persona.CommunicationStyleChoices.choices[0][0]],
        "custom_properties": custom_properties,
    }


@pytest.mark.parametrize(
    "custom_properties",
    [
        {"tier": "enterprise"},
        {"interests": ["music", "sports"], "tier": "enterprise"},
        {"age": 42, "vip": True, "discount": 0.5},
        {"open_orders": 0, "vip": False},
        {"lucky_numbers": [7, 13]},
        {"address": {"city": "Pune"}},
    ],
)
def test_persona_serializer_accepts_single_and_multi_value_custom_properties(
    custom_properties,
):
    serializer = PersonaCreateSerializer(data=_payload(custom_properties))
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["metadata"] == custom_properties


@pytest.mark.parametrize(
    "custom_properties",
    [
        {"interests": []},
        {"interests": ["music", "   "]},
        {"interests": ["music", None]},
        {"tier": "   "},
        {"tier": None},
        {"address": {}},
        {"": "value"},
    ],
)
def test_persona_serializer_rejects_empty_custom_property_values(custom_properties):
    serializer = PersonaCreateSerializer(data=_payload(custom_properties))
    assert not serializer.is_valid()
    assert "custom_properties" in serializer.errors
