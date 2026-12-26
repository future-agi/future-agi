"""Follow-up regression tests for harness version edits, archived drafts, and hand moves."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services import harness_agent_versions as hav
from simulate.services.harness_starting_records import scenario_token
from simulate.services.harness_versioning import drafts, review, validation
from simulate.services.hosted_harness_gateway import _rewritten_authoring_archive
from simulate.tests.test_code_archives import storage as storage  # noqa: F401
from simulate.tests.test_harness_scenario_archive_api import (
    NAMES,
    _archive,
    _built,
    _draft_with_a_new_case,
    _key,
    _save,
)
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_versioning(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _make_agent_env_and_versions(user, workspace, slug):
    environment = _built(user, workspace, slug)
    definition = AgentDefinition.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        agent_name=f"agent-{slug}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
    )
    a1 = AgentVersion.objects.create(
        agent_definition=definition,
        organization=workspace.organization,
        workspace=workspace,
        version_number=1,
        status=AgentVersion.StatusChoices.ACTIVE,
        commit_message="v1",
    )
    a2 = AgentVersion.objects.create(
        agent_definition=definition,
        organization=workspace.organization,
        workspace=workspace,
        version_number=2,
        status=AgentVersion.StatusChoices.DRAFT,
        commit_message="v2",
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_definition=definition,
        agent_version=a2,
        organization=workspace.organization,
        workspace=workspace,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        preflighted_at=timezone.now(),
        agent_payload={"requested_by_environments": []},
        preflight_report={"activation": []},
    )
    environment.agent_version = a1
    environment.save(update_fields=["agent_version", "updated_at"])
    return definition, a1, a2, runtime, environment


def _make_settled_hand_validation(environment, a1, a2, user):
    move = validation.agent_move(
        "hand",
        environment,
        a2,
        user=user,
        explicit=True,
    )
    return HostedHarnessJob.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        run_id=uuid.uuid4(),
        seed=1,
        scenario_count=1,
        max_artifact_bytes=environment.max_artifact_bytes,
        deadline_at=environment.deadline_at,
        environment=environment,
        agent_version=a2,
        environment_version=environment.environment_version,
        suite_version=environment.suite_version,
        state=HostedHarnessJob.State.COMPLETED,
        payload={
            "metadata": {
                "certify_only": True,
                "validation_move": move,
                "validation_outcome": "ready",
            },
        },
    )


def test_retried_busy_hand_move_checks_picker_membership_and_supersedes(
    user, workspace, storage
):
    _, a1, a2, runtime, environment = _make_agent_env_and_versions(
        user, workspace, "busy-member"
    )
    member = get_user_model().objects.create_user(
        email=f"ws-member-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        organization=workspace.organization,
    )
    OrganizationMembership.objects.get_or_create(
        organization=workspace.organization,
        user=member,
        defaults={"role": OrganizationRoles.MEMBER.value, "is_active": True},
    )
    WorkspaceMembership.objects.get_or_create(
        workspace=workspace,
        user=member,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER.value,
            "is_active": True,
        },
    )
    val_job = _make_settled_hand_validation(environment, a1, a2, member)

    # First attempt: environment is busy, so the hand-picked move waits.
    environment.payload = {
        **(environment.payload or {}),
        "metadata": {
            **((environment.payload or {}).get("metadata") or {}),
            "scenario_extend": True,
        },
    }
    environment.save(update_fields=["payload", "updated_at"])

    with (
        patch(
            "simulate.services.hosted_harness.agent_version_pickable", return_value=True
        ),
        patch("simulate.services.harness_versioning.nudges.schedule_environment_nudge"),
    ):
        validation.finish_validation(val_job.id)

    val_job.refresh_from_db()
    meta = val_job.payload["metadata"]
    assert validation.MOVE_RESULT not in meta
    assert meta[validation.MOVE_BUSY_WAITS_KEY] == 1
    assert validation.MOVE_BUSY_WAIT_SINCE_KEY in meta

    # Picker loses workspace membership before the environment becomes idle.
    WorkspaceMembership.objects.filter(workspace=workspace, user=member).update(
        is_active=False
    )
    env_meta = dict(environment.payload["metadata"])
    env_meta.pop("scenario_extend", None)
    environment.payload = {**environment.payload, "metadata": env_meta}
    environment.save(update_fields=["payload", "updated_at"])

    with (
        patch(
            "simulate.services.hosted_harness.agent_version_pickable", return_value=True
        ),
        patch("simulate.services.harness_versioning.nudges.schedule_environment_nudge"),
    ):
        validation.finish_validation(val_job.id)

    val_job.refresh_from_db()
    environment.refresh_from_db()
    runtime.refresh_from_db()
    assert val_job.payload["metadata"][validation.MOVE_RESULT] == "superseded"
    assert environment.agent_version_id == a1.id
    assert {
        (e["environment_id"], e["outcome"])
        for e in (runtime.preflight_report or {}).get("activation") or []
    } >= {(str(environment.id), "superseded")}


def test_retried_busy_hand_move_allows_org_admin_without_workspace_membership_row(
    user, workspace, storage, settings
):
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    _, a1, a2, _, environment = _make_agent_env_and_versions(
        user, workspace, "busy-org-admin"
    )
    org_admin = get_user_model().objects.create_user(
        email=f"org-admin-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        organization=workspace.organization,
    )
    OrganizationMembership.objects.get_or_create(
        organization=workspace.organization,
        user=org_admin,
        defaults={"role": OrganizationRoles.ADMIN.value, "is_active": True},
    )
    WorkspaceMembership.objects.filter(workspace=workspace, user=org_admin).delete()
    val_job = _make_settled_hand_validation(environment, a1, a2, org_admin)

    # First attempt: environment is busy, so the hand-picked move waits.
    environment.payload = {
        **(environment.payload or {}),
        "metadata": {
            **((environment.payload or {}).get("metadata") or {}),
            "scenario_extend": True,
        },
    }
    environment.save(update_fields=["payload", "updated_at"])

    with (
        patch(
            "simulate.services.hosted_harness.agent_version_pickable", return_value=True
        ),
        patch("simulate.services.harness_versioning.nudges.schedule_environment_nudge"),
    ):
        validation.finish_validation(val_job.id)

    # Environment becomes idle: org admin still has workspace write access without a row.
    env_meta = dict(environment.payload["metadata"])
    env_meta.pop("scenario_extend", None)
    environment.payload = {**environment.payload, "metadata": env_meta}
    environment.save(update_fields=["payload", "updated_at"])

    with (
        patch(
            "simulate.services.hosted_harness.agent_version_pickable", return_value=True
        ),
        patch("simulate.services.harness_versioning.nudges.schedule_environment_nudge"),
    ):
        validation.finish_validation(val_job.id)

    val_job.refresh_from_db()
    environment.refresh_from_db()
    assert val_job.payload["metadata"][validation.MOVE_RESULT] == "activated"
    assert environment.agent_version_id == a2.id


def test_busy_hand_move_wait_has_upper_bound_and_ends_not_ready(
    user, workspace, storage
):
    _, a1, a2, runtime, environment = _make_agent_env_and_versions(
        user, workspace, "busy-bound"
    )
    val_job = _make_settled_hand_validation(environment, a1, a2, user)
    environment.payload = {
        **(environment.payload or {}),
        "metadata": {
            **((environment.payload or {}).get("metadata") or {}),
            "scenario_extend": True,
        },
    }
    environment.save(update_fields=["payload", "updated_at"])

    with patch(
        "simulate.services.hosted_harness.agent_version_pickable",
        return_value=True,
    ):
        validation.finish_validation(val_job.id)
        val_job.refresh_from_db()
        assert validation.MOVE_RESULT not in val_job.payload["metadata"]
        assert val_job.payload["metadata"][validation.MOVE_BUSY_WAITS_KEY] == 1
        assert validation.MOVE_BUSY_WAIT_SINCE_KEY in val_job.payload["metadata"]

        # Repeated calls within MOVE_BUSY_WAIT_MAX continue waiting.
        validation.finish_validation(val_job.id)
        val_job.refresh_from_db()
        assert validation.MOVE_RESULT not in val_job.payload["metadata"]
        assert val_job.payload["metadata"][validation.MOVE_BUSY_WAITS_KEY] == 2

        # Once elapsed wait exceeds MOVE_BUSY_WAIT_MAX, the move ends as environment_not_ready.
        expired_since = (
            timezone.now() - validation.MOVE_BUSY_WAIT_MAX - timedelta(minutes=1)
        ).isoformat()
        meta = dict(val_job.payload["metadata"])
        meta[validation.MOVE_BUSY_WAIT_SINCE_KEY] = expired_since
        val_job.payload = {**val_job.payload, "metadata": meta}
        val_job.save(update_fields=["payload", "updated_at"])

        validation.finish_validation(val_job.id)

    val_job.refresh_from_db()
    runtime.refresh_from_db()
    assert (
        val_job.payload["metadata"][validation.MOVE_RESULT] == "environment_not_ready"
    )
    assert {
        (e["environment_id"], e["outcome"])
        for e in (runtime.preflight_report or {}).get("activation") or []
    } >= {(str(environment.id), "environment_not_ready")}


def test_unmade_hand_move_on_failed_environment_stops_waiting_at_once(
    user, workspace, storage
):
    _, a1, a2, runtime, environment = _make_agent_env_and_versions(
        user, workspace, "failed-wait"
    )
    runtime.agent_payload = {"requested_by_environments": [str(environment.id)]}
    runtime.preflight_report = {
        "activation": [{"environment_id": str(environment.id), "outcome": "validating"}]
    }
    runtime.save(update_fields=["agent_payload", "preflight_report", "updated_at"])
    _make_settled_hand_validation(environment, a1, a2, user)

    other_env_id = "00000000-0000-0000-0000-000000000099"
    assert hav._still_waiting(runtime, other_env_id) is True

    environment.state = HostedHarnessJob.State.FAILED
    environment.save(update_fields=["state", "updated_at"])
    assert hav._still_waiting(runtime, other_env_id) is False


def test_draft_whose_only_change_was_archived_case_saves_without_not_found(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "ar-only-archived-change")
    key = _key(NAMES[1])

    sides = drafts.edit_sides(environment)
    docs = [dict(one) for one in drafts.suite_documents(sides["suite"])]
    for one in docs:
        if one.get("scenario_key") == key:
            one["tests"] = "updated only on the archived scenario"
    drafts.write_suite_edit(environment, docs, user=user)

    archived = _archive(auth_client, environment, key)
    assert archived.status_code == 200, archived.content

    kept_default = [one for one in docs if one.get("scenario_key") != key]
    default_body = drafts.archives.pack_archive(
        drafts.archives.compose(
            sides["environment"],
            drafts.archives.read_archive(
                _rewritten_authoring_archive(
                    drafts.archives.pack_archive(sides["suite"]), kept_default
                )
            ),
        )
    )
    _, prepared = drafts.prepare_tree(
        environment, drafts.archives.read_archive(default_body)
    )
    suite_ver = environment.suite_version
    suite_ver.hash = prepared.suite_hash
    suite_ver.hash_kind = drafts.HashKind.TREE_V1
    suite_ver.save(update_fields=["hash", "hash_kind", "updated_at"])
    environment.refresh_from_db()

    with patch.object(drafts, "validation_available", return_value=False):
        saved_body = _save(environment, user, key="only-archived")

    assert saved_body["saved"]["suite"]["id"] == str(suite_ver.id)
    assert drafts.open_draft(environment, "suite") is None


def test_drop_archived_removes_review_changes_for_dropped_archived_case(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "ar-drop-review-changes")
    key = _key(NAMES[1])

    sides = drafts.edit_sides(environment)
    docs = [dict(one) for one in drafts.suite_documents(sides["suite"])]
    for one in docs:
        if one.get("scenario_key") == key:
            one["tests"] = "edited before archive"
    drafts.write_suite_edit(environment, docs, user=user)
    _draft_with_a_new_case(environment, user)

    archived = _archive(auth_client, environment, key)
    assert archived.status_code == 200, archived.content

    before = review.draft_review(environment)
    reviewed = review.record_decisions(
        environment,
        [{"remaining": True, "decision": "accepted"}],
        expected_revisions={"suite": before["drafts"]["suite"]["revision"]},
        user=user,
    )
    with patch.object(drafts, "validation_available", return_value=False):
        _save(environment, user, reviewed=reviewed)

    environment.refresh_from_db()
    changes = environment.suite_version.documents["review_changes"]
    assert any(one["id"] == "scenario:brand_new" for one in changes)
    assert not any(
        one.get("kind") == "scenario"
        and scenario_token(one.get("key")) == scenario_token(key)
        for one in changes
    )
