"""Credential-reuse guard tests (D9, P7, PLAT-2)."""

from __future__ import annotations

import logging

import pytest

from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.harness_agent_versions import (
    MATCH_REPOSITORY,
    AdmittedMatch,
    CredentialSet,
    SubmittedCredentials,
    bind_admitted,
    stored_version_values,
)
from simulate.services.harness_credential_probes import ProbeResult
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.test_harness_agent_creation import (
    AGENT_VALUES,
    PREFLIGHT_URL,
    _connected_from_agents_page,
    _job,
    _post,
    _repo,
)
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.django_db

STORED_KEY = AGENT_VALUES["OPENAI_API_KEY"]
NEW_VALID_KEY = "sk-guard-valid-override-secret-value-999"
NEW_WRONG_KEY = "sk-guard-wrong-override-secret-value-000"


@pytest.fixture(autouse=True)
def reuse_guard_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True
    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = False
    settings.HARNESS_CREDENTIAL_REUSE_GUARD_ENABLED = True


def _assert_no_secrets_in_logs(caplog, *secrets: str) -> None:
    dumped = "\n".join(f"{rec.getMessage()} {rec.args!r}" for rec in caplog.records)
    for secret in secrets:
        assert secret not in dumped, f"Secret leaked into logs: {secret[:6]}..."


def test_same_submitted_values_reuse_parent_version_without_fork(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    caplog,
):
    caplog.set_level(logging.INFO)
    connected = _connected_from_agents_page(user, workspace)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=connected.version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    versions_before = AgentVersion.no_workspace_objects.filter(
        agent_definition=connected.definition
    ).count()

    job = _job(_post(client, workspace, _repo(values={"OPENAI_API_KEY": STORED_KEY})))

    assert job.agent_version_id == connected.version.id
    assert (
        AgentVersion.no_workspace_objects.filter(
            agent_definition=connected.definition
        ).count()
        == versions_before
    )
    assert stored_version_values(connected.version.id)["OPENAI_API_KEY"] == STORED_KEY
    _assert_no_secrets_in_logs(caplog, STORED_KEY)


def test_different_valid_values_create_non_activated_child_and_leave_parent_untouched(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    caplog,
):
    caplog.set_level(logging.INFO)
    connected = _connected_from_agents_page(user, workspace)
    AgentVersion.no_workspace_objects.filter(id=connected.version.id).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=connected.version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)

    def accept_new_key(secret_payload):
        assert secret_payload["credential_values"]["OPENAI_API_KEY"] == NEW_VALID_KEY
        return [
            ProbeResult(
                "openai",
                "OpenAI",
                ("OPENAI_API_KEY",),
                True,
                "OpenAI accepted OPENAI_API_KEY",
            ).as_dict()
        ]

    gates.probe.side_effect = accept_new_key
    job = _job(
        _post(client, workspace, _repo(values={"OPENAI_API_KEY": NEW_VALID_KEY}))
    )

    assert job.agent_version_id != connected.version.id
    child = AgentVersion.no_workspace_objects.get(id=job.agent_version_id)
    child_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version=child
    )
    parent = AgentVersion.no_workspace_objects.get(id=connected.version.id)

    # Child is non-activated (DRAFT) and passed preflight; parent stays ACTIVE & untouched.
    assert child.agent_definition_id == connected.definition.id
    assert child.status == AgentVersion.StatusChoices.DRAFT
    assert (
        child_runtime.preflight_status
        == HarnessAgentVersionRuntime.PreflightStatus.PASSED
    )
    assert child_runtime.trigger == HarnessAgentVersionRuntime.Trigger.CREDENTIALS
    assert stored_version_values(child.id)["OPENAI_API_KEY"] == NEW_VALID_KEY

    assert parent.status == AgentVersion.StatusChoices.ACTIVE
    assert stored_version_values(parent.id)["OPENAI_API_KEY"] == STORED_KEY
    _assert_no_secrets_in_logs(caplog, STORED_KEY, NEW_VALID_KEY)


