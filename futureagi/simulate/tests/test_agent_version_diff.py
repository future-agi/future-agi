"""
Unit and API integration tests for Agent Version Diff and Changelog.

Tests cover:
- compute_prompt_diff (unified diff, structured line chunks, added/removed counts)
- compute_parameter_diff (modified, added, removed parameters)
- compute_performance_delta (score, pass_rate, test_count and per-template deltas)
- generate_change_summary (human-readable bullet points)
- compare_agent_versions (full comparison service)
- get_agent_changelog (full changelog generation across versions)
- AgentVersionDiffView API (GET /simulate/agent-definitions/{id}/versions/diff/)
- AgentVersionChangelogView API (GET /simulate/agent-definitions/{id}/versions/changelog/)
"""

from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.serializers.response.agent_version_diff import TemplateDeltaSerializer
from simulate.services.agent_version_diff import (
    compute_parameter_diff,
    compute_performance_delta,
    compute_prompt_diff,
    generate_change_summary,
    get_agent_changelog,
)
from simulate.views.agent_version_diff import (
    AgentVersionChangelogView,
    AgentVersionDiffView,
)

# ============================================================================
# Unit Tests for Pure Service Functions
# ============================================================================


def test_compute_prompt_diff_no_changes():
    prompt = "You are a customer support agent. Be polite and helpful."
    result = compute_prompt_diff(prompt, prompt)

    assert result["has_changes"] is False
    assert result["added_lines"] == 0
    assert result["removed_lines"] == 0
    assert len(result["chunks"]) == 1
    assert result["chunks"][0]["type"] == "unchanged"


def test_compute_prompt_diff_with_modifications():
    prompt_a = "You are a support agent.\nNever give refunds."
    prompt_b = (
        "You are a support agent.\nYou may issue refunds up to $50.\nAlways be polite."
    )

    result = compute_prompt_diff(prompt_a, prompt_b)

    assert result["has_changes"] is True
    assert result["removed_lines"] == 1
    assert result["added_lines"] == 2
    assert "Never give refunds" in result["unified_diff"]
    assert "You may issue refunds up to $50" in result["unified_diff"]

    types = [chunk["type"] for chunk in result["chunks"]]
    assert "unchanged" in types
    assert "removed" in types
    assert "added" in types


def test_compute_prompt_diff_empty_inputs():
    result = compute_prompt_diff(None, "New prompt")
    assert result["has_changes"] is True
    assert result["added_lines"] == 1
    assert result["removed_lines"] == 0

    result2 = compute_prompt_diff("Old prompt", "")
    assert result2["has_changes"] is True
    assert result2["added_lines"] == 0
    assert result2["removed_lines"] == 1


def test_compute_parameter_diff():
    snapshot_a = {
        "model": "gpt-4o",
        "provider": "vapi",
        "language": "en",
        "inbound": True,
        "old_setting": "deprecated",
    }
    snapshot_b = {
        "model": "claude-3-5-sonnet",
        "provider": "vapi",
        "language": "es",
        "inbound": True,
        "new_setting": "enabled",
    }

    changes = compute_parameter_diff(snapshot_a, snapshot_b)
    change_map = {c["key"]: c for c in changes}

    assert "model" in change_map
    assert change_map["model"]["change_type"] == "modified"
    assert change_map["model"]["base_value"] == "gpt-4o"
    assert change_map["model"]["target_value"] == "claude-3-5-sonnet"

    assert "language" in change_map
    assert change_map["language"]["change_type"] == "modified"

    assert "new_setting" in change_map
    assert change_map["new_setting"]["change_type"] == "added"

    assert "old_setting" in change_map
    assert change_map["old_setting"]["change_type"] == "removed"

    # Inbound and provider were unchanged, so they should not appear in diff
    assert "inbound" not in change_map
    assert "provider" not in change_map


def test_compute_performance_delta():
    version_a = MagicMock()
    version_a.score = 7.5
    version_a.pass_rate = 75.0
    version_a.test_count = 10

    version_b = MagicMock()
    version_b.score = 8.8
    version_b.pass_rate = 88.0
    version_b.test_count = 25

    with patch(
        "simulate.services.agent_version_diff._get_version_eval_summary",
        return_value=[],
    ):
        deltas = compute_performance_delta(
            version_a, version_b, include_template_evals=False
        )

    assert deltas["score"]["base"] == 7.5
    assert deltas["score"]["target"] == 8.8
    assert deltas["score"]["delta"] == 1.3

    assert deltas["pass_rate"]["base"] == 75.0
    assert deltas["pass_rate"]["target"] == 88.0
    assert deltas["pass_rate"]["delta"] == 13.0

    assert deltas["test_count"]["base"] == 10
    assert deltas["test_count"]["target"] == 25
    assert deltas["test_count"]["delta"] == 15


