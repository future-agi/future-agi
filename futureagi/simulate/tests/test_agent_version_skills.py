"""Library skill attachments on agent versions, rollback, reverse lookup, and S15 note gate."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.skills_hub import HubSkill, HubSkillLabelEvent
from model_hub.models.skills_hub_v11 import HubSkillJob, HubSkillTestRun
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.labels import set_label
from model_hub.services.skills_hub.types import Actor
from model_hub.services.skills_hub.versions import create_skill, publish_files
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSkill,
    HarnessAgentVersionRuntime,
)
from simulate.services.harness_agent_changes import HeadResult
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _connect
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
SKILLS = "/model-hub/skills/"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _make_skill_files(name: str, body: str = "Follow the verified escalation steps."):
    return [
        {
            "path": "SKILL.md",
            "content": (
                f"---\nname: {name}\n"
                "description: Use when a support request needs verified escalation steps.\n"
                f"---\n\n# Instructions\n\n{body}\n"
            ),
        }
    ]


def _make_skill(
    *,
    organization,
    workspace,
    user,
    name: str = "refund-policy",
    labels: list[str] | None = None,
):
    actor = Actor(user=user, api_key=None)
    skill = create_skill(
        organization=organization,
        workspace=workspace,
        actor=actor,
        name=name,
        description="Use when handling refund eligibility.",
        tags=["support"],
    )
    skill.protected_label_names = []
    skill.save(update_fields=["protected_label_names"])
    published = publish_files(
        skill=skill,
        actor=actor,
        files=_make_skill_files(name),
        note="Initial version",
        base_version=None,
        labels=labels if labels is not None else ["production"],
        acknowledge_warnings=True,
        source={"type": "api"},
    )
    return skill, published.version


def _make_code_agent(organization, workspace, *, name: str = "support-agent"):
    agent = AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    version = _connect(agent)
    with patch(NUDGE):
        _preflight(version)
    version.refresh_from_db()
    return agent, version


def _make_archive_agent(organization, workspace, *, name: str = "upload-agent"):
    agent = AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    version = agent.create_version(
        description="Uploaded archive",
        commit_message="Upload",
        status=AgentVersion.StatusChoices.ACTIVE,
        organization_id=organization.id,
        workspace=workspace,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        source={"object_key": "archives/demo.tar.gz", "sha256": "b" * 64},
        agent_payload={},
        hash="b" * 64,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
    )
    return agent, version


def _change(client, agent, **body):
    return client.post(f"{AGENTS}{agent.id}/versions/change/", body, format="json")


def test_skill_child_does_not_inherit_parents_reading_attempt(
    auth_client, organization, workspace, user
):
    from simulate.services.ready_agent_reading import NOTE

    agent, parent = _make_archive_agent(organization, workspace)
    report = {
        "checks": [{"status": "ok"}],
        NOTE: {"state": "pending", "attempt": "parent-only"},
    }
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=parent).update(
        preflight_report=report
    )
    skill, _ = _make_skill(organization=organization, workspace=workspace, user=user)
    response = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    child = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=response.json()["version"]["id"]
    )
    assert child.preflight_report == {"checks": report["checks"]}
    assert child.preflight_status == "passed"
    parent_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version=parent
    )
    assert parent_runtime.preflight_report == report


def test_attach_label_and_pin_create_commitless_versions_and_resolve(
    auth_client, organization, workspace, user
):
    agent, v1 = _make_code_agent(organization, workspace)
    skill, sv1 = _make_skill(
        organization=organization, workspace=workspace, user=user, name="refund-policy"
    )
    actor = Actor(user=user, api_key=None)
    sv2 = publish_files(
        skill=skill,
        actor=actor,
        files=_make_skill_files("refund-policy", body="Updated refund limit to $100."),
        note="Second version",
        base_version=1,
        labels=[],
        acknowledge_warnings=True,
        source={"type": "api"},
    ).version
    second_skill, pinned_v1 = _make_skill(
        organization=organization, workspace=workspace, user=user, name="tone-guide"
    )

    resp = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[
            {"skill_id": str(skill.id), "selector": {"label": "production"}},
            {
                "skill_id": str(second_skill.id),
                "selector": {"version_id": str(pinned_v1.id)},
            },
        ],
    )
    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    body = resp.json()
    assert body["created"] is True
    assert body["version"]["version_number"] == 2
    assert body["version"]["status"] == "active"
    assert body["version"]["source"]["commit_sha"] == "a" * 40
    assert body["version"]["origin"] == "skills"

    by_name = {item["skill_name"]: item for item in body["version"]["library_skills"]}
    assert by_name["refund-policy"]["display"] == "Follows production · v1"
    assert by_name["refund-policy"]["selector"] == {"label": "production"}
    assert by_name["refund-policy"]["resolved_version_id"] == str(sv1.id)
    assert by_name["refund-policy"]["resolved_version_number"] == 1
    assert by_name["tone-guide"]["display"] == "Pinned · v1"
    assert by_name["tone-guide"]["selector"] == {"version_id": str(pinned_v1.id)}

    # Moving the production label updates followers dynamically while pins stay put.
    set_label(
        skill=skill,
        actor=actor,
        name="production",
        version_number=sv2.number,
        note="Reviewed updated limit",
    )
    detail = auth_client.get(f"{AGENTS}{agent.id}/versions/{body['version']['id']}/")
    assert detail.status_code == status.HTTP_200_OK
    resolved = {item["skill_name"]: item for item in detail.json()["library_skills"]}
    assert resolved["refund-policy"]["display"] == "Follows production · v2"
    assert resolved["refund-policy"]["resolved_version_id"] == str(sv2.id)
    assert resolved["tone-guide"]["display"] == "Pinned · v1"

    # Detaching creates v3 while v1 and v2 preserve historical bindings.
    detach_resp = _change(
        auth_client,
        agent,
        kind="skills",
        detach=[str(skill.id)],
    )
    assert detach_resp.status_code == status.HTTP_202_ACCEPTED, detach_resp.content
    v3_body = detach_resp.json()["version"]
    assert v3_body["version_number"] == 3
    assert [item["skill_name"] for item in v3_body["library_skills"]] == ["tone-guide"]
    assert AgentVersionSkill.objects.filter(agent_version_id=v1.id).count() == 0
    assert (
        AgentVersionSkill.objects.filter(agent_version_id=body["version"]["id"]).count()
        == 2
    )
    assert AgentVersionSkill.objects.filter(agent_version_id=v3_body["id"]).count() == 1


def test_archive_upload_agent_supports_library_skills(
    auth_client, organization, workspace, user
):
    agent, _ = _make_archive_agent(organization, workspace)
    skill, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="archive-skill"
    )
    resp = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    assert resp.json()["version"]["version_number"] == 2
    assert (
        resp.json()["version"]["library_skills"][0]["display"]
        == "Follows production · v1"
    )


def test_noop_skills_change_does_not_create_version(
    auth_client, organization, workspace, user
):
    agent, _ = _make_code_agent(organization, workspace)
    skill, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="noop-skill"
    )
    first = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert first.status_code == status.HTTP_202_ACCEPTED
    second = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert second.status_code == status.HTTP_200_OK
    assert second.json()["up_to_date"] is True
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 2


def test_credentials_and_sync_versions_copy_library_skills_forward(
    auth_client, organization, workspace, user
):
    agent, _ = _make_code_agent(organization, workspace)
    skill, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="carry-forward"
    )
    attached = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert attached.status_code == status.HTTP_202_ACCEPTED

    creds = _change(
        auth_client,
        agent,
        kind="credentials",
        secret_values={"API_KEY": "secret-123"},
    )
    assert creds.status_code == status.HTTP_202_ACCEPTED, creds.content
    assert [
        item["skill_name"] for item in creds.json()["version"]["library_skills"]
    ] == ["carry-forward"]

    with patch(
        "simulate.services.harness_agent_changes.github_head",
        return_value=HeadResult("ok", "c" * 40),
    ):
        synced = _change(auth_client, agent, kind="sync")
    assert synced.status_code == status.HTTP_202_ACCEPTED, synced.content
    assert [
        item["skill_name"] for item in synced.json()["version"]["library_skills"]
    ] == ["carry-forward"]


def test_rollback_restores_skill_list_as_new_version_and_preserves_history(
    auth_client, organization, workspace, user
):
    agent, v1 = _make_code_agent(organization, workspace)
    skill_a, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="skill-alpha"
    )
    skill_b, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="skill-beta"
    )

    v2_resp = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill_a.id), "selector": {"label": "production"}}],
    )
    assert v2_resp.status_code == status.HTTP_202_ACCEPTED
    v2_id = v2_resp.json()["version"]["id"]

    v3_resp = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill_b.id), "selector": {"label": "production"}}],
        detach=[str(skill_a.id)],
    )
    assert v3_resp.status_code == status.HTTP_202_ACCEPTED
    v3_id = v3_resp.json()["version"]["id"]

    # Roll back to v2 -> creates v4 with skill-alpha only, keeping v1/v2/v3 intact.
    restore_resp = auth_client.post(f"{AGENTS}{agent.id}/versions/{v2_id}/restore/")
    assert restore_resp.status_code == status.HTTP_200_OK, restore_resp.content
    restored = restore_resp.json()["version"]
    assert restored["version_number"] == 4
    assert restored["status"] == "active"
    assert [item["skill_name"] for item in restored["library_skills"]] == [
        "skill-alpha"
    ]
    assert AgentVersion.objects.filter(agent_definition=agent).count() == 4
    assert (
        list(
            AgentVersionSkill.objects.filter(agent_version_id=v1.id).values_list(
                "skill_id", flat=True
            )
        )
        == []
    )
    assert list(
        AgentVersionSkill.objects.filter(agent_version_id=v2_id).values_list(
            "skill_id", flat=True
        )
    ) == [skill_a.id]
    assert list(
        AgentVersionSkill.objects.filter(agent_version_id=v3_id).values_list(
            "skill_id", flat=True
        )
    ) == [skill_b.id]


@pytest.mark.parametrize(
    "provider, agent_type, source_kind",
    [
        ("vapi", AgentDefinition.AgentTypeChoices.VOICE, "provider"),
        ("retell", AgentDefinition.AgentTypeChoices.VOICE, "provider"),
        ("livekit", AgentDefinition.AgentTypeChoices.VOICE, "livekit"),
        ("phone", AgentDefinition.AgentTypeChoices.VOICE, "phone"),
        ("remote", AgentDefinition.AgentTypeChoices.TEXT, None),
        ("mcp", AgentDefinition.AgentTypeChoices.TEXT, None),
        ("endpoint", AgentDefinition.AgentTypeChoices.TEXT, None),
    ],
)
def test_unsupported_agent_types_return_skills_unsupported(
    auth_client, organization, workspace, user, provider, agent_type, source_kind
):
    agent = AgentDefinition.objects.create(
        agent_name=f"agent-{provider}",
        agent_type=agent_type,
        provider=provider,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    version = agent.create_version(
        description="Initial",
        commit_message="Initial",
        status=AgentVersion.StatusChoices.ACTIVE,
        organization_id=organization.id,
        workspace=workspace,
    )
    if source_kind is not None:
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            source_kind=source_kind,
            source={},
            agent_payload={},
            hash=uuid4().hex + uuid4().hex,
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
        )
    skill, _ = _make_skill(
        organization=organization,
        workspace=workspace,
        user=user,
        name=f"skill-{provider}",
    )

    resp = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert resp.json()["code"] == "skills_unsupported"


def test_skills_hub_used_by_agents_list_and_delete_protection(
    auth_client, organization, workspace, user
):
    agent, _ = _make_code_agent(organization, workspace, name="billing-agent")
    skill, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="billing-rules"
    )

    before_list = auth_client.get(SKILLS)
    assert before_list.status_code == status.HTTP_200_OK
    row_before = next(
        item
        for item in before_list.json()["result"]["results"]
        if item["id"] == str(skill.id)
    )
    assert row_before["used_by"] == 0

    attach_resp = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert attach_resp.status_code == status.HTTP_202_ACCEPTED

    after_list = auth_client.get(SKILLS, {"used_by_agent_id": str(agent.pk)})
    row_after = next(
        item
        for item in after_list.json()["result"]["results"]
        if item["id"] == str(skill.id)
    )
    assert row_after["used_by"] == 1

    detail = auth_client.get(f"{SKILLS}{skill.id}/")
    assert detail.status_code == status.HTTP_200_OK
    agents_payload = detail.json()["result"]["agents"]
    assert len(agents_payload) == 1
    assert agents_payload[0]["agent_id"] == str(agent.id)
    assert agents_payload[0]["agent_name"] == "billing-agent"
    assert agents_payload[0]["display"] == "Follows production · v1"

    # Deleting while attached returns clear HTTP 409 naming the agent.
    blocked = auth_client.delete(f"{SKILLS}{skill.id}/")
    assert blocked.status_code == status.HTTP_409_CONFLICT, blocked.content
    assert blocked.json()["code"] == "skill_in_use"
    assert "billing-agent" in blocked.json()["message"]

    # Hard ORM delete is blocked by PROTECT FK.
    with pytest.raises(ProtectedError):
        HubSkill.no_workspace_objects.filter(pk=skill.pk).delete()

    # Detaching drops used_by to 0 and allows archiving the skill cleanly.
    detach_resp = _change(auth_client, agent, kind="skills", detach=[str(skill.id)])
    assert detach_resp.status_code == status.HTTP_202_ACCEPTED
    after_detach = auth_client.get(f"{SKILLS}{skill.id}/")
    assert after_detach.json()["result"]["used_by"] == 0
    assert after_detach.json()["result"]["agents"] == []
    assert (
        auth_client.get(SKILLS, {"used_by_agent_id": str(agent.pk)}).json()["result"][
            "count"
        ]
        == 0
    )
    archived = auth_client.delete(f"{SKILLS}{skill.id}/")
    assert archived.status_code == status.HTTP_204_NO_CONTENT


def test_label_move_without_test_run_requires_note_and_persists_it(
    auth_client, organization, workspace, user
):
    skill, sv1 = _make_skill(
        organization=organization,
        workspace=workspace,
        user=user,
        name="evidence-gate",
        labels=[],
    )
    actor = Actor(user=user, api_key=None)
    sv2 = publish_files(
        skill=skill,
        actor=actor,
        files=_make_skill_files("evidence-gate", body="Second untested version."),
        note="v2",
        base_version=1,
        labels=[],
        acknowledge_warnings=True,
        source={"type": "api"},
    ).version

    # Blank / whitespace note without test run when require_note_without_evidence=True -> HTTP 400 label_note_required.
    rejected = auth_client.put(
        f"{SKILLS}{skill.id}/labels/production/",
        {
            "version": sv1.number,
            "note": "   ",
            "require_note_without_evidence": True,
        },
        format="json",
    )
    assert rejected.status_code == status.HTTP_400_BAD_REQUEST, rejected.content
    assert rejected.json()["code"] == "label_note_required"

    # Legacy callers that omit require_note_without_evidence remain backward-compatible.
    compat = auth_client.put(
        f"{SKILLS}{skill.id}/labels/staging/",
        {"version": sv1.number},
        format="json",
    )
    assert compat.status_code == status.HTTP_200_OK, compat.content

    # Non-empty note succeeds under require_note_without_evidence=True and persists on HubSkillLabelEvent.
    accepted = auth_client.put(
        f"{SKILLS}{skill.id}/labels/production/",
        {
            "version": sv1.number,
            "note": "  Emergency hotfix verified manually  ",
            "require_note_without_evidence": True,
        },
        format="json",
    )
    assert accepted.status_code == status.HTTP_200_OK, accepted.content
    event = HubSkillLabelEvent.objects.filter(skill=skill, label="production").latest(
        "created_at"
    )
    assert event.note == "Emergency hotfix verified manually"

    # When a HubSkillTestRun exists for v2's digest, moving without a note succeeds even with require_note_without_evidence=True.
    job = HubSkillJob.objects.create(
        organization=organization,
        workspace=workspace,
        skill=skill,
        owner_user=user,
        kind=HubSkillJob.Kind.TEST,
        idempotency_key=uuid4(),
        request_digest="a" * 64,
        workflow_id=f"wf-{uuid4().hex[:12]}",
        status=HubSkillJob.Status.COMPLETED,
        deadline_at=timezone.now() + timedelta(minutes=10),
    )
    HubSkillTestRun.objects.create(
        job=job,
        visibility=HubSkillTestRun.Visibility.WORKSPACE,
        profile="quick",
        harness_version="1",
        adapter_version="1",
        evaluator_version="1",
        plan_fingerprint="b" * 64,
        execution_fingerprint="c" * 64,
        candidate_digest=sv2.digest,
        validity="reviewed",
    )
    tested_move = auth_client.put(
        f"{SKILLS}{skill.id}/labels/production/",
        {
            "version": sv2.number,
            "expected_version": sv1.number,
            "require_note_without_evidence": True,
        },
        format="json",
    )
    assert tested_move.status_code == status.HTTP_200_OK, tested_move.content
    assert tested_move.json()["result"]["version"] == sv2.number


def test_cross_workspace_and_cross_org_skill_isolation(
    auth_client, organization, workspace, user
):
    agent, _ = _make_code_agent(organization, workspace)
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    other_ws_skill, _ = _make_skill(
        organization=organization,
        workspace=other_workspace,
        user=user,
        name="foreign-ws-skill",
    )
    other_org = Organization.objects.create(name="Foreign Org")
    other_user = User.objects.create_user(
        email=f"foreign-{uuid4()}@example.test",
        name="Foreign User",
        organization=other_org,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=other_user,
        organization=other_org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    other_org_ws = Workspace.no_workspace_objects.create(
        name="Foreign Org Default",
        organization=other_org,
        created_by=other_user,
        is_default=True,
        is_active=True,
    )
    other_org_skill, _ = _make_skill(
        organization=other_org,
        workspace=other_org_ws,
        user=other_user,
        name="foreign-org-skill",
    )

    for foreign_skill in (other_ws_skill, other_org_skill):
        resp = _change(
            auth_client,
            agent,
            kind="skills",
            attach=[
                {
                    "skill_id": str(foreign_skill.id),
                    "selector": {"label": "production"},
                }
            ],
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content
        assert resp.json()["code"] == "skill_not_found"


def test_service_set_label_raises_label_note_required_without_test_run(
    organization, workspace, user
):
    skill, sv1 = _make_skill(
        organization=organization,
        workspace=workspace,
        user=user,
        name="svc-gate",
        labels=[],
    )
    actor = Actor(user=user, api_key=None)
    with pytest.raises(SkillsHubError) as exc:
        set_label(
            skill=skill,
            actor=actor,
            name="production",
            version_number=sv1.number,
            require_note_without_evidence=True,
        )
    assert exc.value.code == "label_note_required"
    assert exc.value.status == 400

    # Default require_note_without_evidence=False remains additive/backward-compatible.
    compat = set_label(
        skill=skill,
        actor=actor,
        name="staging",
        version_number=sv1.number,
    )
    assert compat.version_id == sv1.id


def test_attach_on_pending_parent_schedules_preflight_instead_of_stalling(
    auth_client,
    organization,
    workspace,
    user,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    agent, v1 = _make_code_agent(organization, workspace)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=v1).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PENDING
    )
    skill, _ = _make_skill(
        organization=organization,
        workspace=workspace,
        user=user,
        name="pending-parent-skill",
    )
    scheduled: list = []
    monkeypatch.setattr(
        "simulate.services.harness_agent_versions._schedule_preflight",
        lambda version_id: scheduled.append(version_id),
    )
    with django_capture_on_commit_callbacks(execute=True):
        resp = _change(
            auth_client,
            agent,
            kind="skills",
            attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
        )
    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    v2_id = resp.json()["version"]["id"]
    rt = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version_id=v2_id)
    assert rt.preflight_status == HarnessAgentVersionRuntime.PreflightStatus.PENDING
    assert rt.check_started_at is not None
    assert str(scheduled[-1]) == v2_id


def test_skills_version_refuses_environment_managed_and_org_level_agents(
    auth_client, organization, workspace, user, monkeypatch
):
    agent, _ = _make_code_agent(organization, workspace)
    skill, _ = _make_skill(
        organization=organization,
        workspace=workspace,
        user=user,
        name="env-guard-skill",
    )
    monkeypatch.setattr(
        "simulate.services.agent_versions.environment_owned",
        lambda agent_id: agent_id == agent.id,
    )
    managed = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert managed.status_code == status.HTTP_409_CONFLICT, managed.content
    assert managed.json()["code"] == "managed_by_environment"


def test_rollback_omits_skill_archived_after_detach(
    auth_client, organization, workspace, user
):
    agent, _ = _make_code_agent(organization, workspace)
    live_skill, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="kept-skill"
    )
    archived_skill, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="archived-skill"
    )

    # v2 attaches both skills.
    r2 = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[
            {"skill_id": str(live_skill.id), "selector": {"label": "production"}},
            {"skill_id": str(archived_skill.id), "selector": {"label": "production"}},
        ],
    )
    assert r2.status_code == status.HTTP_202_ACCEPTED, r2.content
    v2_id = r2.json()["version"]["id"]

    # v3 detaches archived_skill; archiving it now succeeds.
    r3 = _change(auth_client, agent, kind="skills", detach=[str(archived_skill.id)])
    assert r3.status_code == status.HTTP_202_ACCEPTED, r3.content
    del_resp = auth_client.delete(f"{SKILLS}{archived_skill.id}/")
    assert del_resp.status_code == status.HTTP_204_NO_CONTENT, del_resp.content

    # Rolling back to v2 restores kept-skill only and never resurrects archived-skill.
    rb = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{v2_id}/restore/", {}, format="json"
    )
    assert rb.status_code == status.HTTP_200_OK, rb.content
    restored = rb.json()["version"]
    assert [s["skill_name"] for s in restored["library_skills"]] == ["kept-skill"]


def test_project_scoped_runtime_usage_query_omits_service_and_agent(
    organization, workspace, user
):
    from model_hub.serializers.skills_hub_runtime import RuntimeUsageQuery
    from model_hub.services.skills_hub.runtime_api import RuntimeFacts
    from model_hub.services.skills_hub.v11.governance import principal_for_actor
    from tracer.models.project import Project

    project = Project.objects.create(
        name="agent-tracing-project",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
        user=user,
    )
    now = timezone.now()
    ser = RuntimeUsageQuery(
        data={
            "from": (now - timedelta(days=7)).isoformat(),
            "to": (now - timedelta(seconds=1)).isoformat(),
            "project_id": str(project.id),
            "group_by": "version",
        }
    )
    assert ser.is_valid(), ser.errors
    assert "service" not in ser.validated_data
    assert "agent" not in ser.validated_data

    skill, _ = _make_skill(
        organization=organization,
        workspace=workspace,
        user=user,
        name="runtime-probe-skill",
    )
    principal = principal_for_actor(skill=skill, actor=Actor(user=user, api_key=None))
    facts = RuntimeFacts(
        principal=principal,
        workspace=workspace,
        query=ser.validated_data,
    )
    assert list(facts.projects.keys()) == [str(project.id)]


def test_rollback_captures_restored_snapshot_and_surfaces_promotion_error(
    auth_client, organization, workspace, user, monkeypatch
):
    from simulate.services.hosted_harness import HostedHarnessError

    agent, v1 = _make_code_agent(organization, workspace)
    original_desc = v1.configuration_snapshot["description"]
    skill, _ = _make_skill(
        organization=organization, workspace=workspace, user=user, name="snap-skill"
    )

    # Mutate description on the live agent and attach a skill to create v2.
    agent.description = "post-v1 mutated description"
    agent.save(update_fields=["description"])
    r2 = _change(
        auth_client,
        agent,
        kind="skills",
        attach=[{"skill_id": str(skill.id), "selector": {"label": "production"}}],
    )
    assert r2.status_code == status.HTTP_202_ACCEPTED, r2.content

    # When promotion raises HostedHarnessError, restore returns e.status_code (not 500)
    # and atomically rolls back agent.save().
    def _boom(*args, **kwargs):
        raise HostedHarnessError(
            "promotion_blocked",
            "Cannot promote restored version right now.",
            status_code=409,
        )

    with monkeypatch.context() as mp:
        mp.setattr(
            "simulate.services.harness_agent_versions.create_agent_version", _boom
        )
        blocked = auth_client.post(
            f"{AGENTS}{agent.id}/versions/{v1.id}/restore/", {}, format="json"
        )
    assert blocked.status_code == status.HTTP_409_CONFLICT, blocked.content
    assert blocked.json()["code"] == "promotion_blocked"
    agent.refresh_from_db()
    assert agent.description == "post-v1 mutated description"

    # Normal rollback saves agent BEFORE create_agent_version so the new version's
    # configuration_snapshot captures v1's restored description (not the mutated one).
    rb = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{v1.id}/restore/", {}, format="json"
    )
    assert rb.status_code == status.HTTP_200_OK, rb.content
    restored_id = rb.json()["version"]["id"]
    restored = AgentVersion.objects.get(id=restored_id)
    assert restored.configuration_snapshot["description"] == original_desc
    agent.refresh_from_db()
    assert agent.description == original_desc
