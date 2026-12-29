"""Tests for mirroring environment-owned agent active version on build moves and first-build sealing."""

from __future__ import annotations

import gzip
import io
import json
import tarfile
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.harness_agent_versions import (
    ADMITTED_VERSION_KEY,
    CONNECTED_OWNER,
    HAND_MOVE_KEY,
    Status,
)
from simulate.services.harness_build_inputs import validate_and_apply_build_inputs
from simulate.services.harness_build_questions import (
    activate_pending_agent_version,
    answer_build_secret,
)
from simulate.services.harness_design_review import move_build_to
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import (
    _Pair,
    record_authoring,
    set_defaults,
)
from simulate.services.hosted_harness import BUILD_PIN_KEY
from simulate.tests.test_harness_build_secret_answer import (
    QID,
    SECRET_VALUE,
    _make_versioned_job,
)


def test_move_build_to_mirrors_default_status_for_moved_runtime() -> None:
    version = SimpleNamespace(id=uuid4(), agent_definition_id=uuid4())
    runtime = SimpleNamespace(
        agent_version_id=version.id,
        agent_version=version,
        preflight_status=Status.PASSED,
    )
    job = SimpleNamespace(
        agent_version=None,
        payload={
            "metadata": {
                BUILD_PIN_KEY: str(uuid4()),
                "agent_version_id": str(uuid4()),
                ADMITTED_VERSION_KEY: str(uuid4()),
            }
        },
        save=MagicMock(),
    )

    with patch(
        "simulate.services.harness_agent_versions.mirror_default_status"
    ) as mirror:
        move_build_to(job, runtime)

    assert job.agent_version is version
    metadata = job.payload["metadata"]
    assert metadata[BUILD_PIN_KEY] == str(version.id)
    assert metadata["agent_version_id"] == str(version.id)
    assert metadata[ADMITTED_VERSION_KEY] == str(version.id)
    job.save.assert_called_once_with(
        update_fields=["agent_version", "payload", "updated_at"]
    )
    mirror.assert_called_once_with(version)


def test_authoring_tarball_splits_cleanly_for_record_authoring() -> None:
    split = archives.split_authoring(archives.read_archive(_authoring_tarball()))

    assert "contract.json" in split.environment
    assert any(path.startswith(archives.SUITE_ROOTS) for path in split.suite)


def _fake_set_defaults_args(*, base_environment, outgoing_agent_version_id):
    agent_version = SimpleNamespace(id=uuid4(), agent_definition_id=uuid4())
    env_version = SimpleNamespace(id=uuid4(), documents={})
    suite_version = SimpleNamespace(id=uuid4(), scenario_count=0, documents={})
    locked = SimpleNamespace(
        id=uuid4(),
        agent_version=agent_version,
        agent_version_id=agent_version.id,
        environment_version=base_environment,
        suite_version=None,
        suite_version_id=suite_version.id,
        payload={},
        stage_outputs=[],
        content_updated_at=None,
        save=MagicMock(),
    )
    pair = _Pair(key="pair/key.tar.gz", revision="rev-1", sealed=False, sealed_key="")
    return (
        locked,
        agent_version,
        env_version,
        suite_version,
        pair,
        outgoing_agent_version_id
        if outgoing_agent_version_id is not None
        else agent_version.id,
    )


def test_set_defaults_mirrors_default_status_on_first_build_even_when_agent_not_moved() -> (
    None
):
    locked, agent_version, env_version, suite_version, pair, outgoing_id = (
        _fake_set_defaults_args(base_environment=None, outgoing_agent_version_id=None)
    )

    with (
        patch("simulate.services.harness_versioning.versions._default_outputs"),
        patch("simulate.services.harness_versioning.versions._remember_pair"),
        patch(
            "simulate.services.harness_readiness.release.record_proof_release_checks"
        ),
        patch(
            "simulate.services.harness_agent_versions.mirror_sealed_default"
        ) as mirror,
        patch("simulate.services.harness_versioning.nudges.schedule_environment_moved"),
        patch("simulate.services.harness_versioning.nudges.schedule_reconcile"),
    ):
        set_defaults(
            locked,
            {},
            {},
            env_version,
            suite_version,
            pair,
            pieces={"environment"},
            outgoing_agent_version_id=outgoing_id,
        )

    mirror.assert_called_once_with(agent_version)


