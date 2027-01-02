"""Tests for env_hub_job reserved metadata and listing/build/run exclusion filters."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.db.models import Count
from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HostedHarnessJob,
    RunTest,
    TestExecution,
)
from simulate.selectors.agent_environments import LISTED, listed_environment_jobs
from simulate.selectors.runs import (
    comparable_executions,
    user_environment_runs,
    user_executions,
    user_runs,
)
from simulate.serializers.harness_job import (
    HarnessDesignCreateSerializer,
    HarnessJobCreateSerializer,
    HarnessPreflightSerializer,
)
from simulate.services import harness_build_questions
from simulate.services.harness_versioning import first_build
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_provider import _v1_payload

pytestmark = pytest.mark.django_db

HARNESS_JOBS_URL = "/simulate/api/harness-jobs/"
HARNESS_PREFLIGHT_URL = "/simulate/api/harness-jobs/preflight/"
HARNESS_ENVIRONMENTS_URL = "/simulate/api/harness-environments/"

ENV_HUB_RESERVED_KEYS = ("env_hub_job", "env_hub_job_result")
SAMPLE_ENV_HUB_JOB = {
    "schema_version": "futureagi.env-hub-job.v1",
    "version_id": "ver-123",
}
SAMPLE_BENCHMARK_JOB = {
    "schema_version": "futureagi.benchmark-job.v1",
    "action": "seal",
}


def _create_job(
    organization,
    workspace,
    *,
    payload: dict[str, Any] | None = None,
    state: str = HostedHarnessJob.State.RUNNING,
    environment: HostedHarnessJob | None = None,
    test_execution: TestExecution | None = None,
    agent_version: AgentVersion | None = None,
    failure: dict[str, Any] | None = None,
) -> HostedHarnessJob:
    job_payload = (
        {
            "source": {"kind": "github", "repository": "acme/bot"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "metadata": {},
        }
        if payload is None
        else payload
    )
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=environment,
        test_execution=test_execution,
        agent_version=agent_version,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="futureagi.harness-job.v1",
        state=state,
        current_stage=str(state),
        current_attempt_number=1,
        seed=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload=job_payload,
        failure=failure,
    )


def _create_run_test(organization, workspace) -> RunTest:
    return RunTest.no_workspace_objects.create(
        name=f"run-test-{uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )


def _create_execution(run_test: RunTest) -> TestExecution:
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )


def _create_agent_version(organization, workspace) -> AgentVersion:
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"agent-{uuid4().hex[:8]}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Test agent for first-build checks",
        provider="custom",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    return agent_definition.create_version(
        description="Initial version",
        commit_message="First version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )


# ---------------------------------------------------------------------------
# 1. Reserved metadata validation (serializers/harness_job.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reserved_key", ENV_HUB_RESERVED_KEYS)
@pytest.mark.parametrize("private_flag", [False, True])
@pytest.mark.parametrize(
    "forged_value",
    [
        SAMPLE_ENV_HUB_JOB,
        {},
        True,
        False,
        None,
    ],
)
def test_validate_metadata_rejects_env_hub_keys_regardless_of_flag(
    reserved_key: str,
    private_flag: bool,
    forged_value: Any,
) -> None:
    with override_settings(
        ENV_HUB_PRIVATE_PUBLISH=private_flag,
        ENV_HUB_PUBLIC_PUBLISH=private_flag,
    ):
        serializer = HarnessJobCreateSerializer()
        with pytest.raises(ValidationError) as exc_info:
            serializer.validate_metadata({reserved_key: forged_value})
        assert "reserved execution-control keys" in str(exc_info.value)


@pytest.mark.parametrize("reserved_key", ENV_HUB_RESERVED_KEYS)
@pytest.mark.parametrize(
    "serializer_cls",
    [
        HarnessJobCreateSerializer,
        HarnessPreflightSerializer,
        HarnessDesignCreateSerializer,
    ],
)
def test_job_serializers_reject_env_hub_metadata(
    reserved_key: str,
    serializer_cls: type[HarnessJobCreateSerializer],
) -> None:
    payload = _v1_payload(metadata={reserved_key: {"spoofed": True}})
    if serializer_cls is HarnessDesignCreateSerializer:
        payload.pop("agent", None)
    serializer = serializer_cls(data=payload)
    assert not serializer.is_valid()
    assert set(serializer.errors) == {"metadata"}


@pytest.mark.parametrize("private_flag", [False, True])
def test_validate_metadata_accepts_normal_metadata(private_flag: bool) -> None:
    with override_settings(ENV_HUB_PRIVATE_PUBLISH=private_flag):
        metadata = {"name": "regular-environment"}
        assert HarnessJobCreateSerializer().validate_metadata(metadata) == metadata


@pytest.mark.parametrize("reserved_key", ENV_HUB_RESERVED_KEYS)
@pytest.mark.parametrize("private_flag", [False, True])
@pytest.mark.parametrize("endpoint_url", [HARNESS_JOBS_URL, HARNESS_PREFLIGHT_URL])
def test_http_api_rejects_env_hub_metadata_with_400(
    user,
    workspace,
    reserved_key: str,
    private_flag: bool,
    endpoint_url: str,
) -> None:
    client = APIClient()
    client.force_authenticate(user=user)
    before_count = HostedHarnessJob.no_workspace_objects.count()

    with override_settings(
        ENV_HUB_PRIVATE_PUBLISH=private_flag,
        ENV_HUB_PUBLIC_PUBLISH=private_flag,
    ):
        response = client.post(
            endpoint_url,
            _v1_payload(metadata={reserved_key: {"spoofed": True}}),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 400, response.content
    assert "reserved execution-control keys" in response.content.decode("utf-8")
    assert HostedHarnessJob.no_workspace_objects.count() == before_count


# ---------------------------------------------------------------------------
# 2. Agent environment listing filter (selectors/agent_environments.py)
# ---------------------------------------------------------------------------


def test_listed_environment_jobs_excludes_env_hub_job_and_keeps_normal_jobs(
    organization, workspace
) -> None:
    normal_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"name": "regular-env"}},
    )
    empty_payload_job = _create_job(organization, workspace, payload={})
    review_adaptation_job = _create_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.RUNNING,
        payload={"metadata": {"adaptation": {"mode": "review"}}},
    )
    benchmark_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"benchmark_job": SAMPLE_BENCHMARK_JOB}},
    )
    env_hub_dict_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"env_hub_job": SAMPLE_ENV_HUB_JOB}},
    )
    env_hub_bool_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"env_hub_job": True}},
    )
    env_hub_empty_dict_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"env_hub_job": {}}},
    )
    env_hub_with_review_adaptation = _create_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.RUNNING,
        payload={
            "metadata": {
                "adaptation": {"mode": "review"},
                "env_hub_job": SAMPLE_ENV_HUB_JOB,
            }
        },
    )

    expected_ids = {
        normal_job.id,
        empty_payload_job.id,
        review_adaptation_job.id,
    }
    excluded_ids = {
        benchmark_job.id,
        env_hub_dict_job.id,
        env_hub_bool_job.id,
        env_hub_empty_dict_job.id,
        env_hub_with_review_adaptation.id,
    }

    listed_ids = set(
        listed_environment_jobs()
        .filter(organization=organization, workspace=workspace)
        .values_list("id", flat=True)
    )
    direct_filter_ids = set(
        HostedHarnessJob.no_workspace_objects.filter(
            LISTED, organization=organization, workspace=workspace
        ).values_list("id", flat=True)
    )

    assert listed_ids == expected_ids
    assert direct_filter_ids == expected_ids
    assert listed_ids.isdisjoint(excluded_ids)


def test_http_environments_list_hides_env_hub_job(
    user, organization, workspace
) -> None:
    normal_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"name": "visible-env"}},
    )
    hidden_job = _create_job(
        organization,
        workspace,
        payload={
            "metadata": {"name": "certify-env", "env_hub_job": SAMPLE_ENV_HUB_JOB}
        },
    )

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        HARNESS_ENVIRONMENTS_URL,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200, response.content
    returned_ids = {row["id"] for row in response.json()["results"]}
    assert str(normal_job.id) in returned_ids
    assert str(hidden_job.id) not in returned_ids


# ---------------------------------------------------------------------------
# 3. Run listing filters (selectors/runs.py)
# ---------------------------------------------------------------------------


def test_user_runs_excludes_env_hub_job_and_keeps_normal_jobs(
    organization, workspace
) -> None:
    normal_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"name": "normal-run"}},
    )
    empty_payload_job = _create_job(organization, workspace, payload={})
    null_metadata_job = _create_job(
        organization,
        workspace,
        payload={"metadata": None},
    )
    benchmark_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"benchmark_job": SAMPLE_BENCHMARK_JOB}},
    )
    env_hub_with_schema = _create_job(
        organization,
        workspace,
        payload={"metadata": {"env_hub_job": SAMPLE_ENV_HUB_JOB}},
    )
    env_hub_without_schema = _create_job(
        organization,
        workspace,
        payload={"metadata": {"env_hub_job": {"version_id": "ver-456"}}},
    )
    env_hub_bool = _create_job(
        organization,
        workspace,
        payload={"metadata": {"env_hub_job": True}},
    )
    env_hub_empty_dict = _create_job(
        organization,
        workspace,
        payload={"metadata": {"env_hub_job": {}}},
    )

    returned_ids = set(
        HostedHarnessJob.no_workspace_objects.filter(
            user_runs(), organization=organization, workspace=workspace
        ).values_list("id", flat=True)
    )

    assert returned_ids == {
        normal_job.id,
        empty_payload_job.id,
        null_metadata_job.id,
    }
    assert returned_ids.isdisjoint(
        {
            benchmark_job.id,
            env_hub_with_schema.id,
            env_hub_without_schema.id,
            env_hub_bool.id,
            env_hub_empty_dict.id,
        }
    )


def test_user_and_comparable_executions_exclude_env_hub_job_and_keep_bare_runs(
    organization, workspace
) -> None:
    run_test = _create_run_test(organization, workspace)
    bare_execution = _create_execution(run_test)
    normal_execution = _create_execution(run_test)
    empty_payload_execution = _create_execution(run_test)
    benchmark_execution = _create_execution(run_test)
    env_hub_execution = _create_execution(run_test)

    _create_job(
        organization,
        workspace,
        test_execution=normal_execution,
        payload={"metadata": {"name": "user-run"}},
    )
    _create_job(
        organization,
        workspace,
        test_execution=empty_payload_execution,
        payload={},
    )
    _create_job(
        organization,
        workspace,
        test_execution=benchmark_execution,
        payload={"metadata": {"benchmark_job": SAMPLE_BENCHMARK_JOB}},
    )
    _create_job(
        organization,
        workspace,
        test_execution=env_hub_execution,
        payload={"metadata": {"env_hub_job": SAMPLE_ENV_HUB_JOB}},
    )

    expected_execution_ids = {
        bare_execution.id,
        normal_execution.id,
        empty_payload_execution.id,
    }

    visible_ids = set(
        user_executions().filter(run_test=run_test).values_list("id", flat=True)
    )
    comparable_ids = set(
        comparable_executions().filter(run_test=run_test).values_list("id", flat=True)
    )

    assert visible_ids == expected_execution_ids
    assert comparable_ids == expected_execution_ids
    assert benchmark_execution.id not in visible_ids
    assert env_hub_execution.id not in visible_ids


def test_user_environment_runs_and_join_aggregate_exclude_env_hub_job(
    organization, workspace
) -> None:
    environment = _create_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        payload={"metadata": {"name": "parent-env"}},
    )
    normal_child_run = _create_job(
        organization,
        workspace,
        environment=environment,
        payload={"metadata": {"name": "child-run"}},
    )
    env_hub_child_run = _create_job(
        organization,
        workspace,
        environment=environment,
        payload={"metadata": {"env_hub_job": SAMPLE_ENV_HUB_JOB}},
    )

    child_ids = set(user_environment_runs(environment).values_list("id", flat=True))
    assert child_ids == {normal_child_run.id}
    assert env_hub_child_run.id not in child_ids

    annotated = (
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id)
        .annotate(
            visible_run_count=Count(
                "simulation_runs",
                filter=user_runs("simulation_runs__"),
            )
        )
        .get()
    )
    assert annotated.visible_run_count == 1


@override_settings(HARNESS_PROVIDER="hosted")
def test_http_harness_jobs_list_hides_env_hub_job(
    user, organization, workspace
) -> None:
    normal_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"name": "visible-job"}},
    )
    hidden_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {"env_hub_job": SAMPLE_ENV_HUB_JOB}},
    )

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        f"{HARNESS_JOBS_URL}?page_size=50",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200, response.content
    returned_ids = {row["id"] for row in response.json()["results"]}
    assert str(normal_job.id) in returned_ids
    assert str(hidden_job.id) not in returned_ids


# ---------------------------------------------------------------------------
# 4. Typed build questions (services/harness_build_questions.py)
# ---------------------------------------------------------------------------


def test_build_questions_enabled_and_capability_exclude_env_hub_job(
    organization, workspace, settings
) -> None:
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    capability_meta = {"input_requests": {"version": 1}}

    normal_job = _create_job(
        organization,
        workspace,
        payload={"metadata": dict(capability_meta)},
    )
    benchmark_job = _create_job(
        organization,
        workspace,
        payload={
            "metadata": {
                **capability_meta,
                "benchmark_job": SAMPLE_BENCHMARK_JOB,
            }
        },
    )
    env_hub_dict_job = _create_job(
        organization,
        workspace,
        payload={
            "metadata": {
                **capability_meta,
                "env_hub_job": SAMPLE_ENV_HUB_JOB,
            }
        },
    )
    env_hub_bool_job = _create_job(
        organization,
        workspace,
        payload={"metadata": {**capability_meta, "env_hub_job": True}},
    )

    assert harness_build_questions.enabled(normal_job) is True
    assert harness_build_questions.job_has_capability(normal_job) is True

    for excluded_job in (benchmark_job, env_hub_dict_job, env_hub_bool_job):
        assert harness_build_questions.enabled(excluded_job) is False
        assert harness_build_questions.job_has_capability(excluded_job) is False


@pytest.mark.parametrize(
    ("job_state", "extra_metadata"),
    [
        (HostedHarnessJob.State.RUNNING, {}),
        (HostedHarnessJob.State.PARKED, {"build_parked": True}),
    ],
)
def test_build_questions_is_build_turn_and_gate_exclude_env_hub_job(
    organization,
    workspace,
    settings,
    job_state: str,
    extra_metadata: dict[str, Any],
) -> None:
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = True

    normal_job = _create_job(
        organization,
        workspace,
        state=job_state,
        payload={"metadata": dict(extra_metadata)},
    )
    benchmark_job = _create_job(
        organization,
        workspace,
        state=job_state,
        payload={
            "metadata": {
                **extra_metadata,
                "benchmark_job": SAMPLE_BENCHMARK_JOB,
            }
        },
    )
    env_hub_dict_job = _create_job(
        organization,
        workspace,
        state=job_state,
        payload={
            "metadata": {
                **extra_metadata,
                "env_hub_job": SAMPLE_ENV_HUB_JOB,
            }
        },
    )
    env_hub_bool_job = _create_job(
        organization,
        workspace,
        state=job_state,
        payload={"metadata": {**extra_metadata, "env_hub_job": True}},
    )

    assert harness_build_questions.is_build_turn(normal_job) is True
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_build_questions.enforce_build_free_text_gate(
            normal_job, kind="user_message"
        )
    assert exc_info.value.status_code == 409

    for excluded_job in (benchmark_job, env_hub_dict_job, env_hub_bool_job):
        assert harness_build_questions.is_build_turn(excluded_job) is False
        harness_build_questions.enforce_build_free_text_gate(
            excluded_job, kind="user_message"
        )


# ---------------------------------------------------------------------------
# 5. First-build versioning offers (services/harness_versioning/first_build.py)
# ---------------------------------------------------------------------------


def test_first_build_never_built_failed_and_offer_exclude_env_hub_job(
    organization, workspace, settings
) -> None:
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_VERSIONING_NUDGES_ENABLED = True

    agent_version = _create_agent_version(organization, workspace)
    retryable_failure = {
        "domain": "agent",
        "code": "health_check_failed",
        "retryable": True,
    }

    normal_failed_job = _create_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.FAILED,
        agent_version=agent_version,
        failure=retryable_failure,
        payload={"metadata": {"name": "failed-first-build"}},
    )
    benchmark_failed_job = _create_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.FAILED,
        agent_version=agent_version,
        failure=retryable_failure,
        payload={"metadata": {"benchmark_job": SAMPLE_BENCHMARK_JOB}},
    )
    env_hub_dict_failed_job = _create_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.FAILED,
        agent_version=agent_version,
        failure=retryable_failure,
        payload={"metadata": {"env_hub_job": SAMPLE_ENV_HUB_JOB}},
    )
    env_hub_bool_failed_job = _create_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.FAILED,
        agent_version=agent_version,
        failure=retryable_failure,
        payload={"metadata": {"env_hub_job": True}},
    )

    assert first_build.never_built_failed(normal_failed_job) is True
    assert first_build.never_built_failed(benchmark_failed_job) is False
    assert first_build.never_built_failed(env_hub_dict_failed_job) is False
    assert first_build.never_built_failed(env_hub_bool_failed_job) is False

    assert first_build.offer_first_build(env_hub_dict_failed_job.id) is None
    assert first_build.offer_first_build(env_hub_bool_failed_job.id) is None
