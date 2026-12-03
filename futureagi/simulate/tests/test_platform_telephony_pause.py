"""The platform telephony pause: while it is on, hosted jobs that would call over the
platform LiveKit project are refused at creation and at launch; others run as before."""

import asyncio
import uuid
from functools import partial
from unittest.mock import Mock, patch

import pytest
from temporalio.exceptions import ApplicationError

from simulate.models import HostedHarnessJob
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.phone_telephony import (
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

pytestmark = pytest.mark.django_db

ENDPOINT = "https://platform.example.com"
GATEWAY = "simulate.services.hosted_harness_gateway.HostedHarnessGateway"
# The first step of a launch after the pause check.
FIRST_STEP = "simulate.services.harness_versioning.validation.certify_only"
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
    # `auto` with a Vapi key name resolves to Vapi, as the gateway's egress policy does.
    @pytest.mark.parametrize(
        "connector, refs",
        [("vapi", None), ("auto", {"VAPI_API_KEY": VAPI_REF})],
        ids=["vapi", "auto_with_vapi_key"],
    )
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
