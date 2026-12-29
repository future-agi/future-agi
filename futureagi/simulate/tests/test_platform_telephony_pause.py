"""The platform telephony pause: while it is on, hosted jobs that would call over the
platform LiveKit project are refused at creation, at each run, rerun and resume, and at
launch; others run as before."""

import asyncio
import copy
import uuid
from functools import partial
from unittest.mock import Mock, patch

import pytest
from temporalio.exceptions import ApplicationError

from simulate.models import (
    AgentVersion,
    CallExecution,
    HostedHarnessJob,
    HostedHarnessSecret,
    TestExecution,
)
from simulate.models.test_execution import CallTranscript
from simulate.selectors.run_resume import RESUMES
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    rerun_calls_in_run,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.phone_telephony import (
    PHONE_DESTINATION_NOT_ALLOWED,
    PLATFORM_TELEPHONY_PAUSED,
    PLATFORM_TELEPHONY_PAUSED_MESSAGE,
    needs_platform_telephony,
)
from simulate.temporal.activities import hosted_harness_gateway as activities
from simulate.temporal.types.hosted_harness_gateway import HostedHarnessGatewayInput
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.test_harness_agent_creation import (
    VALUES,
    _body,
    _job,
    _livekit,
    _phone,
    _post,
    _vapi,
)
from simulate.tests.test_harness_agent_creation import (
    client as client,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_creation import (
    versioning_on as versioning_on,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_agent_runs import _a2, _cached, _change, _pair
from simulate.tests.test_harness_agent_versions import (
    scheduled as scheduled,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_versioning_picks import _post_run, _ready
from simulate.tests.test_rerun_calls_in_run import _rerun
from simulate.tests.test_rerun_calls_in_run import (
    calls as calls,  # noqa: F401 - fixture
)
from simulate.tests.test_rerun_calls_in_run import (
    finished_run as finished_run,  # noqa: F401 - fixture
)
from simulate.tests.test_rerun_calls_in_run import (
    workflow as workflow,  # noqa: F401 - fixture
)
from simulate.tests.test_run_resume import _resume
from simulate.tests.test_run_resume import (
    interrupted_run as interrupted_run,  # noqa: F401 - fixture
)
from simulate.views.run_test import _latest_repository_harness_execution

pytestmark = pytest.mark.django_db

ENDPOINT = "https://platform.example.com"
GATEWAY = "simulate.services.hosted_harness_gateway.HostedHarnessGateway"
START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"
# The run's own usage gate, stubbed as creation's gates stub theirs.
CALL_USAGE = "simulate.services.harness_usage.require_harness_call_usage"
# The first step of a launch after the pause check.
FIRST_STEP = "simulate.services.harness_versioning.validation.certify_only"
# The run-test execute endpoint's gates before a saved rerun, stubbed open.
VOICE_GATE = "simulate.views.run_test._voice_sim_gate_response"
SCENARIO_GATE = "simulate.views.run_test.check_scenarios_incomplete"
# Never resolved: the pause reads credential names only.
VAPI_REF = {
    "manager": "platform-vault",
    "key": "VAPI_API_KEY",
    "version": "1",
    "purpose": "target_provider",
}

# A customer's own LiveKit project: never the platform's, so never paused.
LIVEKIT_CONFIG = {"agent_name": "lk-agent", "livekit_url": "wss://lk.example.test"}


@pytest.fixture
def paused(settings):
    settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True


def _retell(connector="retell"):
    return _body(
        connector,
        mode="connect_only",
        config={"agent_id": "agent-1"},
        values={"RETELL_API_KEY": "val-retell-1"},
        source=None,
    )


def _refused(response):
    assert response.status_code == 503, response.content
    assert response.json()["error"] == PLATFORM_TELEPHONY_PAUSED
    assert response.json()["message"] == PLATFORM_TELEPHONY_PAUSED_MESSAGE


@pytest.mark.parametrize(
    "connector, config, expected",
    [
        ("phone", {"phone_number": "+14155550100"}, True),
        ("vapi", {"assistant_id": "asst-1"}, True),
        ("vapi", {"phone_number": "+14155550100"}, True),
        ("retell", {"agent_id": "agent-1"}, True),
        ("retell_chat", {"agent_id": "agent-1"}, False),
        ("livekit", {"agent_name": "lk-agent"}, False),
        ("auto", {}, False),
        ("hosted_agent", {}, False),
        ("mcp_client", {}, False),
    ],
)
def test_which_jobs_need_platform_telephony(connector, config, expected):
    payload = {
        "agent": {"connector": connector, "mode": "connect_only", "config": config}
    }

    assert needs_platform_telephony(payload) is expected
    assert needs_platform_telephony(payload, connector) is expected


class TestCreate:
    def test_off_by_default_a_vapi_environment_is_created(
        self, client, workspace, gates, settings
    ):
        assert settings.HARNESS_PLATFORM_TELEPHONY_PAUSED is False

        job = _job(_post(client, workspace, _vapi()))

        assert job.payload["agent"]["connector"] == "vapi"

    @pytest.mark.usefixtures("paused")
    @pytest.mark.parametrize(
        "body",
        [_vapi, _retell, _phone, partial(_vapi, phone_number="+14155550100")],
        ids=["vapi", "retell", "phone", "vapi_number"],
    )
    def test_while_paused_a_voice_provider_or_phone_creation_is_refused(
        self, client, workspace, gates, body
    ):
        before = HostedHarnessJob.no_workspace_objects.count()

        _refused(_post(client, workspace, body()))

        assert HostedHarnessJob.no_workspace_objects.count() == before
        gates.start.assert_not_called()

    @pytest.mark.usefixtures("paused")
    @pytest.mark.parametrize(
        "body",
        [partial(_retell, "retell_chat"), partial(_body, values=VALUES), _livekit],
        ids=["retell_chat", "auto", "livekit"],
    )
    def test_while_paused_chat_auto_and_livekit_creations_still_succeed(
        self, client, workspace, gates, body
    ):
        _job(_post(client, workspace, body()))


def _environment(organization, connector, refs=None, config=None):
    payload = hosted_job_payload()
    payload["agent"]["connector"] = connector
    if config is not None:
        payload["agent"]["config"] = dict(config)
    payload["agent"]["secret_refs"] = dict(refs or {})
    job, _ = create_hosted_job(organization, payload, idempotency_key=uuid.uuid4().hex)
    return job


def _gateway():
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = Mock()
    return gateway


class _Reached(Exception):
    """The launch got past the pause to its first step."""


class TestLaunch:
    @pytest.mark.parametrize("connector, refs", [("vapi", None)], ids=["vapi"])
    def test_while_paused_a_vapi_environment_launch_is_refused(
        self, organization, settings, connector, refs
    ):
        job = _environment(organization, connector, refs)
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
        gateway = _gateway()

        with (
            patch(FIRST_STEP, side_effect=_Reached),
            pytest.raises(HostedHarnessError) as refused,
        ):
            gateway.launch(job, endpoint_base_url=ENDPOINT)

        assert refused.value.code == PLATFORM_TELEPHONY_PAUSED
        assert refused.value.message == PLATFORM_TELEPHONY_PAUSED_MESSAGE
        assert refused.value.status_code == 503
        assert refused.value.retryable is False
        assert not gateway.client.mock_calls
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED
        assert not job.attempts.exists()

    @pytest.mark.parametrize(
        "connector, config, pause",
        [
            ("retell_chat", None, True),
            ("livekit", LIVEKIT_CONFIG, True),
            ("vapi", None, False),
        ],
        ids=["chat_paused", "livekit_paused", "vapi_not_paused"],
    )
    def test_a_chat_or_livekit_launch_while_paused_or_a_vapi_one_while_not_goes_on(
        self, organization, settings, connector, config, pause
    ):
        job = _environment(organization, connector, config=config)
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = pause

        with patch(FIRST_STEP, side_effect=_Reached), pytest.raises(_Reached):
            _gateway().launch(job, endpoint_base_url=ENDPOINT)

    def test_an_auto_launch_with_a_vapi_key_name_is_not_paused(
        self, organization, settings
    ):
        # Only the stored connector counts: a key named like Vapi's never makes an
        # ``auto`` job a Vapi one, so the pause leaves it to the launch's own checks.
        job = _environment(organization, "auto", {"VAPI_API_KEY": VAPI_REF})
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with patch(FIRST_STEP, side_effect=_Reached), pytest.raises(_Reached):
            _gateway().launch(job, endpoint_base_url=ENDPOINT)

    @pytest.mark.parametrize(
        "connector, config",
        [
            ("phone", {"phone_number": "+18765551234"}),
            ("vapi", {"assistant_id": "asst-1", "phone_number": "+447911123456"}),
        ],
        ids=["phone_blocked_range", "vapi_unsupported_country"],
    )
    def test_launch_rechecks_saved_phone_destination(
        self, organization, settings, connector, config
    ):
        settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
        settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1876", "+1900"]
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = False

        job = _environment(organization, connector, config=config)
        # Ensure mode is connect_only for vapi connect-only phone targets.
        payload = dict(job.payload)
        payload["agent"] = {**payload["agent"], "mode": "connect_only"}
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(payload=payload)
        job.refresh_from_db()

        gateway = _gateway()
        with (
            patch(FIRST_STEP, side_effect=_Reached),
            pytest.raises(HostedHarnessError) as refused,
        ):
            gateway.launch(job, endpoint_base_url=ENDPOINT)

        assert refused.value.code == PHONE_DESTINATION_NOT_ALLOWED
        assert refused.value.status_code == 422
        assert refused.value.retryable is False
        assert not gateway.client.mock_calls
        assert not job.attempts.exists()

        # Also refused non-retryably with no attempt/sandbox when pause is on.
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
        gateway_paused = _gateway()
        with (
            patch(FIRST_STEP, side_effect=_Reached),
            pytest.raises(HostedHarnessError) as paused_refused,
        ):
            gateway_paused.launch(job, endpoint_base_url=ENDPOINT)
        assert paused_refused.value.code == PHONE_DESTINATION_NOT_ALLOWED
        assert paused_refused.value.status_code == 422
        assert paused_refused.value.retryable is False
        assert not gateway_paused.client.mock_calls
        assert not job.attempts.exists()

        # Control: a saved phone job with an allowed number still reaches FIRST_STEP.
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = False
        allowed_job = _environment(
            organization,
            "phone",
            config={"phone_number": "+14155550100"},
        )
        with patch(FIRST_STEP, side_effect=_Reached), pytest.raises(_Reached):
            _gateway().launch(allowed_job, endpoint_base_url=ENDPOINT)


# The activities query on their own connection, which sees only committed rows.
@pytest.mark.django_db(transaction=True)
def test_a_paused_launch_ends_without_a_retry(organization, settings):
    job = _environment(organization, "vapi")
    settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
    gateway = _gateway()
    launch = HostedHarnessGatewayInput(
        job_id=str(job.id),
        endpoint_base_url=ENDPOINT,
        max_infrastructure_attempts=2,
        initial_backoff_seconds=1,
        max_backoff_seconds=2,
    )

    with patch(GATEWAY, lambda: gateway), pytest.raises(ApplicationError) as raised:
        asyncio.run(activities.launch_hosted_harness_job(launch))

    assert raised.value.non_retryable is True
    assert raised.value.type == PLATFORM_TELEPHONY_PAUSED
    assert raised.value.details == (
        {
            "code": PLATFORM_TELEPHONY_PAUSED,
            "message": PLATFORM_TELEPHONY_PAUSED_MESSAGE,
            "domain": "infrastructure",
            "retryable": False,
        },
    )
    assert not gateway.client.mock_calls
    assert not job.attempts.exists()


def _as_vapi(run):
    """Point a finished Run and its environment at a Vapi agent, whose calls would use
    the platform LiveKit project."""
    environment = HostedHarnessJob.no_workspace_objects.get(id=run.environment_id)
    for job in (run, environment):
        payload = dict(job.payload)
        payload["agent"] = {**payload["agent"], "connector": "vapi"}
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(payload=payload)
    run.refresh_from_db()
    return run


def _transcribe(run):
    for call in CallExecution.no_workspace_objects.filter(
        test_execution_id=run.test_execution_id
    ):
        CallTranscript.objects.create(
            call_execution=call, speaker_role="user", content=f"said in {call.id}"
        )


def _snapshot(run):
    """A Run's job, execution, call rows and transcripts."""
    job = HostedHarnessJob.no_workspace_objects.get(id=run.id)
    execution = TestExecution.no_workspace_objects.get(id=run.test_execution_id)
    rows = CallExecution.no_workspace_objects.filter(
        test_execution_id=run.test_execution_id
    ).order_by("id")
    return {
        "job": (job.state, job.current_stage, job.failure, job.payload),
        "run": (execution.status, execution.execution_metadata),
        "calls": list(rows.values_list("id", "status", "call_metadata")),
        "transcripts": list(
            CallTranscript.objects.filter(call_execution__in=rows)
            .order_by("id")
            .values_list("id", "call_execution_id", "content")
        ),
    }


def _counts():
    """The rows a run or rerun writes; a refused one adds none."""
    scoped = (HostedHarnessJob, TestExecution, CallExecution, AgentVersion)
    return (
        [model.no_workspace_objects.count() for model in scoped],
        HostedHarnessSecret.objects.count(),
    )


class TestRerunAndResume:
    def test_while_paused_a_selected_call_rerun_of_a_vapi_run_is_refused(
        self, auth_client, finished_run, calls, workflow, settings
    ):
        run = _as_vapi(finished_run)
        _transcribe(run)
        before = _snapshot(run)
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
        chosen, _ = calls
        running, start = workflow

        _refused(_rerun(auth_client, run, chosen))

        after = _snapshot(run)
        assert after == before
        assert after["job"][0] == HostedHarnessJob.State.COMPLETED
        assert after["run"][0] == TestExecution.ExecutionStatus.COMPLETED
        assert len(after["transcripts"]) == 2
        running.assert_not_called()
        start.assert_not_called()

    def test_while_paused_a_resume_of_a_vapi_run_is_refused(
        self, auth_client, interrupted_run, workflow, settings
    ):
        run = _as_vapi(interrupted_run)
        _transcribe(run)
        before = _snapshot(run)
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
        running, start = workflow

        _refused(_resume(auth_client, run))

        after = _snapshot(run)
        assert after == before
        assert after["job"][0] == HostedHarnessJob.State.FAILED
        assert after["run"][0] == TestExecution.ExecutionStatus.FAILED
        assert RESUMES not in (after["run"][1] or {})
        running.assert_not_called()
        start.assert_not_called()

    def test_with_the_pause_off_a_selected_call_rerun_goes_past_the_check(
        self, finished_run, calls, workflow, settings
    ):
        run = _as_vapi(finished_run)
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = False
        chosen, _ = calls
        running, start = workflow
        running.side_effect = _Reached

        with pytest.raises(HostedHarnessError) as stopped:
            rerun_calls_in_run(run.test_execution, [chosen.id])

        # The first step after the check asks whether the last workflow still runs.
        assert isinstance(stopped.value.__cause__, _Reached)
        running.assert_called_once_with(str(run.id))
        start.assert_not_called()


class TestRunAndSavedRerun:
    def test_while_paused_a_run_of_a_vapi_environment_is_refused(
        self, auth_client, finished_run, settings
    ):
        run = _as_vapi(finished_run)
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with patch(CALL_USAGE), patch(START) as start:
            response = auth_client.post(
                f"/simulate/api/harness-environments/{run.environment_id}/run/",
                {"scenario_ids": ["scenario-a"], "trials": 1},
                format="json",
                HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            )

        _refused(response)
        assert _counts() == before
        start.assert_not_called()

    def test_while_paused_a_saved_rerun_with_new_values_is_refused(
        self, finished_run, settings
    ):
        run = _as_vapi(finished_run)
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with patch(START) as start, pytest.raises(HostedHarnessError) as refused:
            HostedHarnessProvider().rerun_saved(
                str(run.id),
                organization=run.organization,
                workspace=run.workspace,
                environment_values={"VAPI_API_KEY": "val-vapi-2"},
            )

        assert refused.value.code == PLATFORM_TELEPHONY_PAUSED
        assert refused.value.message == PLATFORM_TELEPHONY_PAUSED_MESSAGE
        assert refused.value.status_code == 503
        assert _counts() == before
        start.assert_not_called()

    def test_while_paused_a_saved_rerun_from_the_run_page_is_refused(
        self, auth_client, finished_run, workflow, settings
    ):
        run = _as_vapi(finished_run)
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
        _, start = workflow

        response = auth_client.post(
            f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        _refused(response)
        assert _counts() == before
        start.assert_not_called()

    def test_while_paused_a_run_test_execute_of_a_vapi_run_is_refused(
        self, auth_client, finished_run, workflow, settings
    ):
        run = _as_vapi(finished_run)
        # The execution the endpoint reruns; its whole saved suite is sent.
        execution = _latest_repository_harness_execution(run.run_test)
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
        _, start = workflow

        with (
            patch(VOICE_GATE, return_value=None),
            patch(SCENARIO_GATE, return_value=None),
        ):
            response = auth_client.post(
                f"/simulate/run-tests/{run.run_test_id}/execute/",
                {"scenario_ids": [str(value) for value in execution.scenario_ids]},
                format="json",
            )

        _refused(response)
        assert _counts() == before
        start.assert_not_called()

    def test_while_paused_a_bulk_rerun_of_a_vapi_run_is_refused(
        self, auth_client, finished_run, workflow, settings
    ):
        run = _as_vapi(finished_run)
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
        _, start = workflow

        response = auth_client.post(
            f"/simulate/run-tests/{run.run_test_id}/rerun-test-executions/",
            {"rerun_type": "call_and_eval", "select_all": True},
            format="json",
        )

        _refused(response)
        assert _counts() == before
        start.assert_not_called()


def _with_connector(job, connector):
    payload = copy.deepcopy(job.payload)
    payload["agent"]["connector"] = connector
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(payload=payload)
    job.refresh_from_db()


def _picked(user, workspace, storage, key, connector):
    """An environment and A2, a version with its own credential set that runs
    ``connector``, its bundle ready; the environment's own agent is unchanged."""
    environment = _cached(user, workspace, key, storage)
    version = _a2(environment)
    _change(version, connector=connector)
    _ready(environment, version.id, *_pair(environment))
    return environment, version


def _pick(version):
    return {
        "scenario_ids": [_key(NAMES[0])],
        "trials": 1,
        "agent_version_id": str(version.id),
    }


class TestPickedVersion:
    """A Run is judged on the agent it carries: a picked version with its own
    credential set replaces the environment's."""

    @pytest.fixture(autouse=True)
    def certify_off(self, settings):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
        settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"

    def test_while_paused_a_picked_vapi_version_of_an_auto_environment_is_refused(
        self, auth_client, user, workspace, storage, scheduled, settings
    ):
        environment, version = _picked(user, workspace, storage, "tp-vapi", "vapi")
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with patch(CALL_USAGE):
            response = _post_run(auth_client, environment, _pick(version))

        _refused(response)
        assert _counts() == before

    def test_while_paused_a_picked_livekit_version_of_a_vapi_environment_runs(
        self, auth_client, user, workspace, storage, scheduled, settings
    ):
        environment, version = _picked(
            user, workspace, storage, "tp-livekit", "livekit"
        )
        _with_connector(environment, "vapi")
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with patch(CALL_USAGE):
            response = _post_run(auth_client, environment, _pick(version))

        assert response.status_code == 202, response.content
        run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["job_id"])
        assert run.agent_version_id == version.id
        assert run.payload["agent"]["connector"] == "livekit"