def test_set_defaults_skips_mirror_on_subsequent_non_agent_move() -> None:
    existing_env = SimpleNamespace(id=uuid4())
    locked, _agent_version, env_version, suite_version, pair, outgoing_id = (
        _fake_set_defaults_args(
            base_environment=existing_env, outgoing_agent_version_id=None
        )
    )

    with (
        patch("simulate.services.harness_versioning.versions._default_outputs"),
        patch("simulate.services.harness_versioning.versions._remember_pair"),
        patch(
            "simulate.services.harness_readiness.release.record_proof_release_checks"
        ),
        patch(
            "simulate.services.harness_agent_versions.mirror_default_status"
        ) as mirror,
        patch("simulate.services.harness_versioning.nudges.schedule_environment_moved"),
        patch("simulate.services.harness_versioning.nudges.schedule_reconcile"),
    ):
        set_defaults(
            locked,
            {},
            {},
            env_version,
            suite_version,
            pair,
            pieces={"environment"},
            outgoing_agent_version_id=outgoing_id,
        )

    mirror.assert_not_called()


def test_set_defaults_mirrors_default_status_when_agent_moved() -> None:
    existing_env = SimpleNamespace(id=uuid4())
    locked, agent_version, env_version, suite_version, pair, _ = (
        _fake_set_defaults_args(
            base_environment=existing_env, outgoing_agent_version_id=uuid4()
        )
    )

    with (
        patch("simulate.services.harness_versioning.versions._name_kept_pairs"),
        patch("simulate.services.harness_versioning.versions._default_outputs"),
        patch("simulate.services.harness_versioning.versions._remember_pair"),
        patch(
            "simulate.services.harness_readiness.release.record_proof_release_checks"
        ),
        patch(
            "simulate.services.harness_agent_versions.mirror_default_status"
        ) as mirror,
        patch("simulate.services.harness_versioning.nudges.schedule_environment_moved"),
        patch("simulate.services.harness_versioning.nudges.schedule_reconcile"),
    ):
        set_defaults(
            locked,
            {},
            {},
            env_version,
            suite_version,
            pair,
            pieces={"agent"},
            outgoing_agent_version_id=uuid4(),
        )

    mirror.assert_called_once_with(agent_version)


def _make_runtime(
    organization,
    workspace,
    definition: AgentDefinition,
    version: AgentVersion,
    *,
    owner: str,
    letter: str,
) -> HarnessAgentVersionRuntime:
    return HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + letter * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        source={"repository": "acme/security-fixer", "ref": "main"},
        agent_payload={"definition_owner": owner},
        trigger=HarnessAgentVersionRuntime.Trigger.CREDENTIALS,
        preflight_status=Status.PASSED,
    )


def _make_job(
    organization, workspace, *, agent_version: AgentVersion
) -> HostedHarnessJob:
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=f"mirror-build-{uuid4()}",
        request_digest=f"sha256:{'0' * 64}",
        schema_version="1.4",
        payload={"metadata": {BUILD_PIN_KEY: str(agent_version.id)}},
        state=HostedHarnessJob.State.RUNNING,
        current_stage="building_environment",
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        agent_version=agent_version,
    )


def _authoring_tarball() -> bytes:
    scenario_doc = {
        "name": "Fix SQL injection",
        "scenario_key": "fix-sql-injection",
        "instruction": "Verify parameterization",
        "tests": "Verify parameterization",
    }
    files = {
        "contract.json": json.dumps(
            {
                "one_liner": "Security fixer",
                "modality": "chat",
                "tools": [],
                "hard_constraints": [],
            }
        ).encode(),
        "scenarios.json": json.dumps([scenario_doc]).encode(),
        "scenarios/fix-sql-injection/scenario.json": json.dumps(scenario_doc).encode(),
        "scenarios/fix-sql-injection/ready.py": b"def ready(world):\n    return True\n",
    }
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return gzip.compress(raw.getvalue(), mtime=0)


