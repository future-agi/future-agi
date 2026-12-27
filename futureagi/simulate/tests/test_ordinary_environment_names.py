"""An agent's own .env is taken whole, under the names its code reads."""

import uuid

import pytest

from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.serializers.harness_release import HarnessReleaseAgentRequestSerializer
from simulate.serializers.requests.agent_connect import AgentConnectRequestSerializer
from simulate.serializers.requests.agent_version import (
    AgentVersionChangeRequestSerializer,
)
from simulate.serializers.requests.test_execution import CallExecutionRerunSerializer
from simulate.tests.test_hosted_harness_parallelism import (
    _create_data_with_secret_refs,
    _secret_ref,
)

DOT_ENV = {
    "OPENAI_API_KEY": "sk-example",
    "ENV": "production",
    "GIT_SHA": "a" * 40,
    "CLAUDE_CODE_USE_BEDROCK": "1",
    "CLAUDE_CODE_OAUTH_TOKEN": "token-example",
    "NODE_OPTIONS": "--max-old-space-size=4096",
    "LD_LIBRARY_PATH": "/opt/lib",
}
RUNNER_NAMES = ("PATH", "PYTHONPATH", "HARNESS_PLATFORM_URL", "ALK_HARNESS")


def _connect(values):
    return AgentConnectRequestSerializer(
        data={
            "kind": "archive",
            "archive_artifact_id": str(uuid.uuid4()),
            "name": "Support",
            "env_values": values,
        }
    )


def _change_credentials(values):
    return AgentVersionChangeRequestSerializer(
        data={"kind": "credentials", "secret_values": values}
    )


def _create_job(values):
    data = _create_data_with_secret_refs({}, {"VAPI_API_KEY": _secret_ref()})
    return HarnessJobCreateSerializer(data={**data, "credential_values": values})


def _create_job_with_refs(values):
    refs = {name: _secret_ref(f"agent/{name.lower()}") for name in values}
    return HarnessJobCreateSerializer(
        data=_create_data_with_secret_refs({}, {"VAPI_API_KEY": _secret_ref(), **refs})
    )


def _create_job_with_source_values(values):
    # Only names that are no credential may be sent as plain source values.
    plain = {
        name: value
        for name, value in values.items()
        if not name.endswith(("_KEY", "_TOKEN"))
    }
    return HarnessJobCreateSerializer(
        data=_create_data_with_secret_refs(plain, {"VAPI_API_KEY": _secret_ref()})
    )


def _use_release(values):
    return HarnessReleaseAgentRequestSerializer(
        data={
            "suite_id": str(uuid.uuid4()),
            "agent_version_id": str(uuid.uuid4()),
            "name": "Order release",
            "idempotency_key": "use-release",
            "credential_values": values,
        }
    )


def _rerun(values):
    return CallExecutionRerunSerializer(
        data={
            "rerun_type": "call_and_eval",
            "select_all": True,
            "environment_values": values,
        }
    )


REQUESTS = [
    pytest.param(_connect, id="connect-agent"),
    pytest.param(_change_credentials, id="change-credentials"),
    pytest.param(_create_job, id="create-with-values"),
    pytest.param(_create_job_with_refs, id="create-with-refs"),
    pytest.param(_create_job_with_source_values, id="create-with-source-values"),
    pytest.param(_use_release, id="use-release"),
    pytest.param(_rerun, id="rerun"),
]


@pytest.mark.parametrize("request_with", REQUESTS)
def test_a_dot_env_with_ordinary_names_is_accepted_whole(request_with):
    serializer = request_with(DOT_ENV)

    assert serializer.is_valid(), serializer.errors


@pytest.mark.parametrize("name", RUNNER_NAMES)
@pytest.mark.parametrize("request_with", REQUESTS)
def test_a_name_the_runner_owns_is_refused_and_named(request_with, name):
    serializer = request_with({**DOT_ENV, name: "x"})

    assert not serializer.is_valid()
    assert name in str(serializer.errors)
    assert "NODE_OPTIONS" not in str(serializer.errors)
