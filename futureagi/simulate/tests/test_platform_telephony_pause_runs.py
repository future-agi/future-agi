"""The platform telephony pause refuses in every path that makes a Run, before any row
is written: ``create_selected_harness_run`` itself, so each caller of it, and a stopped
build's retry. A launch keeps refusing validation jobs too."""

from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessJob
from simulate.services.harness_build_retry import retry_failed_build
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    create_selected_harness_run,
)
from simulate.services.phone_telephony import (
    PLATFORM_TELEPHONY_PAUSED,
    PLATFORM_TELEPHONY_PAUSED_MESSAGE,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.test_platform_telephony_pause import (
    ENDPOINT,
    FIRST_STEP,
    START,
    _as_vapi,
    _counts,
    _environment,
    _gateway,
    _Reached,
    _with_connector,
)
from simulate.tests.test_rerun_calls_in_run import (
    finished_run as finished_run,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.django_db

AUTHORING = "simulate.services.harness_usage.require_harness_authoring"


def _create(environment, key):
    return create_selected_harness_run(
        environment,
        scenario_keys=["scenario-a"],
        trials=1,
        idempotency_key=key,
    )


def _refused(error):
    assert error.value.code == PLATFORM_TELEPHONY_PAUSED
    assert error.value.message == PLATFORM_TELEPHONY_PAUSED_MESSAGE
    assert error.value.status_code == 503


class TestCreateSelectedRun:
    def test_while_paused_a_vapi_environment_run_is_refused_and_writes_nothing(
        self, finished_run, settings
    ):
        environment = HostedHarnessJob.no_workspace_objects.get(
            id=_as_vapi(finished_run).environment_id
        )
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with pytest.raises(HostedHarnessError) as refused:
            _create(environment, "paused-new")

        _refused(refused)
        assert _counts() == before

    def test_while_paused_a_repeated_request_is_refused_before_its_replay(
        self, finished_run, settings
    ):
        environment = HostedHarnessJob.no_workspace_objects.get(
            id=_as_vapi(finished_run).environment_id
        )
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        # The key the fixture's own run was made with.
        with pytest.raises(HostedHarnessError) as refused:
            create_selected_harness_run(
                environment,
                scenario_keys=["scenario-a", "scenario-b"],
                trials=1,
                idempotency_key="run",
            )

        _refused(refused)
        assert _counts() == before

    def test_while_paused_a_chat_environment_run_is_still_made(
        self, finished_run, settings
    ):
        environment = HostedHarnessJob.no_workspace_objects.get(
            id=finished_run.environment_id
        )
        _with_connector(environment, "retell_chat")
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        run, created = _create(environment, "paused-chat")

        assert created
        assert run.environment_id == environment.id

    def test_with_the_pause_off_a_vapi_environment_run_is_made(
        self, finished_run, settings
    ):
        environment = HostedHarnessJob.no_workspace_objects.get(
            id=_as_vapi(finished_run).environment_id
        )
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = False

        _, created = _create(environment, "unpaused-vapi")

        assert created


class TestRetryFailedBuild:
    def test_while_paused_a_stopped_vapi_build_is_not_queued_again(
        self, user, settings
    ):
        payload = hosted_job_payload()
        payload["agent"]["connector"] = "vapi"
        job, _ = create_hosted_job(
            user.organization,
            payload,
            idempotency_key="paused-build",
            state=HostedHarnessJob.State.FAILED,
        )
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with (
            patch(AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=ENDPOINT)

        _refused(refused)
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED


class TestValidationLaunch:
    @pytest.mark.parametrize(
        "metadata",
        [
            {"certify_only": True},
            {"certify_only": True, "scenario_proving": "only"},
            {"certify_only": True, "agent_reading": "only"},
        ],
        ids=["certify", "prove", "read"],
    )
    def test_while_paused_a_vapi_validation_launch_is_refused(
        self, organization, settings, metadata
    ):
        job = _environment(organization, "vapi")
        stored = job.payload.get("metadata") or {}
        payload = {**job.payload, "metadata": {**stored, **metadata}}
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(payload=payload)
        job.refresh_from_db()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with (
            patch(FIRST_STEP, side_effect=_Reached),
            pytest.raises(HostedHarnessError) as refused,
        ):
            _gateway().launch(job, endpoint_base_url=ENDPOINT)

        _refused(refused)
