from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import AgentScan, HarnessAgentVersionRuntime
from simulate.services.agent_connect import connect_checked_source
from simulate.services.harness_agent_versions import (
    CredentialSet,
    SubmittedCredentials,
    _failed_only_on_unchecked_keys,
    check_creation_credentials,
    preflight_agent_version,
)
from simulate.services.harness_credential_probes import ProbeResult
from simulate.services.harness_credentials import agent_version_secret_ref
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_provider import _v1_payload

_SOURCE_ANALYSIS = ([], [], 3, ["OPENAI_API_KEY"], [], [])


def _openai_payload():
    payload = _v1_payload()
    payload["agent"] = {
        "connector": "auto",
        "config": {},
        "secret_refs": {"OPENAI_API_KEY": agent_version_secret_ref("OPENAI_API_KEY")},
    }
    return payload


def _submitted(env):
    return SubmittedCredentials(secret_set=CredentialSet(env=env), provider_secrets={})


def _openai_probe(message, **flags):
    return ProbeResult(
        "openai", "OpenAI", ("OPENAI_API_KEY",), False, message, **flags
    ).as_dict()


def _check(probe, env=None, payload=None):
    with (
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=probe,
        ),
        patch(
            "simulate.services.harness_provider._scan_required_env_spec",
            return_value=([], []),
        ),
    ):
        return check_creation_credentials(
            SimpleNamespace(id="org-1"),
            payload or _openai_payload(),
            _submitted({"OPENAI_API_KEY": "sk-test"} if env is None else env),
            _SOURCE_ANALYSIS,
            workspace=SimpleNamespace(id="ws-1"),
        )


@pytest.mark.parametrize(
    "probe",
    [
        pytest.param(
            _openai_probe(
                "Couldn't reach OpenAI (ReadTimeout); try again",
                retryable=True,
                reason_code="unreachable",
            ),
            id="unreachable",
        ),
        pytest.param(
            _openai_probe(
                "OpenAI at OPENAI_BASE_URL could not verify OPENAI_API_KEY",
                unverified=True,
            ),
            id="unverified",
        ),
    ],
)
def test_creation_goes_ahead_when_a_key_could_not_be_checked(probe):
    check = _check([probe])

    assert check.required_variable_names == ["OPENAI_API_KEY"]


@pytest.mark.parametrize(
    "probe",
    [
        pytest.param(
            _openai_probe(
                "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
                rejected=True,
                reason_code="auth_rejected",
            ),
            id="rejected",
        ),
        pytest.param(
            _openai_probe(
                "OpenAI returned HTTP 404 for OPENAI_API_KEY",
                reason_code="provider_error",
            ),
            id="http-404",
        ),
        pytest.param(
            _openai_probe(
                "OpenAI redirected the check (HTTP 302); check OPENAI_API_KEY",
                reason_code="provider_error",
            ),
            id="redirect",
        ),
        pytest.param(
            _openai_probe("OpenAI check could not run: OPENAI_BASE_URL refused"),
            id="url-refused",
        ),
    ],
)
def test_creation_refuses_a_key_that_failed_for_good(probe):
    with pytest.raises(HostedHarnessError) as exc_info:
        _check([probe])

    assert exc_info.value.code == "agent_preflight_failed"
    assert exc_info.value.status_code == 422


def test_creation_refuses_when_one_key_is_unchecked_and_another_failed_for_good():
    with pytest.raises(HostedHarnessError) as exc_info:
        _check(
            [
                _openai_probe("Couldn't reach OpenAI; try again", retryable=True),
                ProbeResult(
                    "deepgram",
                    "Deepgram",
                    ("DEEPGRAM_API_KEY",),
                    False,
                    "Deepgram returned HTTP 404 for DEEPGRAM_API_KEY",
                    reason_code="provider_error",
                ).as_dict(),
            ]
        )

    assert exc_info.value.code == "agent_preflight_failed"


