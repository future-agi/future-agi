"""Unit tests enforcing the max_length=40 cap on skill tool_names."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory

from ee.falcon_ai.serializers_contracts import SkillUpdateRequestSerializer
from ee.falcon_ai.serializers_skills import MAX_SKILL_TOOL_NAMES, SkillCreateSerializer
from ee.falcon_ai.views_skills import SkillDetailView, SkillListView


def _tool_names(count: int) -> list[str]:
    return [f"tool_{i}" for i in range(count)]


def _create_payload(count: int) -> dict:
    return {
        "name": "Pinned Tool Skill",
        "description": "Tests tool cap",
        "instructions": "Use pinned tools.",
        "tool_names": _tool_names(count),
        "trigger_phrases": ["run pinned"],
    }


@pytest.mark.unit
def test_skill_create_serializer_allows_exact_limit():
    serializer = SkillCreateSerializer(data=_create_payload(MAX_SKILL_TOOL_NAMES))
    assert serializer.is_valid(), serializer.errors
    assert len(serializer.validated_data["tool_names"]) == MAX_SKILL_TOOL_NAMES


@pytest.mark.unit
def test_skill_create_serializer_rejects_above_limit():
    serializer = SkillCreateSerializer(data=_create_payload(MAX_SKILL_TOOL_NAMES + 1))
    assert not serializer.is_valid()
    assert "tool_names" in serializer.errors


@pytest.mark.unit
def test_skill_update_serializer_allows_exact_limit():
    serializer = SkillUpdateRequestSerializer(
        data={"tool_names": _tool_names(MAX_SKILL_TOOL_NAMES)}
    )
    assert serializer.is_valid(), serializer.errors
    assert len(serializer.validated_data["tool_names"]) == MAX_SKILL_TOOL_NAMES


@pytest.mark.unit
def test_skill_update_serializer_rejects_above_limit():
    serializer = SkillUpdateRequestSerializer(
        data={"tool_names": _tool_names(MAX_SKILL_TOOL_NAMES + 1)}
    )
    assert not serializer.is_valid()
    assert "tool_names" in serializer.errors


@pytest.mark.unit
def test_skill_create_and_patch_views_return_400_above_limit():
    factory = APIRequestFactory()
    user = SimpleNamespace(is_authenticated=True, id="user-1")
    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1")

    create_request = factory.post(
        "/falcon-ai/skills/",
        _create_payload(MAX_SKILL_TOOL_NAMES + 1),
        format="json",
    )
    create_request.user = user
    create_request.organization = org
    create_request.workspace = workspace
    with (
        patch.object(SkillListView, "authentication_classes", []),
        patch.object(SkillListView, "permission_classes", []),
        patch("ee.falcon_ai.views_skills.scoped_workspace", return_value=workspace),
    ):
        create_resp = SkillListView.as_view()(create_request)
    assert create_resp.status_code == 400

    patch_request = factory.patch(
        "/falcon-ai/skills/00000000-0000-0000-0000-000000000001/",
        {"tool_names": _tool_names(MAX_SKILL_TOOL_NAMES + 1)},
        format="json",
    )
    patch_request.user = user
    patch_request.organization = org
    patch_request.workspace = workspace
    with (
        patch.object(SkillDetailView, "authentication_classes", []),
        patch.object(SkillDetailView, "permission_classes", []),
    ):
        patch_resp = SkillDetailView.as_view()(
            patch_request, skill_id="00000000-0000-0000-0000-000000000001"
        )
    assert patch_resp.status_code == 400