def _summary(template_id, output_type, value, name=None):
    """A template summary with the keys ``_calculate_template_summary`` returns."""
    total_key = {
        "Pass/Fail": "total_pass_rate",
        "score": "total_avg",
        "choices": "total_choices_avg",
    }[output_type]
    return {
        "name": f"{template_id} name" if name is None else name,
        "id": template_id,
        "output_type": output_type,
        "result": [],
        total_key: value,
    }


def _delta_row(template_id, base, target, delta, name=None):
    return {
        "template_id": template_id,
        "template_name": name or f"{template_id} name",
        "base_average_score": base,
        "target_average_score": target,
        "score_delta": delta,
    }


def _template_deltas(base_summary, target_summary):
    version = MagicMock(score=None, pass_rate=None, test_count=0)
    with patch(
        "simulate.services.agent_version_diff._get_version_eval_summary",
        side_effect=[base_summary, target_summary],
    ):
        return compute_performance_delta(version, version)["template_deltas"]


@pytest.mark.parametrize(
    ("output_type", "base", "target", "delta"),
    [
        ("score", 62.5, 80.0, 17.5),
        ("score", 80.1, 79.9, -0.2),
        ("Pass/Fail", 66.67, 100.0, 33.33),
        ("Pass/Fail", 50.0, 50.0, 0.0),
        # Zero is a figure, not a missing one.
        ("Pass/Fail", 0.0, 100.0, 100.0),
        ("score", 40.0, 0.0, -40.0),
        # Nothing graded in a version leaves its figure and the delta null.
        ("score", None, 80.0, None),
        ("Pass/Fail", 0.0, None, None),
        ("Pass/Fail", None, None, None),
    ],
)
def test_template_delta_of_a_shared_template(output_type, base, target, delta):
    rows = _template_deltas(
        [_summary("t1", output_type, base)], [_summary("t1", output_type, target)]
    )

    assert rows == [_delta_row("t1", base, target, delta)]


def test_template_deltas_list_removed_and_added_templates():
    """Rows keep the base order, then the templates only the target has."""
    rows = _template_deltas(
        [_summary("removed", "score", 70.0), _summary("kept", "Pass/Fail", 50.0)],
        [_summary("added", "score", 90.0), _summary("kept", "Pass/Fail", 75.0)],
    )

    assert rows == [
        _delta_row("removed", 70.0, None, None),
        _delta_row("kept", 50.0, 75.0, 25.0),
        _delta_row("added", None, 90.0, None),
    ]


def test_template_deltas_when_one_version_has_no_summaries():
    summary = [_summary("t1", "score", 70.0)]

    assert _template_deltas(summary, []) == [_delta_row("t1", 70.0, None, None)]
    assert _template_deltas([], summary) == [_delta_row("t1", None, 70.0, None)]
    assert _template_deltas([], []) == []


def test_template_deltas_of_a_choices_template_have_no_average():
    """Label shares are not an average, and leave the other rows in place."""
    rows = _template_deltas(
        [_summary("mood", "choices", {"warm": 100.0}), _summary("t1", "score", 60.0)],
        [_summary("mood", "choices", None), _summary("t1", "score", 70.0)],
    )

    assert rows == [
        _delta_row("mood", None, None, None),
        _delta_row("t1", 60.0, 70.0, 10.0),
    ]


def test_template_delta_name_prefers_the_target_and_falls_back_to_the_id():
    rows = _template_deltas(
        [_summary("t1", "score", 1.0, "Old"), _summary("t2", "score", 1.0, "")],
        [_summary("t1", "score", 1.0, "New"), _summary("t2", "score", 1.0, "")],
    )

    assert rows == [
        _delta_row("t1", 1.0, 1.0, 0.0, "New"),
        _delta_row("t2", 1.0, 1.0, 0.0, "t2"),
    ]


def test_generate_change_summary():
    prompt_diff = {"has_changes": True, "added_lines": 3, "removed_lines": 1}
    param_diff = [
        {
            "key": "model",
            "change_type": "modified",
            "base_value": "gpt-4o",
            "target_value": "claude-3-5-sonnet",
        }
    ]
    perf_delta = {
        "score": {"delta": 1.2},
        "pass_rate": {"delta": 8.5},
    }

    bullets = generate_change_summary(prompt_diff, param_diff, perf_delta)

    assert any("Prompt updated (+3, -1 lines)" in b for b in bullets)
    assert any(
        "model changed from 'gpt-4o' to 'claude-3-5-sonnet'" in b for b in bullets
    )
    assert any("Overall score changed by +1.2" in b for b in bullets)
    assert any("Pass rate changed by +8.5%" in b for b in bullets)