def test_different_rejected_values_persist_non_activated_failed_child_and_refuse_build(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    caplog,
):
    caplog.set_level(logging.INFO)
    connected = _connected_from_agents_page(user, workspace)
    AgentVersion.no_workspace_objects.filter(id=connected.version.id).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=connected.version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    jobs_before = HostedHarnessJob.no_workspace_objects.count()

    def reject_wrong_key(secret_payload):
        if (secret_payload.get("credential_values") or {}).get(
            "OPENAI_API_KEY"
        ) == NEW_WRONG_KEY:
            return [
                ProbeResult(
                    "openai",
                    "OpenAI",
                    ("OPENAI_API_KEY",),
                    False,
                    "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
                    rejected=True,
                ).as_dict()
            ]
        return []

    gates.probe.side_effect = reject_wrong_key
    response = _post(client, workspace, _repo(values={"OPENAI_API_KEY": NEW_WRONG_KEY}))

    assert response.status_code == 422, response.content
    body = response.json()
    assert body["error"] == "agent_preflight_failed"
    assert "agent_version_id" in body
    assert HostedHarnessJob.no_workspace_objects.count() == jobs_before

    child = AgentVersion.no_workspace_objects.get(id=body["agent_version_id"])
    child_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version=child
    )
    parent = AgentVersion.no_workspace_objects.get(id=connected.version.id)

    assert child.id != parent.id
    assert child.status == AgentVersion.StatusChoices.DRAFT
    assert (
        child_runtime.preflight_status
        == HarnessAgentVersionRuntime.PreflightStatus.FAILED
    )
    assert parent.status == AgentVersion.StatusChoices.ACTIVE
    assert stored_version_values(parent.id)["OPENAI_API_KEY"] == STORED_KEY
    _assert_no_secrets_in_logs(caplog, STORED_KEY, NEW_WRONG_KEY)


def test_bind_admitted_carries_submitted_through_instead_of_dropping(
    user,
    workspace,
    gates,  # noqa: F811
    caplog,
):
    caplog.set_level(logging.INFO)
    connected = _connected_from_agents_page(user, workspace)
    match = AdmittedMatch(
        kind=MATCH_REPOSITORY,
        definition_id=connected.definition.id,
        version_id=connected.version.id,
        source={
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
        },
        default_branch="main",
    )
    submitted = SubmittedCredentials(
        secret_set=CredentialSet(env={"OPENAI_API_KEY": NEW_VALID_KEY}),
        provider_secrets={},
    )
    payload = _repo()
    payload.pop("credential_values", None)

    gates.probe.return_value = [
        ProbeResult(
            "openai",
            "OpenAI",
            ("OPENAI_API_KEY",),
            True,
            "OpenAI accepted OPENAI_API_KEY",
        ).as_dict()
    ]
    job, _created = create_hosted_job(
        user.organization,
        payload,
        idempotency_key="bind-admitted-guard-test",
        workspace=workspace,
        on_create=lambda j: bind_admitted(
            j,
            dict(j.payload.get("metadata") or {}),
            match,
            submitted=submitted,
            user=user,
        ),
    )

    assert job.agent_version_id != connected.version.id
    assert (
        stored_version_values(job.agent_version_id)["OPENAI_API_KEY"] == NEW_VALID_KEY
    )
    assert stored_version_values(connected.version.id)["OPENAI_API_KEY"] == STORED_KEY
    _assert_no_secrets_in_logs(caplog, STORED_KEY, NEW_VALID_KEY)


