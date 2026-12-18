"""Credentials-only version changes skip code reading when their passing parent
has no stored reading to reuse, while code changes still read the agent."""

from __future__ import annotations

import io
import tarfile
import uuid
from unittest.mock import patch

import pytest

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services import agent_version_steps
from simulate.services.agent_reading_sandbox import ReadOutcome
from simulate.services.agent_setup import store_agent
from simulate.services.agent_version_steps import (
    NO_PRIOR_READING,
    STEP_CHECK,
    STEP_READING,
    StepOutcome,
    check_step,
    document_reading_applies,
    workflow_applies,
)
from simulate.services.agent_versions import (
    change_version,
    credentials_version,
    set_production,
)
from simulate.services.harness_agent_versions import (
    _schedule_preflight,
    create_agent_version,
)
from simulate.services.hosted_harness_gateway import _source_object_key
from simulate.tasks.harness_agent_versions import read_harness_agent_version_document
from simulate.tests.test_agent_overview_api import _environment
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _connect, _runtime, _source
from simulate.tests.test_harness_versioning_backfill import _RealisticStorage

pytestmark = pytest.mark.django_db

Status = HarnessAgentVersionRuntime.PreflightStatus
Trigger = HarnessAgentVersionRuntime.Trigger
AGENT_FILES = {"agent.py": b"print('agent')", "README.md": b"Support agent"}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def fake_storage(monkeypatch):
    from tfc.utils import storage_client

    fake = _RealisticStorage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


def _pass(version: AgentVersion):
    with patch(
        "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
    ):
        return _preflight(version)


def _never(*_args, **_kwargs):
    raise AssertionError("read_version should not run")


def _packed(files: dict[str, bytes]) -> bytes:
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as tar:
        for path, data in files.items():
            member = tarfile.TarInfo(f"source/{path}")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return body.getvalue()


def _uploaded(objects, organization_id, body: bytes) -> str:
    artifact = str(uuid.uuid4())
    objects.put_object(
        "bucket",
        _source_object_key(organization_id, artifact),
        io.BytesIO(body),
        len(body),
    )
    return artifact


def test_key_change_without_prior_reading_skips_workflow_and_uses_plain_check(
    agent, settings, django_capture_on_commit_callbacks
):
    settings.HARNESS_AGENT_READING_ENABLED = False
    first = _connect(agent)
    assert _pass(first).status == Status.PASSED

    settings.HARNESS_AGENT_READING_ENABLED = True
    with (
        patch("simulate.temporal.client.start_agent_version_workflow") as workflow,
        patch(
            "simulate.tasks.harness_agent_versions.schedule_agent_preflight"
        ) as plain_check,
        patch(
            "simulate.tasks.harness_agent_versions.schedule_agent_document_reading"
        ) as doc_read,
        django_capture_on_commit_callbacks(execute=True),
    ):
        rotated = credentials_version(
            agent, secret_values={"ANTHROPIC_API_KEY": "sk-fresh"}
        )

    runtime = _runtime(rotated)
    workflow.assert_not_called()
    plain_check.assert_called_once_with(rotated.id)
    doc_read.assert_not_called()
    assert workflow_applies(runtime) is False
    assert check_step(runtime) == STEP_CHECK

    with patch.object(agent_version_steps, "read_version", _never):
        outcome = agent_version_steps.read(rotated.id)

    assert outcome == StepOutcome("skipped", code=NO_PRIOR_READING)
    report = _runtime(rotated).preflight_report or {}
    assert report.get("step") is None
    assert report.get("reading") == {"status": "skipped", "code": NO_PRIOR_READING}

    assert _pass(rotated).status == Status.PASSED
    rotated_again = credentials_version(
        agent, secret_values={"ANTHROPIC_API_KEY": "sk-fresher"}
    )
    assert workflow_applies(_runtime(rotated_again)) is False
    assert check_step(_runtime(rotated_again)) == STEP_CHECK