def test_creation_refuses_a_missing_key_even_when_another_is_unchecked():
    with pytest.raises(HostedHarnessError) as exc_info:
        _check(
            [_openai_probe("Couldn't reach OpenAI; try again", retryable=True)],
            env={},
            payload={
                **_openai_payload(),
                "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
            },
        )

    assert exc_info.value.code == "agent_preflight_failed"


def test_only_key_checks_with_unchecked_keys_pass():
    unchecked = {"provider": "openai", "ok": False, "retryable": True}
    key_check = {"id": "credentials_valid", "status": "failed"}

    assert _failed_only_on_unchecked_keys([key_check], [unchecked])
    assert not _failed_only_on_unchecked_keys([], [unchecked])
    assert not _failed_only_on_unchecked_keys(
        [key_check, {"id": "provider_target", "status": "failed"}], [unchecked]
    )
    assert not _failed_only_on_unchecked_keys(
        [key_check], [{**unchecked, "rejected": True}]
    )
    assert not _failed_only_on_unchecked_keys(
        [key_check], [{"provider": "openai", "ok": False}]
    )
    assert not _failed_only_on_unchecked_keys(
        [key_check], [{"provider": "vapi_target", "ok": False, "retryable": True}]
    )


@pytest.mark.django_db
def test_version_preflight_asks_for_the_picked_agents_keys_in_a_multi_agent_repo(
    settings, organization, workspace, user
):
    settings.HARNESS_VERSIONING_ENABLED = True
    commit_sha = "b" * 40
    AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        status=AgentScan.Status.FOUND,
        source={
            "kind": "github",
            "repository": "acme/multi-agent",
            "ref": "main",
            "commit_sha": commit_sha,
        },
        report={
            "commit_sha": commit_sha,
            "agents": [
                {"subfolder": "", "entry": "a.py", "required_env_names": ["A_KEY"]},
                {"subfolder": "", "entry": "b.py", "required_env_names": ["B_KEY"]},
            ],
        },
    )
    connected = connect_checked_source(
        organization=organization,
        workspace=workspace,
        user=user,
        source={
            "kind": "github",
            "repository": "acme/multi-agent",
            "ref": "main",
            "commit_sha": commit_sha,
            "subfolder": "",
            "entry": "b.py",
            "visibility": "public",
        },
        name="Agent B",
        queue_check=False,
    )

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], [], 2, [], [], []),
        ),
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
    ):
        result = preflight_agent_version(connected.version, activate=False)

    assert result.status == HarnessAgentVersionRuntime.PreflightStatus.FAILED
    assert "B_KEY" in result.report["missing"]
    assert "A_KEY" not in result.report["missing"]


@pytest.mark.django_db
def test_version_preflight_asks_for_a_nested_archive_agents_keys(
    settings, organization, workspace, user
):
    settings.HARNESS_VERSIONING_ENABLED = True
    artifact_id = str(uuid.uuid4())
    AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        status=AgentScan.Status.FOUND,
        source={"kind": "archive", "archive_artifact_id": artifact_id},
        report={
            "agents": [
                {
                    "subfolder": "agents/support",
                    "entry": "agents/support/main.py",
                    "required_env_names": ["SUPPORT_DB_URL"],
                }
            ]
        },
    )
    connected = connect_checked_source(
        organization=organization,
        workspace=workspace,
        user=user,
        source={
            "kind": "archive",
            "archive_artifact_id": artifact_id,
            "entry": "agents/support/main.py",
        },
        name="Support Archive Agent",
        queue_check=False,
    )

    with (
        patch(
            "simulate.services.harness_provider._preflight_source_connectors",
            return_value=([], [], 2, [], [], []),
        ),
        patch(
            "simulate.services.harness_provider._preflight_credential_probe",
            return_value=[],
        ),
    ):
        result = preflight_agent_version(connected.version, activate=False)

    assert result.status == HarnessAgentVersionRuntime.PreflightStatus.FAILED
    assert "SUPPORT_DB_URL" in result.report["missing"]