def test_preflight_surfaces_connected_agent_values_when_submitted_values_differ(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    caplog,
):
    caplog.set_level(logging.INFO)
    _connected_from_agents_page(user, workspace)

    gates.probe.return_value = [
        ProbeResult(
            "openai",
            "OpenAI",
            ("OPENAI_API_KEY",),
            True,
            "OpenAI accepted OPENAI_API_KEY",
        ).as_dict()
    ]
    diff_resp = client.post(
        PREFLIGHT_URL,
        _repo(values={"OPENAI_API_KEY": NEW_VALID_KEY}),
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    same_resp = client.post(
        PREFLIGHT_URL,
        _repo(values={"OPENAI_API_KEY": STORED_KEY}),
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert diff_resp.status_code == 200, diff_resp.content
    diff_checks = {c["id"]: c for c in diff_resp.json()["checks"]}
    assert "connected_agent_values" in diff_checks
    assert diff_checks["connected_agent_values"]["status"] == "warn"
    assert (
        diff_checks["connected_agent_values"]["reason_code"]
        == "credential_values_differ"
    )

    assert same_resp.status_code == 200, same_resp.content
    same_checks = {c["id"]: c for c in same_resp.json()["checks"]}
    assert "connected_agent_values" not in same_checks
    _assert_no_secrets_in_logs(caplog, STORED_KEY, NEW_VALID_KEY)


def test_guard_off_keeps_existing_reuse_behavior(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    settings,
):
    settings.HARNESS_CREDENTIAL_REUSE_GUARD_ENABLED = False
    connected = _connected_from_agents_page(user, workspace)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=connected.version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    versions_before = AgentVersion.no_workspace_objects.filter(
        agent_definition=connected.definition
    ).count()

    job = _job(
        _post(client, workspace, _repo(values={"OPENAI_API_KEY": NEW_VALID_KEY}))
    )

    assert job.agent_version_id == connected.version.id
    assert (
        AgentVersion.no_workspace_objects.filter(
            agent_definition=connected.definition
        ).count()
        == versions_before
    )


def test_file_credentials_do_not_crash_and_fork_when_changed(
    user,
    workspace,
    gates,  # noqa: F811
    caplog,
):
    from simulate.services.harness_agent_versions import CredentialFile

    caplog.set_level(logging.INFO)
    connected = _connected_from_agents_page(user, workspace)
    adc_secret = '{"type": "service_account", "private_key": "file-secret-value-123"}'
    match = AdmittedMatch(
        kind=MATCH_REPOSITORY,
        definition_id=connected.definition.id,
        version_id=connected.version.id,
        source={"kind": "github", "repository": "acme/agent", "ref": "main"},
        default_branch="main",
    )
    submitted = SubmittedCredentials(
        secret_set=CredentialSet(
            env={},
            files={
                "GOOGLE_APPLICATION_CREDENTIALS_JSON": CredentialFile(
                    alias="GOOGLE_APPLICATION_CREDENTIALS_JSON",
                    content=adc_secret.encode("utf-8"),
                )
            },
        ),
        provider_secrets={},
    )
    payload = _repo()
    payload.pop("credential_values", None)

    job, _created = create_hosted_job(
        user.organization,
        payload,
        idempotency_key="bind-admitted-file-cred-test",
        workspace=workspace,
        on_create=lambda j: bind_admitted(
            j,
            dict(j.payload.get("metadata") or {}),
            match,
            submitted=submitted,
            user=user,
        ),
    )

    assert job.agent_version_id != connected.version.id
    assert (
        "GOOGLE_APPLICATION_CREDENTIALS_JSON"
        in HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=job.agent_version_id
        ).credential_names
    )
    assert (
        "GOOGLE_APPLICATION_CREDENTIALS_JSON"
        not in HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=connected.version.id
        ).credential_names
    )
    _assert_no_secrets_in_logs(caplog, STORED_KEY, "file-secret-value-123")


def test_idempotent_replay_does_not_create_duplicate_child_version(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
):
    connected = _connected_from_agents_page(user, workspace)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=connected.version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    gates.probe.return_value = [
        ProbeResult(
            "openai",
            "OpenAI",
            ("OPENAI_API_KEY",),
            True,
            "OpenAI accepted OPENAI_API_KEY",
        ).as_dict()
    ]
    body = _repo(values={"OPENAI_API_KEY": NEW_VALID_KEY})

    first = _job(_post(client, workspace, body, key="idem-reuse-guard-1"))
    versions_after_first = AgentVersion.no_workspace_objects.filter(
        agent_definition=connected.definition
    ).count()
    second = _job(_post(client, workspace, body, key="idem-reuse-guard-1"))
    versions_after_second = AgentVersion.no_workspace_objects.filter(
        agent_definition=connected.definition
    ).count()

    assert first.id == second.id
    assert first.agent_version_id == second.agent_version_id
    assert first.agent_version_id != connected.version.id
    assert versions_after_second == versions_after_first