def test_key_change_without_prior_reading_skips_for_unpinned_github_and_archive(
    organization, workspace, agent, settings, fake_storage
):
    settings.HARNESS_AGENT_READING_ENABLED = False
    unpinned = create_agent_version(
        agent,
        parent=None,
        env=None,
        source={
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "visibility": "public",
        },
        prompt="You help.",
        agent_payload={"connector": "auto", "config": {}},
        trigger=Trigger.CONNECT,
    )
    AgentVersion.no_workspace_objects.filter(id=unpinned.id).update(status="active")
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=unpinned
    ).update(preflight_status=Status.PASSED)

    archive_agent = AgentDefinition.objects.create(
        agent_name="uploaded-support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    artifact = _uploaded(fake_storage, organization.id, _packed(AGENT_FILES))
    uploaded = create_agent_version(
        archive_agent,
        parent=None,
        env=None,
        source={"kind": "archive", "archive_artifact_id": artifact},
        prompt="You help.",
        agent_payload={"connector": "auto", "config": {}},
        trigger=Trigger.CONNECT,
    )
    assert _pass(uploaded).status == Status.PASSED

    settings.HARNESS_AGENT_READING_ENABLED = True
    unpinned_key = credentials_version(agent, secret_values={"OPENAI_API_KEY": "sk-1"})
    archive_key = credentials_version(
        archive_agent, secret_values={"OPENAI_API_KEY": "sk-2"}
    )

    unpinned_source = {
        "kind": "github",
        "repository": "acme/agent",
        "ref": "main",
        "visibility": "public",
    }
    legacy_agent = AgentDefinition.objects.create(
        agent_name="legacy-env-support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    legacy_env = _environment(legacy_agent, 99)
    legacy_parent = create_agent_version(
        legacy_agent,
        parent=None,
        env=legacy_env,
        source=unpinned_source,
        prompt="You help.",
        agent_payload={
            "connector": "auto",
            "config": {},
            "definition_owner": "environment",
        },
        trigger=Trigger.CREATION,
        activate=False,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=legacy_parent
    ).update(preflight_status=Status.LEGACY)
    legacy_key = create_agent_version(
        legacy_agent,
        parent=legacy_parent,
        env=legacy_env,
        source=unpinned_source,
        secret_values={"OPENAI_API_KEY": "sk-3"},
        trigger=Trigger.CREDENTIALS,
        activate=False,
    )

    for version in (unpinned_key, archive_key, legacy_key):
        runtime = _runtime(version)
        assert workflow_applies(runtime) is False
        assert check_step(runtime) == STEP_CHECK
        with patch.object(agent_version_steps, "read_version", _never):
            assert agent_version_steps.read(version.id) == StepOutcome(
                "skipped", code=NO_PRIOR_READING
            )


def test_next_code_change_reads_agent_and_later_key_change_reuses_it(
    agent, settings, fake_storage
):
    settings.HARNESS_AGENT_READING_ENABLED = False
    first = _connect(agent)
    assert _pass(first).status == Status.PASSED

    settings.HARNESS_AGENT_READING_ENABLED = True
    key_change = credentials_version(agent, secret_values={"API_KEY": "k1"})
    assert workflow_applies(_runtime(key_change)) is False
    assert _pass(key_change).status == Status.PASSED

    code_change = _connect(agent, parent=key_change, commit="b", trigger=Trigger.SYNC)
    assert workflow_applies(_runtime(code_change)) is True
    assert check_step(_runtime(code_change)) == STEP_READING

    read_calls = []

    def fake_read(version_id, *, check_id=None):
        from simulate.services.agent_contracts import store_version_contract

        read_calls.append((version_id, check_id))
        store_agent(
            agent_version_id=version_id, agent=source_agent(), sdk_version="0.2.3"
        )
        store_version_contract(
            organization_id=agent.organization_id,
            agent_version_id=version_id,
            contract={"tools": [], "reading_inputs": {"version": 1}},
        )
        return ReadOutcome("stored")

    with patch.object(agent_version_steps, "read_version", fake_read):
        code_outcome = agent_version_steps.read(code_change.id, check_id="run-1")

    assert code_outcome == StepOutcome("done")
    assert read_calls == [(code_change.id, "run-1")]
    assert _pass(code_change).status == Status.PASSED
    with patch(
        "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
    ):
        set_production(code_change)

    after_read_key = credentials_version(agent, secret_values={"API_KEY": "k2"})
    assert workflow_applies(_runtime(after_read_key)) is True
    with patch.object(agent_version_steps, "read_version", _never):
        reused = agent_version_steps.read(after_read_key.id)

    assert reused == StepOutcome("skipped", code="reused")
    assert AgentVersionSetup.no_workspace_objects.filter(
        agent_version_id=after_read_key.id, status=AgentVersionSetup.Status.STORED
    ).exists()


@pytest.mark.parametrize("parent_status", [Status.PENDING, Status.FAILED])
def test_key_change_does_not_skip_reading_when_parent_never_passed(
    agent, settings, parent_status
):
    settings.HARNESS_AGENT_READING_ENABLED = True
    first = _connect(agent)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=first).update(
        preflight_status=parent_status
    )

    child = credentials_version(agent, secret_values={"API_KEY": "k1"})
    runtime = _runtime(child)
    assert workflow_applies(runtime) is True
    assert check_step(runtime) == STEP_READING

    calls = []

    def fake_read(version_id, *, check_id=None):
        calls.append(version_id)
        return ReadOutcome("stored")

    with patch.object(agent_version_steps, "read_version", fake_read):
        outcome = agent_version_steps.read(child.id)

    assert outcome == StepOutcome("done")
    assert calls == [child.id]


def test_key_change_on_unread_production_skips_when_failed_draft_was_read(
    agent, settings
):
    settings.HARNESS_AGENT_READING_ENABLED = False
    production = _connect(agent, commit="a")
    assert _pass(production).status == Status.PASSED

    failed_draft = _connect(agent, parent=production, commit="b", trigger=Trigger.PUSH)
    store_agent(
        agent_version_id=failed_draft.id, agent=source_agent(), sdk_version="0.2.3"
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=failed_draft
    ).update(preflight_status=Status.FAILED)

    settings.HARNESS_AGENT_READING_ENABLED = True
    rotated = credentials_version(agent, secret_values={"API_KEY": "k1"})

    assert _runtime(rotated).parent_id == _runtime(production).id
    assert workflow_applies(_runtime(rotated)) is False
    assert check_step(_runtime(rotated)) == STEP_CHECK
    with patch.object(agent_version_steps, "read_version", _never):
        assert agent_version_steps.read(rotated.id) == StepOutcome(
            "skipped", code=NO_PRIOR_READING
        )


def test_environment_owned_key_change_without_prior_reading_skips_document_reading(
    agent, settings
):
    environment = _environment(agent, 1)
    first = create_agent_version(
        agent,
        parent=None,
        env=environment,
        source=_source("a"),
        prompt="You help.",
        agent_payload={
            "connector": "auto",
            "config": {},
            "definition_owner": "environment",
        },
        trigger=Trigger.CREATION,
        activate=False,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=first).update(
        preflight_status=Status.PASSED
    )

    settings.HARNESS_AGENT_READING_ENABLED = True
    key_child = create_agent_version(
        agent,
        parent=first,
        env=environment,
        secret_values={"API_KEY": "k1"},
        trigger=Trigger.CREDENTIALS,
        activate=False,
    )

    assert document_reading_applies(_runtime(key_child)) is False
    with (
        patch(
            "simulate.tasks.harness_agent_versions.schedule_agent_preflight"
        ) as plain_check,
        patch(
            "simulate.tasks.harness_agent_versions.schedule_agent_document_reading"
        ) as doc_read,
    ):
        _schedule_preflight(key_child.id)
    plain_check.assert_called_once_with(key_child.id)
    doc_read.assert_not_called()

    with (
        patch("simulate.services.agent_reading_sandbox.read_version", _never),
        patch(
            "simulate.tasks.harness_agent_versions.close_old_connections",
            lambda: None,
        ),
    ):
        outcome = read_harness_agent_version_document._original_func(str(key_child.id))
    assert outcome == "skipped"

    code_child = create_agent_version(
        agent,
        parent=first,
        env=environment,
        source=_source("b"),
        prompt="You help.",
        agent_payload={
            "connector": "auto",
            "config": {},
            "definition_owner": "environment",
        },
        trigger=Trigger.SYNC,
        activate=False,
    )
    assert document_reading_applies(_runtime(code_child)) is True


def test_credentials_change_serializer_allows_source_version_id_only_for_credentials():
    from simulate.serializers.requests.agent_version import (
        AgentVersionChangeRequestSerializer,
    )

    version_id = str(uuid.uuid4())
    ok = AgentVersionChangeRequestSerializer(
        data={
            "kind": "credentials",
            "source_version_id": version_id,
            "secret_values": {"AGENTCC_MODEL": "gemini-3.8-flash"},
        }
    )
    assert ok.is_valid(), ok.errors
    assert str(ok.validated_data["source_version_id"]) == version_id

    bad = AgentVersionChangeRequestSerializer(
        data={
            "kind": "upload",
            "source_version_id": version_id,
            "archive_artifact_id": str(uuid.uuid4()),
        }
    )
    assert not bad.is_valid()
    assert "source_version_id" in bad.errors


def test_credentials_version_with_source_version_id_forks_from_non_production_draft(
    agent,
):
    from simulate.services.hosted_harness import HostedHarnessError

    first = _connect(agent)
    assert _pass(first).status == Status.PASSED

    failed_code = create_agent_version(
        agent,
        parent=first,
        env=None,
        source=_source("new-code"),
        trigger=Trigger.UPLOAD,
        activate=False,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=failed_code
    ).update(preflight_status=Status.FAILED)

    fixed = credentials_version(
        agent,
        secret_values={"AGENTCC_MODEL": "gemini-3.8-flash"},
        source_version_id=failed_code.id,
    )
    fixed_rt = _runtime(fixed)
    failed_rt = _runtime(failed_code)
    assert fixed_rt.parent_id == failed_rt.id
    assert fixed_rt.source == failed_rt.source

    with pytest.raises(HostedHarnessError) as exc_info:
        credentials_version(
            agent,
            secret_values={"AGENTCC_MODEL": "gemini-3.8-flash"},
            source_version_id=uuid.uuid4(),
        )
    assert exc_info.value.code == "version_not_found"
    assert exc_info.value.status_code == 404


def test_the_same_change_from_a_non_production_version_twice_returns_one_version(
    agent,
):
    first = _connect(agent)
    assert _pass(first).status == Status.PASSED
    failed_code = create_agent_version(
        agent,
        parent=first,
        env=None,
        source=_source("new-code"),
        trigger=Trigger.UPLOAD,
        activate=False,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=failed_code
    ).update(preflight_status=Status.FAILED)
    values = {"AGENTCC_MODEL": "gemini-3.8-flash"}

    one = change_version(
        agent,
        kind="credentials",
        secret_values=values,
        source_version_id=failed_code.id,
    )
    two = change_version(
        agent,
        kind="credentials",
        secret_values=values,
        source_version_id=failed_code.id,
    )

    assert one.created is True
    assert two.created is False
    assert two.version.id == one.version.id