# ============================================================================
# API View Integration Tests
# ============================================================================


@pytest.fixture
def org_and_user(db):
    org = Organization.objects.create(name="Test Org")
    user = User.objects.create_user(
        email="test_diff@futureagi.com",
        password="testpassword",
        organization=org,
    )
    workspace = Workspace.objects.create(name="Default", organization=org)
    return org, user, workspace


@pytest.fixture
def agent_with_two_versions(db, org_and_user):
    org, user, workspace = org_and_user
    agent = AgentDefinition.objects.create(
        agent_name="Support Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+18005550199",
        inbound=True,
        description="Version 1 prompt: You are a support assistant.",
        organization=org,
        workspace=workspace,
        model="gpt-4o",
        provider="vapi",
    )

    v1 = agent.create_version(
        description="Version 1 prompt: You are a support assistant.",
        commit_message="Initial release",
        status=AgentVersion.StatusChoices.ARCHIVED,
    )
    v1.score = 7.0
    v1.pass_rate = 70.0
    v1.test_count = 10
    v1.save()

    # Modify agent for version 2
    agent.description = (
        "Version 2 prompt: You are a helpful support agent. Always be polite."
    )
    agent.model = "claude-3-5-sonnet"
    agent.save()

    v2 = agent.create_version(
        description="Version 2 prompt: You are a helpful support agent. Always be polite.",
        commit_message="Upgraded model and refined prompt",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    v2.score = 8.5
    v2.pass_rate = 85.0
    v2.test_count = 20
    v2.save()

    return agent, v1, v2


@pytest.mark.django_db
def test_agent_version_diff_api_success(org_and_user, agent_with_two_versions):
    org, user, workspace = org_and_user
    agent, v1, v2 = agent_with_two_versions

    factory = APIRequestFactory()
    url = f"/simulate/agent-definitions/{agent.id}/versions/diff/?base_version_id={v1.id}&target_version_id={v2.id}"
    request = factory.get(url)
    force_authenticate(request, user=user)
    request.organization = org

    view = AgentVersionDiffView.as_view()
    response = view(request, agent_id=agent.id)

    assert response.status_code == status.HTTP_200_OK
    data = response.data["result"]

    # Verify base and target metadata
    assert data["base_version"]["version_number"] == 1
    assert data["target_version"]["version_number"] == 2

    # Verify performance deltas
    assert data["performance_delta"]["score"]["delta"] == 1.5
    assert data["performance_delta"]["pass_rate"]["delta"] == 15.0

    # Verify prompt diff
    assert data["prompt_diff"]["has_changes"] is True
    assert len(data["prompt_diff"]["chunks"]) > 0

    # Verify summary
    assert len(data["summary"]) > 0


def _make_builtin_template(name, output_type_normalized):
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        owner=OwnerChoices.SYSTEM.value,
        output_type_normalized=output_type_normalized,
    )
    # Pin the built-in shape, whatever a save fills in from the context.
    EvalTemplate._base_manager.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    return template


@pytest.mark.django_db
def test_agent_version_diff_api_returns_template_deltas(
    org_and_user, agent_with_two_versions
):
    """The rows come from the graded calls of each version."""
    org, user, workspace = org_and_user
    agent, v1, v2 = agent_with_two_versions
    run_test = RunTest.no_workspace_objects.create(
        name="Diff run", agent_definition=agent, organization=org, workspace=workspace
    )
    scenario = Scenarios.no_workspace_objects.create(
        name="Diff scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=org,
        workspace=workspace,
    )
    gate, accuracy, mood = (
        SimulateEvalConfig.objects.create(
            name=name,
            eval_template=_make_builtin_template(name, output_type),
            run_test=run_test,
        )
        for name, output_type in [
            ("diff_gate", "pass_fail"),
            ("diff_accuracy", "percentage"),
            ("diff_mood", "deterministic"),
        ]
    )
    graded = {
        v1: [("Passed", 0.8), ("Failed", 0.4)],
        v2: [("Passed", 0.9), ("Passed", 0.7)],
    }
    for version, cells in graded.items():
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            agent_definition=agent,
            agent_version=version,
        )
        for verdict, score in cells:
            outputs = [
                (gate, verdict, "Pass/Fail"),
                (accuracy, score, "score"),
                (mood, "warm", "choices"),
            ]
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                agent_version=version,
                status="completed",
                eval_outputs={
                    str(config.id): {
                        "name": config.name,
                        "status": "completed",
                        "output": output,
                        "output_type": output_type,
                    }
                    for config, output, output_type in outputs
                },
            )

    request = APIRequestFactory().get(
        f"/simulate/agent-definitions/{agent.id}/versions/diff/",
        {"base_version_id": str(v1.id), "target_version_id": str(v2.id)},
    )
    force_authenticate(request, user=user)
    request.organization = org
    response = AgentVersionDiffView.as_view()(request, agent_id=agent.id)

    assert response.status_code == status.HTTP_200_OK
    rows = response.data["result"]["performance_delta"]["template_deltas"]
    expected = [
        (gate, 50.0, 100.0, 50.0),
        (accuracy, 60.0, 80.0, 20.0),
        (mood, None, None, None),
    ]
    assert sorted(rows, key=lambda row: row["template_name"]) == sorted(
        (
            _delta_row(str(config.eval_template_id), base, target, delta, config.name)
            for config, base, target, delta in expected
        ),
        key=lambda row: row["template_name"],
    )
    serializer = TemplateDeltaSerializer(data=rows, many=True)
    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