def test_changed_vault_secret_ref_compares_against_saved_version_not_itself(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
    caplog,
):
    from simulate.models import HostedHarnessSecret
    from simulate.services.harness_agent_versions import reused_credentials_differ

    caplog.set_level(logging.INFO)
    connected = _connected_from_agents_page(user, workspace)
    AgentVersion.no_workspace_objects.filter(id=connected.version.id).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=connected.version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)

    wrong_secret = HostedHarnessSecret.objects.create(
        organization=user.organization,
        name="reuse-guard-changed-openai",
        version="1",
        encrypted_value=NEW_WRONG_KEY,
    )
    changed_ref = {
        "manager": "platform-vault",
        "key": wrong_secret.name,
        "version": "1",
        "purpose": "target_provider",
    }

    # Direct regression check: payload carries the incoming ref, yet comparison
    # MUST read the saved version's value (STORED_KEY), not compare the ref with itself.
    assert (
        reused_credentials_differ(
            user.organization,
            workspace,
            {"agent": {"secret_refs": {"OPENAI_API_KEY": changed_ref}}},
            connected.version.id,
            {"OPENAI_API_KEY": NEW_WRONG_KEY},
        )
        is True
    )

    # Full create path: changed ref triggers child fork + live probe rejection.
    def reject_wrong_key(secret_payload):
        if (secret_payload.get("credential_values") or {}).get(
            "OPENAI_API_KEY"
        ) == NEW_WRONG_KEY:
            return [
                ProbeResult(
                    "openai",
                    "OpenAI",
                    ("OPENAI_API_KEY",),
                    False,
                    "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
                    rejected=True,
                ).as_dict()
            ]
        return []

    gates.probe.side_effect = reject_wrong_key
    body = _repo()
    body.pop("credential_values", None)
    body["agent"]["secret_refs"] = {"OPENAI_API_KEY": changed_ref}

    response = _post(client, workspace, body)

    assert response.status_code == 422, response.content
    resp_body = response.json()
    assert resp_body["error"] == "agent_preflight_failed"
    assert resp_body["agent_version_id"] != str(connected.version.id)
    assert stored_version_values(connected.version.id)["OPENAI_API_KEY"] == STORED_KEY
    _assert_no_secrets_in_logs(caplog, STORED_KEY, NEW_WRONG_KEY)


def test_source_environment_values_trigger_reuse_guard_warn_and_fork_when_changed(
    client,  # noqa: F811
    user,
    workspace,
    gates,  # noqa: F811
):
    from simulate.services.harness_agent_versions import change_credentials

    connected = _connected_from_agents_page(user, workspace)
    seeded = change_credentials(
        None,
        secret_values={"OPENAI_API_KEY": STORED_KEY, "MODEL_NAME": "gemini-2.0-flash"},
        parent=connected.version,
        user=user,
        activate=True,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=seeded).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED
    )

    # Same MODEL_NAME in source.environment_values -> no warning and no fork.
    same_body = _repo()
    same_body.pop("credential_values", None)
    same_body["source"]["environment_values"] = {"MODEL_NAME": "gemini-2.0-flash"}
    same_preflight = client.post(
        PREFLIGHT_URL,
        same_body,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert same_preflight.status_code == 200, same_preflight.content
    assert "connected_agent_values" not in {
        c["id"] for c in same_preflight.json()["checks"]
    }
    same_job = _job(_post(client, workspace, same_body))
    assert same_job.agent_version_id == seeded.id

    # Changed MODEL_NAME in source.environment_values -> preflight warns
    # credential_values_differ and submit forks a non-activated child version
    # carrying the new MODEL_NAME overlaid on the parent's stored credentials.
    changed_body = _repo()
    changed_body.pop("credential_values", None)
    changed_body["source"]["environment_values"] = {"MODEL_NAME": "gemini-2.5-flash"}
    diff_preflight = client.post(
        PREFLIGHT_URL,
        changed_body,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert diff_preflight.status_code == 200, diff_preflight.content
    diff_checks = {c["id"]: c for c in diff_preflight.json()["checks"]}
    assert diff_checks["connected_agent_values"]["status"] == "warn"
    assert (
        diff_checks["connected_agent_values"]["reason_code"]
        == "credential_values_differ"
    )

    changed_job = _job(_post(client, workspace, changed_body))
    assert changed_job.agent_version_id != seeded.id
    child_values = stored_version_values(changed_job.agent_version_id)
    assert child_values["MODEL_NAME"] == "gemini-2.5-flash"
    assert child_values["OPENAI_API_KEY"] == STORED_KEY
    assert stored_version_values(seeded.id)["MODEL_NAME"] == "gemini-2.0-flash"
