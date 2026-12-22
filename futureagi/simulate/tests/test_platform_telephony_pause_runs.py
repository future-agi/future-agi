"""The platform telephony pause refuses in every path that makes a Run, before any row
is written: ``create_selected_harness_run`` itself, so each caller of it, and a stopped
build's retry. A launch keeps refusing validation jobs too."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import HostedHarnessJob
from simulate.services.evidence_reproduce import _launch_reproduce_chunks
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
    CALL_USAGE,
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

    def test_while_paused_a_same_key_chat_retry_replays_without_pin_resolution(
        self, auth_client, finished_run, settings
    ):
        environment = HostedHarnessJob.no_workspace_objects.get(
            id=finished_run.environment_id
        )
        _with_connector(environment, "retell_chat")
        _with_connector(finished_run, "retell_chat")
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = False
        settings.HARNESS_PUBLIC_BASE_URL = ENDPOINT

        first, created = _create(environment, "paused-chat-replay")
        assert created

        pin_error = HostedHarnessError(
            "version_not_pickable",
            "Versions can't be picked for this environment",
            status_code=422,
        )
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        with patch(
            "simulate.services.hosted_harness.resolve_run_pins",
            side_effect=pin_error,
        ) as resolve_pins:
            replayed, replay_created = _create(environment, "paused-chat-replay")

        assert not replay_created
        assert replayed.id == first.id
        resolve_pins.assert_not_called()

        with (
            patch(CALL_USAGE),
            patch(START),
            patch(
                "simulate.services.hosted_harness.resolve_run_pins",
                side_effect=pin_error,
            ) as resolve_pins_api,
        ):
            response = auth_client.post(
                f"/simulate/api/harness-environments/{environment.id}/run/",
                {"scenario_ids": ["scenario-a"], "trials": 1},
                format="json",
                HTTP_IDEMPOTENCY_KEY="paused-chat-replay",
            )

        assert response.status_code == 202, response.content
        assert response.json()["job_id"] == str(first.id)
        resolve_pins_api.assert_not_called()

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


class TestEvidenceReproduce:
    def test_while_paused_reproduce_refuses_before_writing_private_versions(
        self, finished_run, settings
    ):
        environment = HostedHarnessJob.no_workspace_objects.get(
            id=_as_vapi(finished_run).environment_id
        )
        before = _counts()
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True

        evidence_import = SimpleNamespace(
            id=uuid.uuid4(),
            environment=environment,
            reproduce_trials=1,
        )
        case = SimpleNamespace(
            id=uuid.uuid4(),
            scenario_key="scenario-a",
            reproduction=None,
        )
        usage = MagicMock()
        build_private = MagicMock()
        create_run = MagicMock()

        with (
            patch(
                "simulate.services.evidence_reproduce.require_harness_call_usage",
                usage,
            ),
            patch(
                "simulate.services.evidence_reproduce._build_private_versions",
                build_private,
            ),
            patch(
                "simulate.services.evidence_reproduce.create_selected_harness_run",
                create_run,
            ),
        ):
            active = _launch_reproduce_chunks(evidence_import, [case])

        assert active is False
        usage.assert_not_called()
        build_private.assert_not_called()
        create_run.assert_not_called()
        assert _counts() == before