@pytest.mark.django_db
def test_move_build_to_activates_resumed_version_for_environment_owned_agent(
    organization, workspace
) -> None:
    definition = AgentDefinition.objects.create(
        agent_name="Env Managed Fixer",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=False,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    v1 = definition.create_version(
        description="v1", commit_message="v1", status=AgentVersion.StatusChoices.ACTIVE
    )
    v2 = definition.create_version(
        description="v2", commit_message="v2", status=AgentVersion.StatusChoices.DRAFT
    )
    v3 = definition.create_version(
        description="v3", commit_message="v3", status=AgentVersion.StatusChoices.DRAFT
    )
    _make_runtime(
        organization, workspace, definition, v1, owner="environment", letter="1"
    )
    _make_runtime(
        organization, workspace, definition, v2, owner="environment", letter="2"
    )
    rt3 = _make_runtime(
        organization, workspace, definition, v3, owner="environment", letter="3"
    )
    job = _make_job(organization, workspace, agent_version=v1)

    move_build_to(job, rt3)

    job.refresh_from_db()
    v1.refresh_from_db()
    v2.refresh_from_db()
    v3.refresh_from_db()
    assert job.agent_version_id == v3.id
    assert v3.status == AgentVersion.StatusChoices.ACTIVE
    assert v3.activated_at is not None
    assert v1.status == AgentVersion.StatusChoices.ARCHIVED
    assert v2.status == AgentVersion.StatusChoices.DRAFT


@pytest.mark.django_db
def test_move_build_to_preserves_production_version_for_connected_agent(
    organization, workspace
) -> None:
    definition = AgentDefinition.objects.create(
        agent_name="Connected Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=False,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    v1 = definition.create_version(
        description="v1", commit_message="v1", status=AgentVersion.StatusChoices.ACTIVE
    )
    v2 = definition.create_version(
        description="v2", commit_message="v2", status=AgentVersion.StatusChoices.DRAFT
    )
    _make_runtime(
        organization, workspace, definition, v1, owner=CONNECTED_OWNER, letter="a"
    )
    rt2 = _make_runtime(
        organization, workspace, definition, v2, owner=CONNECTED_OWNER, letter="b"
    )
    job = _make_job(organization, workspace, agent_version=v1)

    move_build_to(job, rt2)

    job.refresh_from_db()
    v1.refresh_from_db()
    v2.refresh_from_db()
    assert job.agent_version_id == v2.id
    assert v1.status == AgentVersion.StatusChoices.ACTIVE
    assert v2.status == AgentVersion.StatusChoices.DRAFT


@pytest.mark.django_db
def test_record_authoring_first_build_mirrors_pre_moved_version_for_environment_owned_agent(
    organization, workspace, monkeypatch
) -> None:
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(archives, "put_archive", stored.__setitem__)

    definition = AgentDefinition.objects.create(
        agent_name="Env Sealed Fixer",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=False,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    v1 = definition.create_version(
        description="v1", commit_message="v1", status=AgentVersion.StatusChoices.ACTIVE
    )
    v2 = definition.create_version(
        description="v2", commit_message="v2", status=AgentVersion.StatusChoices.DRAFT
    )
    _make_runtime(
        organization, workspace, definition, v1, owner="environment", letter="c"
    )
    _make_runtime(
        organization, workspace, definition, v2, owner="environment", letter="d"
    )
    job = _make_job(organization, workspace, agent_version=v2)

    with patch(
        "simulate.services.harness_versioning.versions.versioning_enabled",
        return_value=True,
    ):
        recorded = record_authoring(job, _authoring_tarball(), origin="authoring")

    assert recorded is not None
    v1.refresh_from_db()
    v2.refresh_from_db()
    assert v2.status == AgentVersion.StatusChoices.ACTIVE
    assert v2.activated_at is not None
    assert v1.status == AgentVersion.StatusChoices.ARCHIVED


def _agent_with_versions(organization, workspace, statuses, checks):
    definition = AgentDefinition.objects.create(
        agent_name="Shared Fixer",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=False,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    versions = []
    for letter, status, check in zip("ef", statuses, checks, strict=True):
        version = definition.create_version(
            description=letter, commit_message=letter, status=status
        )
        runtime = _make_runtime(
            organization,
            workspace,
            definition,
            version,
            owner="environment",
            letter=letter,
        )
        runtime.preflight_status = check
        runtime.save(update_fields=["preflight_status", "updated_at"])
        versions.append(version)
    return versions


@pytest.mark.django_db
@pytest.mark.parametrize("check", [Status.PENDING, Status.FAILED])
def test_move_build_to_keeps_the_active_version_until_the_new_one_is_checked(
    organization, workspace, check
) -> None:
    v1, v2 = _agent_with_versions(
        organization, workspace, ("active", "draft"), (Status.PASSED, check)
    )
    job = _make_job(organization, workspace, agent_version=v1)

    move_build_to(
        job, HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=v2)
    )

    job.refresh_from_db()
    v1.refresh_from_db()
    v2.refresh_from_db()
    assert job.agent_version_id == v2.id
    assert (v1.status, v2.status) == ("active", "draft")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("statuses", "checks", "built_on"),
    [
        pytest.param(
            ("archived", "active"), (Status.PASSED, Status.PASSED), 0, id="newer-active"
        ),
        pytest.param(
            ("draft", "active"),
            (Status.PASSED, Status.PASSED),
            0,
            id="never-shown-newer-active",
        ),
        pytest.param(
            ("active", "archived"), (Status.PASSED, Status.PASSED), 1, id="rolled-back"
        ),
        pytest.param(
            ("active", "draft"), (Status.PASSED, Status.FAILED), 1, id="failed-check"
        ),
    ],
)
def test_sealing_a_first_build_keeps_the_version_another_environment_moved_to(
    organization, workspace, storage, settings, statuses, checks, built_on
) -> None:
    settings.HARNESS_VERSIONING_ENABLED = True
    versions = _agent_with_versions(organization, workspace, statuses, checks)
    job = _make_job(organization, workspace, agent_version=versions[built_on])

    assert record_authoring(job, _authoring_tarball(), origin="authoring") is not None

    for version in versions:
        version.refresh_from_db()
    job.refresh_from_db()
    assert job.agent_version_id == versions[built_on].id
    assert tuple(version.status for version in versions) == statuses


def _environment_owned_build_with_question(organization, workspace, user, settings):
    job, _attempt, version, sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)
    runtime.agent_payload = {
        **runtime.agent_payload,
        "definition_owner": "environment",
    }
    runtime.save(update_fields=["agent_payload", "updated_at"])
    return job, version.agent_definition_id, sandbox