def test_agent_version_diff_api_missing_params(org_and_user, agent_with_two_versions):
    org, user, _ = org_and_user
    agent, v1, _ = agent_with_two_versions

    factory = APIRequestFactory()
    url = (
        f"/simulate/agent-definitions/{agent.id}/versions/diff/?base_version_id={v1.id}"
    )
    request = factory.get(url)
    force_authenticate(request, user=user)
    request.organization = org

    view = AgentVersionDiffView.as_view()
    response = view(request, agent_id=agent.id)

    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_agent_version_diff_api_not_found(org_and_user, agent_with_two_versions):
    org, user, _ = org_and_user
    agent, v1, _ = agent_with_two_versions
    import uuid

    factory = APIRequestFactory()
    url = f"/simulate/agent-definitions/{agent.id}/versions/diff/?base_version_id={v1.id}&target_version_id={uuid.uuid4()}"
    request = factory.get(url)
    force_authenticate(request, user=user)
    request.organization = org

    view = AgentVersionDiffView.as_view()
    response = view(request, agent_id=agent.id)

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_agent_version_changelog_api_success(org_and_user, agent_with_two_versions):
    org, user, _ = org_and_user
    agent, v1, v2 = agent_with_two_versions

    factory = APIRequestFactory()
    url = f"/simulate/agent-definitions/{agent.id}/versions/changelog/"
    request = factory.get(url)
    force_authenticate(request, user=user)
    request.organization = org

    view = AgentVersionChangelogView.as_view()
    response = view(request, agent_id=agent.id)

    assert response.status_code == status.HTTP_200_OK
    changelog = response.data["result"]

    assert len(changelog) == 2
    # Newest version first
    assert changelog[0]["version_number"] == 2
    assert changelog[0]["is_active"] is True
    assert changelog[1]["version_number"] == 1
    assert changelog[1]["changes_summary"] == ["Initial release"]


@pytest.mark.django_db
def test_agent_version_diff_api_invalid_uuid_returns_400(
    org_and_user, agent_with_two_versions
):
    org, user, _ = org_and_user
    agent, v1, _ = agent_with_two_versions

    factory = APIRequestFactory()
    url = f"/simulate/agent-definitions/{agent.id}/versions/diff/?base_version_id={v1.id}&target_version_id=not-a-uuid"
    request = factory.get(url)
    force_authenticate(request, user=user)
    request.organization = org

    view = AgentVersionDiffView.as_view()
    response = view(request, agent_id=agent.id)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "not-a-uuid" not in str(response.data)


@pytest.mark.django_db
def test_agent_changelog_skips_soft_deleted_prior_version(agent_with_two_versions):
    agent, v1, v2 = agent_with_two_versions

    agent.description = "Version 3 prompt: You are a concise support agent."
    agent.save()
    v3 = agent.create_version(
        description="Version 3 prompt: You are a concise support agent.",
        commit_message="Tightened prompt",
        status=AgentVersion.StatusChoices.ACTIVE,
    )

    # Soft-delete the middle version; v3 must be compared against v1,
    # not labelled as the initial release.
    v2.deleted = True
    v2.save()

    changelog = get_agent_changelog(agent)

    assert [e["version_number"] for e in changelog] == [v3.version_number, 1]
    assert changelog[0]["changes_summary"] != ["Initial release"]
    assert changelog[1]["changes_summary"] == ["Initial release"]