def _agent_tab_active_version_id(auth_client, agent_id) -> str:
    response = auth_client.get(f"/simulate/agent-definitions/{agent_id}/")
    assert response.status_code == 200, response.content
    return response.json()["active_version"]["id"]


@pytest.mark.django_db
def test_agent_tab_shows_answered_question_version_when_its_move_waits_for_validation(
    auth_client, organization, workspace, user, settings, storage
) -> None:
    job, agent_id, sandbox = _environment_owned_build_with_question(
        organization, workspace, user, settings
    )
    answer_build_secret(
        job, question_id=QID, value=SECRET_VALUE, user=user, sandbox=sandbox
    )
    job.refresh_from_db()
    answered_version_id = job.payload["metadata"]["pending_agent_version_id"]
    assert record_authoring(job, _authoring_tarball(), origin="authoring") is not None
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.COMPLETED, current_stage="completed"
    )

    with (
        patch(
            "simulate.services.harness_agent_versions._run_preflight",
            return_value=(True, {"ready": True, "checks": []}),
        ),
        patch(
            "simulate.services.harness_versioning.validation.gate_agent_move",
            return_value=object(),
        ) as gate,
    ):
        assert activate_pending_agent_version(job) is True

    gate.assert_called_once()
    job.refresh_from_db()
    assert str(job.agent_version_id) == answered_version_id
    assert HAND_MOVE_KEY not in job.payload["metadata"]
    assert _agent_tab_active_version_id(auth_client, agent_id) == answered_version_id


@pytest.mark.django_db
@pytest.mark.parametrize("sealed_before", [False, True])
def test_agent_tab_shows_resumed_build_version_after_sealing(
    auth_client, organization, workspace, user, settings, storage, sealed_before
) -> None:
    job, agent_id, _sandbox = _environment_owned_build_with_question(
        organization, workspace, user, settings
    )
    first_version_id = str(job.agent_version_id)
    if sealed_before:
        assert record_authoring(job, _authoring_tarball(), origin="authoring")
    applied = validate_and_apply_build_inputs(
        job,
        inputs={"secret_values": {"AMAP_API_KEY": SECRET_VALUE}},
        user=user,
        validate_live=False,
    )
    job.refresh_from_db()
    assert _agent_tab_active_version_id(auth_client, agent_id) == first_version_id

    assert record_authoring(job, _authoring_tarball(), origin="authoring") is not None

    assert str(job.agent_version_id) == applied.new_agent_version_id
    assert (
        _agent_tab_active_version_id(auth_client, agent_id)
        == applied.new_agent_version_id
    )
