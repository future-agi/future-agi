import io
import json as jsonlib
import socket
import threading
import time
from unittest.mock import Mock, patch

import jwt
import pytest
import requests
import urllib3
from google.protobuf import json_format
from structlog.testing import capture_logs

from simulate.services.agent_version_steps import check_failure
from simulate.services.harness_agent_versions import _report, rejected_value_names
from simulate.services.harness_credential_probes import (
    LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS,
    LIVEKIT_CHECK_FAILED_MESSAGE,
    LIVEKIT_KEYS_REJECTED_MESSAGE,
    LIVEKIT_MAX_RESPONSE_BYTES,
    LIVEKIT_PROBE_BUDGET_SECONDS,
    LIVEKIT_URL_REFUSED_MESSAGE,
    PROVIDER_PROBES,
    ProbeResult,
    _cloud_phone_numbers,
    _livekit_call,
    _phone_routing_verdict,
    probe,
    probe_all,
    probe_livekit_phone_routing,
    probe_provider_target,
)
from simulate.services.harness_provider import (
    _preflight_checks,
    _preflight_credential_probe,
)
from tfc.utils.ssrf_guard import HostNotResolved, SsrfResponse

FETCH = "simulate.services.harness_credential_probes.safe_fetch"


@pytest.fixture(autouse=True)
def public_hosts():
    with patch(
        "simulate.services.harness_credential_probes.assert_url_host_public"
    ) as guard:
        yield guard


def _body(content):
    return urllib3.HTTPResponse(body=io.BytesIO(content), preload_content=False)


def _answer(response, payload):
    response.raw = _body(
        jsonlib.dumps(payload).encode() if payload is not None else b""
    )
    return response


def _fetching(post):
    """Adapt a stand-in LiveKit server's replies to the probe's fetch interface."""

    def fetch(url, *, method, headers, body, timeout, **kwargs):
        assert method == "POST"
        response = post(url, headers, jsonlib.loads(body), timeout, **kwargs)
        content = response.raw.read() if 200 <= response.status_code < 300 else b""
        return SsrfResponse(response.status_code, {}, content, url)

    return fetch


LIVEKIT_VALUES = {
    "LIVEKIT_URL": "wss://demo.livekit.cloud",
    "LIVEKIT_API_KEY": "APIdemo",
    "LIVEKIT_API_SECRET": "s" * 32,
}


@patch("simulate.services.harness_credential_probes.requests.get")
def test_retell_target_probe_reports_unknown_agent_id(get):
    get.return_value = Mock(status_code=404)

    result = probe_provider_target(
        "retell", "not-a-real-agent", {"RETELL_API_KEY": "valid-key"}
    )

    assert result is not None
    assert result.ok is False
    assert result.provider == "retell_target"
    assert result.message == (
        "Retell voice agent ID was not found or is not accessible with RETELL_API_KEY"
    )
    assert get.call_args.args[0].endswith("/get-agent/not-a-real-agent")


@patch("simulate.services.harness_credential_probes.requests.get")
def test_retell_chat_target_probe_uses_chat_agent_endpoint(get):
    get.return_value = Mock(status_code=200)

    result = probe_provider_target(
        "retell_chat", "chat-agent", {"RETELL_API_KEY": "valid-key"}
    )

    assert result is not None and result.ok is True
    assert get.call_args.args[0].endswith("/get-chat-agent/chat-agent")


@patch("simulate.services.harness_credential_probes.requests.get")
def test_vapi_target_probe_reports_unknown_assistant_id(get):
    get.return_value = Mock(status_code=404)

    result = probe_provider_target(
        "vapi", "missing/assistant", {"VAPI_API_KEY": "valid-key"}
    )

    assert result is not None and result.ok is False
    assert "Vapi assistant ID was not found" in result.message
    assert get.call_args.args[0].endswith("/assistant/missing%2Fassistant")


def test_target_probe_waits_for_the_dedicated_provider_key():
    assert probe_provider_target("retell", "agent", {}) is None


TARGET_IDENTITY = "agent-AJ_target"
UNRELATED_AGENT = {"identity": "agent-default-worker", "kind": "AGENT"}


def _dispatch_listing(identities, camel=False):
    dispatches, identity = (
        ("agentDispatches", "participantIdentity")
        if camel
        else ("agent_dispatches", "participant_identity")
    )
    return {
        dispatches: [
            {
                "id": "AD_1",
                "state": {
                    "jobs": [
                        {"id": f"AJ_{index}", "state": {identity: value}}
                        for index, value in enumerate(identities)
                    ]
                },
            }
        ]
    }


def _livekit_server(
    jobs=(), participants=(), status=200, error=None, dispatch_id="AD_1", camel=False
):
    calls = []
    job_polls = iter(jobs)
    participant_polls = iter(participants)

    def post(url, headers, json, timeout, **kwargs):
        method = url.rsplit("/", 1)[-1]
        calls.append((method, json))
        if error is not None:
            raise error
        response = Mock(status_code=status, content=b"{}")
        if status >= 400:
            response.raise_for_status.side_effect = requests.HTTPError(
                response=response
            )
            return response
        response.raise_for_status.return_value = None
        responses = {
            "CreateDispatch": lambda: {"id": dispatch_id} if dispatch_id else {},
            "ListDispatch": lambda: _dispatch_listing(next(job_polls, []), camel),
            "ListParticipants": lambda: {"participants": next(participant_polls, [])},
        }
        return _answer(response, responses.get(method, dict)())

    return post, calls


@pytest.mark.parametrize("camel", [False, True])
@patch("simulate.services.harness_credential_probes.time.sleep")
def test_livekit_target_probe_passes_once_the_dispatched_agent_joins(sleep, camel):
    post, calls = _livekit_server(
        jobs=[[], [TARGET_IDENTITY]],
        participants=[[UNRELATED_AGENT, {"identity": TARGET_IDENTITY}]],
        camel=camel,
    )

    with patch(FETCH, _fetching(post)):
        result = probe_provider_target("livekit", " returns-agent ", LIVEKIT_VALUES)

    assert result is not None and result.ok is True
    assert result.provider == "livekit_target"
    assert result.target_name == "returns-agent"
    assert result.message == "LiveKit agent 'returns-agent' joined a test room"
    methods = [method for method, _ in calls]
    assert methods == [
        "CreateRoom",
        "CreateDispatch",
        "ListDispatch",
        "ListDispatch",
        "ListParticipants",
        "DeleteRoom",
    ]
    room = calls[0][1]["name"]
    assert calls[0][1]["empty_timeout"] > LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS
    assert calls[1][1] == {"agent_name": "returns-agent", "room": room}
    assert calls[2][1] == {"dispatch_id": "AD_1", "room": room}
    assert calls[-1][1] == {"room": room}


PAST_THE_JOIN_DEADLINE = [0.0, 0.0, LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS + 1.0]


def _probe_until_deadline(post, ticks):
    with (
        patch(FETCH, _fetching(post)),
        patch("simulate.services.harness_credential_probes.time.sleep"),
        patch(
            "simulate.services.harness_credential_probes.time.monotonic",
            side_effect=ticks,
        ),
    ):
        return probe_provider_target("livekit", "typo-agent", LIVEKIT_VALUES)


def test_livekit_target_probe_ignores_an_unrelated_agent_while_unassigned():
    post, calls = _livekit_server(participants=[[UNRELATED_AGENT]])

    result = _probe_until_deadline(post, PAST_THE_JOIN_DEADLINE)

    assert result is not None and result.ok is False
    assert "ListParticipants" not in [method for method, _ in calls]


def test_livekit_target_probe_waits_for_the_assigned_identity_to_join():
    post, calls = _livekit_server(
        jobs=[[TARGET_IDENTITY]], participants=[[UNRELATED_AGENT]]
    )

    result = _probe_until_deadline(post, PAST_THE_JOIN_DEADLINE)

    assert result is not None and result.ok is False
    assert [method for method, _ in calls].count("ListParticipants") == 1


def test_livekit_target_probe_fails_without_a_dispatch_id():
    post, calls = _livekit_server(dispatch_id="")

    with patch(FETCH, _fetching(post)):
        result = probe_provider_target("livekit", "returns-agent", LIVEKIT_VALUES)

    assert result is not None and result.ok is False
    assert [method for method, _ in calls] == [
        "CreateRoom",
        "CreateDispatch",
        "DeleteRoom",
    ]


def test_livekit_target_probe_fails_when_no_agent_joins_in_time():
    post, calls = _livekit_server()

    with (
        patch(FETCH, _fetching(post)),
        patch("simulate.services.harness_credential_probes.time.sleep"),
        patch(
            "simulate.services.harness_credential_probes.time.monotonic",
            side_effect=[
                0.0,
                0.0,
                LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS / 2,
                LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS,
            ],
        ),
    ):
        result = probe_provider_target("livekit", "returns-agent", LIVEKIT_VALUES)

    assert result is not None and result.ok is False
    assert result.target_name == ""
    assert result.message == (
        "No agent named 'returns-agent' joined a test room within "
        f"{LIVEKIT_AGENT_JOIN_TIMEOUT_SECONDS}s; check the agent name and that "
        "the agent is running on this LiveKit project, or try again if it just "
        "started"
    )
    assert result.retryable is True
    assert [method for method, _ in calls].count("ListDispatch") == 2
    assert calls[-1][0] == "DeleteRoom"


@pytest.mark.parametrize("status", [401, 403])
def test_livekit_target_probe_reports_rejected_credentials(status):
    post, calls = _livekit_server(status=status)

    with patch(FETCH, _fetching(post)):
        result = probe_provider_target("livekit", "returns-agent", LIVEKIT_VALUES)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_KEYS_REJECTED_MESSAGE
    assert result.retryable is False
    assert "retryable" not in result.as_dict()
    assert [method for method, _ in calls] == ["CreateRoom"]


def test_livekit_target_probe_reports_other_http_errors():
    post, _calls = _livekit_server(status=500)

    with patch(FETCH, _fetching(post)):
        result = probe_provider_target("livekit", "returns-agent", LIVEKIT_VALUES)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.reason_code == "provider_error"
    assert result.retryable is True


def test_livekit_target_probe_reports_an_unreachable_server():
    post, _calls = _livekit_server(error=ValueError("Cannot access URL: refused"))

    with patch(FETCH, _fetching(post)):
        result = probe_provider_target("livekit", "returns-agent", LIVEKIT_VALUES)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.as_dict()["retryable"] is True


@pytest.mark.parametrize(
    "error",
    [
        ValueError("Cannot access URL: cold connect"),
        HostNotResolved("Name or service not known"),
        ValueError("Cannot access URL: handshake"),
    ],
)
@patch(FETCH)
def test_livekit_credential_probe_reports_a_network_error_as_retryable(fetch, error):
    fetch.side_effect = error

    result = probe("livekit", LIVEKIT_VALUES)

    assert result.ok is False
    assert result.retryable is True
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.reason_code == "unreachable"
    assert "LIVEKIT_API_KEY" not in result.message


@pytest.mark.parametrize("status", [429, 500, 502, 503])
@patch(FETCH)
def test_livekit_credential_probe_reports_a_server_error_as_retryable(fetch, status):
    fetch.return_value = Mock(status_code=status)

    result = probe("livekit", LIVEKIT_VALUES)

    assert result.ok is False
    assert result.retryable is True
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.rejected is False
    assert result.reason_code == "provider_error"


@pytest.mark.parametrize("status", [302, 400, 404])
@patch(FETCH)
def test_livekit_credential_probe_reports_a_permanent_provider_error(fetch, status):
    fetch.return_value = Mock(status_code=status)

    result = probe("livekit", LIVEKIT_VALUES)

    assert result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.reason_code == "provider_error"
    assert not result.retryable and not result.rejected


def test_livekit_batch_deadline_reports_a_retryable_check_failure():
    release = threading.Event()

    def wait_for_release(provider: str, values: dict[str, str]) -> ProbeResult:
        release.wait(timeout=5)
        return ProbeResult(provider, "LiveKit", tuple(values), True, "ok")

    module = "simulate.services.harness_credential_probes"
    try:
        with (
            patch(f"{module}.probe", wait_for_release),
            patch(f"{module}.PROBE_ALL_BUDGET_SECONDS", 0),
        ):
            (result,) = probe_all(LIVEKIT_VALUES)
    finally:
        release.set()

    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.retryable and not result.ok and not result.rejected


@pytest.mark.parametrize("status", [401, 403])
@patch(FETCH)
def test_livekit_credential_probe_reports_rejected_keys_as_not_retryable(fetch, status):
    fetch.return_value = Mock(status_code=status)

    result = probe("livekit", LIVEKIT_VALUES)

    assert result.ok is False
    assert result.retryable is False
    assert result.message == LIVEKIT_KEYS_REJECTED_MESSAGE
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"


@patch("simulate.services.harness_credential_probes.time.sleep")
def test_livekit_target_probe_still_reports_the_join_when_cleanup_fails(sleep):
    post, calls = _livekit_server(
        jobs=[[TARGET_IDENTITY]], participants=[[{"identity": TARGET_IDENTITY}]]
    )

    def post_with_failing_delete(url, headers, json, timeout, **kwargs):
        if url.endswith("/DeleteRoom"):
            calls.append(("DeleteRoom", json))
            raise ValueError("Cannot access URL: gone")
        return post(url, headers, json, timeout, **kwargs)

    with patch(FETCH, _fetching(post_with_failing_delete)):
        result = probe_provider_target("livekit", "returns-agent", LIVEKIT_VALUES)

    assert result is not None and result.ok is True
    assert calls[-1][0] == "DeleteRoom"


@patch(
    "simulate.services.harness_credential_probes.load_extra",
    side_effect=ImportError("install the voice extra"),
)
@patch(FETCH)
def test_livekit_target_probe_reports_a_missing_voice_extra(fetch, _load_extra):
    result = probe_provider_target("livekit", "returns-agent", LIVEKIT_VALUES)

    assert result is not None and result.ok is False
    assert result.message == "Install the voice extra to check LiveKit."
    fetch.assert_not_called()


@pytest.mark.parametrize(
    "agent_name, values",
    [
        ("", LIVEKIT_VALUES),
        ("returns-agent", {**LIVEKIT_VALUES, "LIVEKIT_API_SECRET": ""}),
        ("returns-agent", {"LIVEKIT_URL": "wss://demo.livekit.cloud"}),
    ],
)
@patch(FETCH)
def test_livekit_target_probe_skips_without_a_name_or_full_credentials(
    fetch, agent_name, values
):
    assert probe_provider_target("livekit", agent_name, values) is None
    fetch.assert_not_called()


def _livekit_preflight_payload(mode="connect_only"):
    return {
        "source": {"kind": "provider"},
        "agent": {
            "connector": "livekit",
            "mode": mode,
            "config": {
                "agent_name": "returns-agent",
                "livekit_url": "wss://demo.livekit.cloud",
            },
        },
        "credential_values": {
            "LIVEKIT_API_KEY": "APIdemo",
            "LIVEKIT_API_SECRET": "s" * 32,
        },
    }


@patch("simulate.services.harness_credential_probes.probe_all", return_value=[])
@patch("simulate.services.harness_credential_probes.probe_livekit_agent")
def test_preflight_checks_the_hosted_livekit_agent_by_name(probe_agent, _probe_all):
    probe_agent.return_value = Mock(as_dict=lambda: {"provider": "livekit_target"})

    results = _preflight_credential_probe(_livekit_preflight_payload())

    assert results == [{"provider": "livekit_target"}]
    agent_name, values = probe_agent.call_args.args
    assert agent_name == "returns-agent"
    assert values == LIVEKIT_VALUES


@patch("simulate.services.harness_credential_probes.probe_all", return_value=[])
@patch("simulate.services.harness_credential_probes.probe_livekit_agent")
def test_preflight_does_not_dispatch_a_livekit_agent_built_from_source(
    probe_agent, _probe_all
):
    assert _preflight_credential_probe(_livekit_preflight_payload(mode=None)) == []
    probe_agent.assert_not_called()


GATEWAY_HOSTS = {
    "gateway.example.com": "93.184.215.14",
    "metadata.example.com": "169.254.169.254",
    "127.0.0.1": "127.0.0.1",
}


@pytest.fixture
def gateway_dns():
    def resolve(host, *_args, **_kwargs):
        if host not in GATEWAY_HOSTS:
            raise socket.gaierror(socket.EAI_NONAME, "no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (GATEWAY_HOSTS[host], 0))]

    with patch("agentcc.services.url_safety.socket.getaddrinfo", resolve):
        yield


@pytest.fixture
def provider_request():
    with patch("simulate.services.harness_credential_probes._request") as request:
        request.return_value = Mock(status_code=200)
        yield request


@pytest.mark.parametrize(
    ("provider", "values", "url"),
    [
        ("openai", {"OPENAI_API_KEY": "k"}, "https://api.openai.com/v1/models"),
        (
            "anthropic",
            {"ANTHROPIC_API_KEY": "k"},
            "https://api.anthropic.com/v1/models?limit=1",
        ),
        (
            "gemini",
            {"GEMINI_API_KEY": "k"},
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
        ),
    ],
)
def test_probe_without_a_base_calls_the_provider(
    provider_request, provider, values, url
):
    result = probe(provider, values)

    assert result.ok is True
    assert provider_request.call_args.args[1] == url


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("base_values", "url"),
    [
        (
            {"OPENAI_BASE_URL": "https://gateway.example.com/v1"},
            "https://gateway.example.com/v1/models",
        ),
        (
            {"OPENAI_BASE_URL": "https://gateway.example.com/v1/"},
            "https://gateway.example.com/v1/models",
        ),
        (
            {"OPENAI_API_BASE": "https://gateway.example.com/v1"},
            "https://gateway.example.com/v1/models",
        ),
        (
            {"OPENAI_API_BASE": "https://gateway.example.com/api/"},
            "https://gateway.example.com/api/models",
        ),
        (
            {"OPENAI_BASE_URL": "https://gateway.example.com/v1?tenant=x"},
            "https://gateway.example.com/v1/models?tenant=x",
        ),
        (
            {
                "OPENAI_BASE_URL": "https://gateway.example.com/v1",
                "OPENAI_API_BASE": "https://other.example.com",
            },
            "https://gateway.example.com/v1/models",
        ),
    ],
)
def test_openai_probe_honours_the_agent_base(provider_request, base_values, url):
    result = probe("openai", {"OPENAI_API_KEY": "gateway-key", **base_values})

    assert result.ok is True
    name = next(iter(base_values))
    assert result.message == f"OpenAI at {name} accepted OPENAI_API_KEY"
    assert provider_request.call_args.args[1] == url
    assert provider_request.call_args.kwargs["headers"] == {
        "Authorization": "Bearer gateway-key"
    }


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    "base",
    [
        "https://gateway.example.com",
        "https://gateway.example.com/",
        "https://gateway.example.com/v1/",
        "https://gateway.example.com?tenant=x",
    ],
)
def test_anthropic_probe_honours_the_agent_base(provider_request, base):
    result = probe(
        "anthropic", {"ANTHROPIC_API_KEY": "gateway-key", "ANTHROPIC_BASE_URL": base}
    )

    assert result.ok is True
    expected = "https://gateway.example.com/v1/models?limit=1"
    if "?" in base:
        expected = "https://gateway.example.com/v1/models?tenant=x&limit=1"
    assert provider_request.call_args.args[1] == expected
    assert provider_request.call_args.kwargs["headers"] == {
        "x-api-key": "gateway-key",
        "anthropic-version": "2023-06-01",
    }


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("base_values", "url"),
    [
        (
            {"GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com"},
            "https://gateway.example.com/v1beta/models?pageSize=1",
        ),
        (
            {"GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com/"},
            "https://gateway.example.com/v1beta/models?pageSize=1",
        ),
        (
            {"GEMINI_BASE_URL": "https://gateway.example.com"},
            "https://gateway.example.com/v1beta/models?pageSize=1",
        ),
        (
            {"GEMINI_BASE_URL": "https://gateway.example.com/"},
            "https://gateway.example.com/v1beta/models?pageSize=1",
        ),
        (
            {
                "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
                "GEMINI_BASE_URL": "https://other.example.com",
            },
            "https://gateway.example.com/v1beta/models?pageSize=1",
        ),
    ],
)
def test_gemini_probe_honours_the_agent_base(provider_request, base_values, url):
    result = probe("gemini", {"GEMINI_API_KEY": "gateway-key", **base_values})

    assert result.ok is True
    name = next(iter(base_values))
    assert result.message == f"Gemini at {name} accepted GEMINI_API_KEY"
    assert provider_request.call_args.args[1] == url
    assert provider_request.call_args.kwargs["headers"] == {
        "x-goog-api-key": "gateway-key"
    }


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_without_model_list_passes_via_generate_content(
    provider_request,
):
    from simulate.services.harness_credential_probes import (
        GEMINI_FALLBACK_MODEL,
        INVALID_PROBE_KEY,
    )

    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(
            status_code=400,
            json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
        ),
        Mock(status_code=401),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 3
    assert provider_request.call_args_list[1].args == (
        "POST",
        f"https://gateway.example.com/v1beta/models/{GEMINI_FALLBACK_MODEL}:generateContent",
    )
    assert (
        provider_request.call_args_list[2].kwargs["headers"]["x-goog-api-key"]
        == INVALID_PROBE_KEY
    )
    for call in provider_request.call_args_list:
        assert "googleapis.com" not in call.args[1]


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_fallback_prefers_configured_model(provider_request):
    provider_request.side_effect = [Mock(status_code=404), Mock(status_code=200)]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GOOGLE_GENAI_MODEL": "vertex_ai/gemini-2.5-pro",
        },
    )

    assert result.ok is True
    assert provider_request.call_args_list[1].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/gemini-2.5-pro:generateContent",
    )


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_retries_prefixed_configured_model_on_404(provider_request):
    from simulate.services.harness_credential_probes import INVALID_PROBE_KEY

    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        Mock(
            status_code=400,
            json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
        ),
        Mock(status_code=401),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GEMINI_MODEL": "vertex_ai/gemini-3.7-flash",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 4
    assert provider_request.call_args_list[1].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/gemini-3.7-flash:generateContent",
    )
    assert provider_request.call_args_list[2].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/vertex_ai/gemini-3.7-flash:generateContent",
    )
    assert provider_request.call_args_list[3].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/vertex_ai/gemini-3.7-flash:generateContent",
    )
    assert (
        provider_request.call_args_list[3].kwargs["headers"]["x-goog-api-key"]
        == INVALID_PROBE_KEY
    )


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_passes_on_404_when_invalid_key_control_is_rejected(
    provider_request,
):
    from simulate.services.harness_credential_probes import (
        GEMINI_FALLBACK_MODEL,
        INVALID_PROBE_KEY,
    )

    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        Mock(status_code=401),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 3
    assert provider_request.call_args_list[1].args == (
        "POST",
        f"https://gateway.example.com/v1beta/models/{GEMINI_FALLBACK_MODEL}:generateContent",
    )
    assert provider_request.call_args_list[2].args == (
        "POST",
        f"https://gateway.example.com/v1beta/models/{GEMINI_FALLBACK_MODEL}:generateContent",
    )
    assert (
        provider_request.call_args_list[2].kwargs["headers"]["x-goog-api-key"]
        == INVALID_PROBE_KEY
    )


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_404_on_both_real_and_invalid_key_reports_base_url_error(
    provider_request,
):
    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        Mock(status_code=404),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com/wrong",
        },
    )

    assert result.ok is False
    assert result.rejected is False
    assert result.unverified is False
    assert result.aliases == ("GOOGLE_GEMINI_BASE_URL",)
    assert result.reason_code == "provider_error"
    assert (
        result.message
        == "Gemini at GOOGLE_GEMINI_BASE_URL returned HTTP 404 for GEMINI_API_KEY"
    )


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    "unsafe_model",
    [
        "vertex_ai/../../admin",
        "vertex_ai/gemini-..foo",
        "evil/gemini-3.7-flash",
        "vertex_ai/gemini-3.7-flash?foo=bar",
    ],
)
def test_gemini_gateway_ignores_unsafe_prefixed_model_names(
    provider_request, unsafe_model
):
    from simulate.services.harness_credential_probes import GEMINI_FALLBACK_MODEL

    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        Mock(status_code=404),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GEMINI_MODEL": unsafe_model,
        },
    )

    assert result.ok is False
    assert [call.args[1] for call in provider_request.call_args_list] == [
        "https://gateway.example.com/v1beta/models?pageSize=1",
        f"https://gateway.example.com/v1beta/models/{GEMINI_FALLBACK_MODEL}:generateContent",
        f"https://gateway.example.com/v1beta/models/{GEMINI_FALLBACK_MODEL}:generateContent",
    ]


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_prefixed_retry_timeout_reports_retryable_unreachable(
    provider_request,
):
    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        requests.ReadTimeout("timed out"),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GEMINI_MODEL": "vertex_ai/gemini-3.7-flash",
        },
    )

    assert result.ok is False
    assert result.retryable is True
    assert result.rejected is False
    assert result.reason_code == "unreachable"
    assert result.aliases == ("GOOGLE_GEMINI_BASE_URL",)


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize("refusal_kind", ["http_401", "api_key_invalid"])
def test_gemini_gateway_prefixed_retry_auth_refusal_is_rejected(
    provider_request, refusal_kind
):
    refusal = (
        Mock(status_code=401)
        if refusal_kind == "http_401"
        else _google_error("API_KEY_INVALID")
    )
    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        refusal,
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "bad-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GEMINI_MODEL": "vertex_ai/gemini-3.7-flash",
        },
    )

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert result.aliases == ("GEMINI_API_KEY",)


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_prefixed_404_sends_invalid_key_control_to_prefixed_url(
    provider_request,
):
    from simulate.services.harness_credential_probes import INVALID_PROBE_KEY

    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        Mock(status_code=404),
        Mock(status_code=401),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GEMINI_MODEL": "vertex_ai/gemini-3.7-flash",
        },
    )

    assert result.ok is True
    assert provider_request.call_count == 4
    assert provider_request.call_args_list[3].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/vertex_ai/gemini-3.7-flash:generateContent",
    )
    assert (
        provider_request.call_args_list[3].kwargs["headers"]["x-goog-api-key"]
        == INVALID_PROBE_KEY
    )


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_404_control_exception_does_not_pass(provider_request):
    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        requests.ConnectionError("reset"),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is False
    assert result.rejected is False
    assert result.reason_code == "provider_error"
    assert result.aliases == ("GOOGLE_GEMINI_BASE_URL",)


@pytest.mark.usefixtures("gateway_dns")
def test_non_gemini_compatible_fallback_404_skips_invalid_key_control(provider_request):
    provider_request.side_effect = [Mock(status_code=404), Mock(status_code=404)]

    result = probe(
        "openai",
        {
            "OPENAI_API_KEY": "gateway-key",
            "OPENAI_BASE_URL": "https://gateway.example.com/v1",
        },
    )

    assert result.ok is False
    assert result.aliases == ("OPENAI_BASE_URL",)
    assert result.reason_code == "provider_error"
    assert provider_request.call_count == 2


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_refusing_key_on_fallback_is_rejected(provider_request):
    provider_request.side_effect = [Mock(status_code=404), Mock(status_code=401)]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "bad-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert result.aliases == ("GEMINI_API_KEY",)
    assert (
        result.message
        == "Gemini at GOOGLE_GEMINI_BASE_URL rejected GEMINI_API_KEY (HTTP 401)"
    )


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_passes_when_invalid_key_control_returns_api_key_invalid(
    provider_request,
):
    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(
            status_code=400,
            json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
        ),
        _google_error("API_KEY_INVALID"),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is True
    assert result.rejected is False


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_unverified_when_invalid_key_also_returns_400(provider_request):
    bad_req = Mock(
        status_code=400,
        json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
    )
    provider_request.side_effect = [Mock(status_code=404), bad_req, bad_req]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.unverified is True
    assert result.rejected is False


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_api_key_invalid_on_first_call_stops_immediately(
    provider_request,
):
    provider_request.return_value = _google_error("API_KEY_INVALID")

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "bad-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is False
    assert result.rejected is True
    assert provider_request.call_count == 1


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_handles_ssrf_response_without_json_method(provider_request):
    from tfc.utils.ssrf_guard import SsrfResponse

    provider_request.side_effect = [
        SsrfResponse(404, {}, b"", "https://gateway.example.com/v1beta/models"),
        SsrfResponse(
            400,
            {},
            b'{"error":{"status":"INVALID_ARGUMENT"}}',
            "https://gateway.example.com/v1beta/models/gemini-3.7-flash:generateContent",
        ),
        SsrfResponse(
            401,
            {},
            b'{"error":{"code":"invalid_api_key"}}',
            "https://gateway.example.com/v1beta/models/gemini-3.7-flash:generateContent",
        ),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is True
    assert result.rejected is False


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_refused_base_is_not_called(provider_request):
    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "k",
            "GOOGLE_GEMINI_BASE_URL": "https://metadata.example.com",
        },
    )

    assert result.ok is False
    assert result.rejected is False
    assert result.aliases == ("GOOGLE_GEMINI_BASE_URL",)
    assert result.message.startswith(
        "Gemini check could not run: GOOGLE_GEMINI_BASE_URL "
    )
    provider_request.assert_not_called()


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "OpenAI at OPENAI_BASE_URL rejected OPENAI_API_KEY (HTTP 401)"),
        (
            302,
            "OpenAI at OPENAI_BASE_URL redirected the check (HTTP 302); check OPENAI_BASE_URL",
        ),
    ],
)
def test_a_gateway_refusal_or_redirect_fails_the_probe(
    provider_request, status, message
):
    provider_request.return_value = Mock(status_code=status)

    result = probe(
        "openai",
        {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "https://gateway.example.com/v1"},
    )

    assert result.ok is False
    assert result.message == message
    assert provider_request.call_args.kwargs["allow_redirects"] is False


@pytest.mark.usefixtures("gateway_dns")
def test_an_unreachable_gateway_names_the_base_variable(provider_request):
    provider_request.side_effect = requests.ConnectionError("refused")

    result = probe(
        "anthropic",
        {"ANTHROPIC_API_KEY": "k", "ANTHROPIC_BASE_URL": "https://gateway.example.com"},
    )

    assert result.ok is False
    assert result.message == (
        "Anthropic is unreachable at ANTHROPIC_BASE_URL (ConnectionError); check ANTHROPIC_BASE_URL"
    )


def test_gateway_lookup_failure_at_send_is_retryable():
    host = "gateway.example.com"
    with (
        patch(
            "socket.getaddrinfo",
            side_effect=[
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
                socket.gaierror(socket.EAI_AGAIN, "Try again"),
            ],
        ) as resolve,
        patch("urllib3.util.connection.create_connection") as connect,
    ):
        result = probe("openai", GATEWAY_VALUES)

    assert [lookup.args[0] for lookup in resolve.call_args_list] == [host, host]
    connect.assert_not_called()
    assert result.ok is False
    assert result.retryable is True
    assert result.rejected is False
    assert result.message == (
        "OpenAI is unreachable at OPENAI_BASE_URL (ConnectionError); "
        "check OPENAI_BASE_URL"
    )


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("Authorization: Bearer sk-leak-0123456789"),
        RuntimeError("Authorization: Bearer sk-leak-0123456789"),
    ],
)
def test_a_probe_failure_never_logs_the_submitted_key(provider_request, error):
    provider_request.side_effect = error

    with capture_logs() as logs:
        result = probe("openai", {"OPENAI_API_KEY": "sk-leak-0123456789"})

    assert result.ok is False
    assert logs
    assert not any(entry.get("exc_info") for entry in logs)
    assert "sk-leak-0123456789" not in repr(logs)


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("base", "reason"),
    [
        ("gateway.example.com/v1", "is not an http(s) URL"),
        ("ftp://gateway.example.com/v1", "is not an http(s) URL"),
        ("https://gateway.example.com:port/v1", "is not an http(s) URL"),
        (
            "https://unknown.example.com/v1",
            "does not resolve to an address this check may call",
        ),
        (
            "https://metadata.example.com/v1",
            "does not resolve to an address this check may call",
        ),
        (
            "http://127.0.0.1:8080/v1",
            "does not resolve to an address this check may call",
        ),
        ("https://gateway.example.com/v1#x", "has a fragment (#...); remove it"),
        ("https://gateway.example.com/v1#", "has a fragment (#...); remove it"),
        (
            "http://0x7f000001/v1",
            "spells its host as a number; use a name or a plain IP address",
        ),
        (
            "http://2130706433/v1",
            "spells its host as a number; use a name or a plain IP address",
        ),
    ],
)
def test_a_malformed_or_refused_base_is_not_called(provider_request, base, reason):
    result = probe("openai", {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": base})

    assert result.ok is False
    assert result.message == f"OpenAI check could not run: OPENAI_BASE_URL {reason}"
    provider_request.assert_not_called()


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("base", "answer", "at_fault"),
    [
        ("https://gateway.example.com/v1", Mock(status_code=401), ("OPENAI_API_KEY",)),
        ("https://gateway.example.com/v1", Mock(status_code=404), ("OPENAI_BASE_URL",)),
        ("https://gateway.example.com/v1", Mock(status_code=302), ("OPENAI_BASE_URL",)),
        (
            "https://gateway.example.com/v1",
            requests.ConnectionError("refused"),
            ("OPENAI_BASE_URL",),
        ),
        ("https://metadata.example.com/v1", None, ("OPENAI_BASE_URL",)),
    ],
)
def test_a_failure_names_the_variable_at_fault(
    provider_request, base, answer, at_fault
):
    if isinstance(answer, Exception):
        provider_request.side_effect = answer
    elif answer is not None:
        provider_request.return_value = answer

    result = probe("openai", {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": base})

    assert result.ok is False
    assert result.aliases == at_fault


ELEVENLABS_NO_USER_READ = {
    "detail": {
        "status": "missing_permissions",
        "message": "The API key you used is missing the permission user_read",
    }
}
OPENAI_NO_MODEL_READ = {
    "error": {
        "message": "Insufficient permissions. Missing scopes: api.model.read.",
        "type": "invalid_request_error",
    }
}
DEEPGRAM_NO_PROJECT_READ = {
    "err_code": "FORBIDDEN",
    "err_msg": "Insufficient permissions.",
}


@pytest.mark.parametrize(
    ("provider", "alias", "status", "body"),
    [
        ("elevenlabs", "ELEVENLABS_API_KEY", 401, ELEVENLABS_NO_USER_READ),
        ("openai", "OPENAI_API_KEY", 401, OPENAI_NO_MODEL_READ),
        ("openai", "OPENAI_API_KEY", 403, OPENAI_NO_MODEL_READ),
        ("deepgram", "DEEPGRAM_API_KEY", 403, DEEPGRAM_NO_PROJECT_READ),
    ],
)
def test_a_scope_limited_key_is_not_reported_as_rejected(
    provider_request, provider, alias, status, body
):
    provider_request.return_value = Mock(
        status_code=status, content=jsonlib.dumps(body).encode()
    )

    result = probe(provider, {alias: "k"})

    assert result.ok is True
    assert "rejected" not in result.message
    assert f"lacks permission for this check (HTTP {status})" in result.message


OPENAI_WRONG_KEY = {"error": {"message": "Incorrect API key provided."}}
OFFICIAL_HOSTS = {
    "api.openai.com": "162.159.140.245",
    "api.openai.com.example.com": "93.184.215.14",
    "gateway.example.com": "93.184.215.14",
}


@pytest.fixture
def official_dns():
    def resolve(host, *_args, **_kwargs):
        if host not in OFFICIAL_HOSTS:
            raise socket.gaierror(socket.EAI_NONAME, "no such host")
        address = OFFICIAL_HOSTS[host]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    with patch("agentcc.services.url_safety.socket.getaddrinfo", resolve):
        yield


@pytest.mark.usefixtures("official_dns")
@pytest.mark.parametrize("alias", ["OPENAI_BASE_URL", "OPENAI_API_BASE"])
@pytest.mark.parametrize(
    "base", ["https://api.openai.com/v1", "https://api.openai.com/v1/"]
)
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    ("body", "ok"), [(OPENAI_NO_MODEL_READ, True), (OPENAI_WRONG_KEY, False)]
)
def test_the_official_openai_base_set_explicitly_is_checked_as_when_unset(
    alias, base, status, body, ok
):
    refusal = Mock(status_code=status, content=jsonlib.dumps(body).encode())
    with (
        patch(
            "simulate.services.harness_credential_probes.requests.request",
            return_value=refusal,
        ) as direct,
        patch(FETCH) as fetch,
    ):
        unset = probe("openai", {"OPENAI_API_KEY": "k"})
        direct.reset_mock()
        result = probe("openai", {"OPENAI_API_KEY": "k", alias: base})

    # Sent to the provider's own address the way an unset base is, so a
    # scope-only refusal keeps the body that says so.
    fetch.assert_not_called()
    assert direct.call_args.args[:2] == ("GET", "https://api.openai.com/v1/models")
    assert (result.ok, result.rejected) == (unset.ok, unset.rejected)
    assert result.ok is ok
    # Only a 401 refuses the key: a restricted key also gets 403 on the list.
    assert result.rejected is (not ok and status == 401)
    if ok:
        assert f"lacks permission for this check (HTTP {status})" in result.message


@pytest.mark.usefixtures("official_dns")
@pytest.mark.parametrize("alias", ["OPENAI_BASE_URL", "OPENAI_API_BASE"])
@pytest.mark.parametrize(
    "base",
    [
        "https://gateway.example.com/v1",
        "https://api.openai.com.example.com/v1",
        "https://api.openai.com/v2",
    ],
)
def test_any_other_openai_base_is_still_sent_to_its_checked_address(alias, base):
    with (
        patch("simulate.services.harness_credential_probes.requests.request") as direct,
        patch(FETCH, return_value=Mock(status_code=200)) as fetch,
    ):
        probe("openai", {"OPENAI_API_KEY": "k", alias: base})

    direct.assert_not_called()
    fetch.assert_called_once()


@pytest.mark.parametrize(
    ("provider", "alias", "body"),
    [
        (
            "elevenlabs",
            "ELEVENLABS_API_KEY",
            {"detail": {"status": "invalid_api_key", "message": "Invalid API key"}},
        ),
        ("openai", "OPENAI_API_KEY", {"error": {"code": "invalid_api_key"}}),
        (
            "deepgram",
            "DEEPGRAM_API_KEY",
            {"err_code": "INVALID_AUTH", "err_msg": "Invalid credentials."},
        ),
    ],
)
def test_an_invalid_key_is_still_rejected(provider_request, provider, alias, body):
    provider_request.return_value = Mock(
        status_code=401, content=jsonlib.dumps(body).encode()
    )

    result = probe(provider, {alias: "k"})

    assert result.ok is False
    assert result.message.endswith(f"rejected {alias} (HTTP 401)")


def test_a_scope_limited_key_passes_the_credentials_check(provider_request):
    provider_request.return_value = Mock(
        status_code=401, content=jsonlib.dumps(ELEVENLABS_NO_USER_READ).encode()
    )
    payload = {
        "source": {"kind": "github"},
        "agent": {"connector": "auto", "config": {}},
        "credential_values": {"ELEVENLABS_API_KEY": "k"},
    }

    probe_results = _preflight_credential_probe(payload)
    checks = {
        check["id"]: check
        for check in _preflight_checks("github", None, 3, [], [], probe_results)
    }

    assert checks["credentials_valid"]["status"] == "passed"


NUMBER = "+14844815043"
CALLER = "+13125557682"
ROUTING_VALUES = {**LIVEKIT_VALUES, "LIVEKIT_AGENT_NAME": "Morgan-467"}
CLOUD_NUMBER = {"e164_format": NUMBER, "sip_dispatch_rule_ids": []}


def _rule(
    rule_id="SDR_1", agents=("Morgan-467",), trunks=(), numbers=(), callers=(), pin=""
):
    return {
        "sip_dispatch_rule_id": rule_id,
        "trunk_ids": list(trunks),
        "numbers": list(numbers),
        "inbound_numbers": list(callers),
        "rule": {"dispatch_rule_individual": {"room_prefix": "call-", "pin": pin}},
        "room_config": {"agents": [{"agent_name": name} for name in agents]},
    }


def _trunk(trunk_id="ST_1", numbers=(NUMBER,), allowed=(), addresses=()):
    return {
        "sip_trunk_id": trunk_id,
        "name": trunk_id.lower(),
        "numbers": list(numbers),
        "allowed_numbers": list(allowed),
        "allowed_addresses": list(addresses),
    }


def _parsed(cloud, trunks, rules):
    from livekit import api as livekit_api

    return (
        _cloud_phone_numbers(list(cloud)),
        json_format.ParseDict(
            {"items": list(trunks)},
            livekit_api.ListSIPInboundTrunkResponse(),
            ignore_unknown_fields=True,
        ).items,
        json_format.ParseDict(
            {"items": list(rules)},
            livekit_api.ListSIPDispatchRuleResponse(),
            ignore_unknown_fields=True,
        ).items,
    )


@pytest.mark.parametrize(
    "cloud, trunks, rules, caller, ok, message",
    [
        pytest.param(
            [CLOUD_NUMBER],
            [],
            [_rule()],
            CALLER,
            True,
            "to 'Morgan-467' only",
            id="cloud-number-catch-all-rule",
        ),
        pytest.param(
            [],
            [_trunk()],
            [_rule(trunks=("ST_1",))],
            CALLER,
            True,
            "your carrier must also forward this number",
            id="carrier-number-on-one-trunk",
        ),
        pytest.param(
            [],
            [_trunk(numbers=(), addresses=("1.2.3.4/32",))],
            [_rule(trunks=("ST_1",))],
            CALLER,
            True,
            "to 'Morgan-467' only",
            id="default-trunk-accepts-any-number",
        ),
        pytest.param(
            [CLOUD_NUMBER],
            [_trunk()],
            [_rule()],
            CALLER,
            True,
            "to 'Morgan-467' only",
            id="number-on-cloud-and-trunk",
        ),
        pytest.param(
            [],
            [_trunk()],
            [_rule(trunks=("ST_2",), numbers=(NUMBER,))],
            CALLER,
            True,
            "to 'Morgan-467' only",
            id="rule-lists-the-number-under-another-trunk",
        ),
        pytest.param(
            [],
            [_trunk(allowed=("+15550001111",))],
            [_rule(trunks=("ST_1",))],
            "",
            True,
            "to 'Morgan-467' only",
            id="no-caller-number-configured-skips-the-allow-list",
        ),
        pytest.param(
            [{**CLOUD_NUMBER, "sip_dispatch_rule_ids": ["SDR_1"]}],
            [],
            [_rule(), _rule("SDR_2", agents=("Riley-1",))],
            CALLER,
            True,
            "to 'Morgan-467' only",
            id="assigned-rule-wins-over-catch-all",
        ),
        pytest.param(
            [],
            [_trunk(numbers=("+15550000000",))],
            [_rule()],
            CALLER,
            False,
            "lists or accepts it",
            id="number-not-on-project",
        ),
        pytest.param(
            [],
            [],
            [_rule()],
            CALLER,
            False,
            "lists or accepts it",
            id="empty-project",
        ),
        pytest.param(
            [],
            [_trunk("ST_1"), _trunk("ST_2")],
            [_rule(trunks=("ST_1",))],
            CALLER,
            False,
            "2 inbound trunks list +14844815043 (st_1, st_2)",
            id="number-on-two-trunks",
        ),
        pytest.param(
            [],
            [_trunk("ST_1", numbers=()), _trunk("ST_2", numbers=())],
            [_rule()],
            CALLER,
            False,
            "2 inbound trunks accept any number",
            id="two-default-trunks",
        ),
        pytest.param(
            [],
            [_trunk(allowed=("+15550001111",))],
            [_rule(trunks=("ST_1",))],
            CALLER,
            False,
            "add +13125557682, the number we call from",
            id="trunk-refuses-our-caller",
        ),
        pytest.param(
            [CLOUD_NUMBER],
            [],
            [],
            CALLER,
            False,
            "ring into an empty room",
            id="no-dispatch-rule",
        ),
        pytest.param(
            [CLOUD_NUMBER],
            [],
            [_rule(callers=("+15550001111",))],
            CALLER,
            False,
            "ring into an empty room",
            id="rule-only-for-other-callers",
        ),
        pytest.param(
            [CLOUD_NUMBER],
            [],
            [_rule(pin="1234")],
            CALLER,
            False,
            "asks callers for a PIN",
            id="rule-needs-a-pin",
        ),
        pytest.param(
            [CLOUD_NUMBER],
            [],
            [_rule(agents=())],
            CALLER,
            False,
            "names no agent",
            id="rule-names-no-agent",
        ),
        pytest.param(
            [CLOUD_NUMBER],
            [],
            [_rule(agents=("Riley-1",))],
            CALLER,
            False,
            "go to Riley-1, not 'Morgan-467'",
            id="rule-sends-to-another-agent",
        ),
        pytest.param(
            [CLOUD_NUMBER],
            [],
            [_rule(agents=("Morgan-467", "Riley-1"))],
            CALLER,
            False,
            "also go to Riley-1",
            id="rule-sends-to-two-agents",
        ),
        pytest.param(
            [],
            [_trunk()],
            [
                _rule(trunks=("ST_1",)),
                _rule("SDR_2", agents=("Riley-1",), numbers=(NUMBER,)),
            ],
            CALLER,
            False,
            "also go to Riley-1",
            id="two-rules-send-to-different-agents",
        ),
    ],
)
def test_phone_routing_verdict(cloud, trunks, rules, caller, ok, message):
    passed, detail = _phone_routing_verdict(
        NUMBER, "Morgan-467", caller, *_parsed(cloud, trunks, rules)
    )

    assert passed is ok
    assert message in detail


def _livekit_sip_server(
    trunks=(), rules=(), cloud=(), cloud_status=200, status=200, error=None
):
    calls = []

    def post(url, headers, json, timeout, **kwargs):
        method = url.rsplit("/", 1)[-1]
        calls.append(method)
        if error is not None:
            raise error
        code = cloud_status if method == "ListPhoneNumbers" else status
        response = Mock(status_code=code, content=b"{}")
        if code >= 400:
            response.raise_for_status.side_effect = requests.HTTPError(
                response=response
            )
            return response
        response.raise_for_status.return_value = None
        listings = {
            "ListSIPInboundTrunk": trunks,
            "ListSIPDispatchRule": rules,
            "ListPhoneNumbers": cloud,
        }
        return _answer(response, {"items": list(listings[method])})

    return post, calls


def test_routing_probe_reads_the_project_and_names_the_agent_it_reaches():
    post, calls = _livekit_sip_server(cloud=[CLOUD_NUMBER], rules=[_rule()])

    with patch(FETCH, _fetching(post)):
        result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is True
    assert result.provider == "livekit_routing"
    assert result.target_name == "Morgan-467"
    assert calls == ["ListSIPInboundTrunk", "ListSIPDispatchRule", "ListPhoneNumbers"]


@pytest.mark.parametrize("cloud_status", [401, 403, 404, 501])
def test_routing_probe_uses_trunks_on_a_server_without_phone_numbers(cloud_status):
    post, _calls = _livekit_sip_server(
        trunks=[_trunk()], rules=[_rule(trunks=("ST_1",))], cloud_status=cloud_status
    )

    with patch(FETCH, _fetching(post)):
        result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is True


@pytest.mark.parametrize("status", [401, 403])
def test_routing_probe_reports_rejected_credentials(status):
    post, calls = _livekit_sip_server(status=status)

    with patch(FETCH, _fetching(post)):
        result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is False
    assert result.rejected is True
    assert result.aliases == ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    assert result.message == LIVEKIT_KEYS_REJECTED_MESSAGE
    assert calls == ["ListSIPInboundTrunk"]


def test_routing_probe_reports_other_http_errors():
    post, _calls = _livekit_sip_server(status=500)

    with patch(FETCH, _fetching(post)):
        result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.retryable is True


def test_routing_probe_reports_an_unreadable_response():
    post, _calls = _livekit_sip_server()

    def post_with_bad_json(url, headers, json, timeout, **kwargs):
        response = post(url, headers, json, timeout, **kwargs)
        response.raw = _body(b"not json")
        return response

    with patch(FETCH, _fetching(post_with_bad_json)):
        result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.retryable is True


def test_routing_probe_treats_a_phone_number_list_as_unreadable():
    post, _calls = _livekit_sip_server()

    def post_with_list(url, headers, json, timeout, **kwargs):
        response = post(url, headers, json, timeout, **kwargs)
        if url.endswith("/ListPhoneNumbers"):
            return _answer(response, [{"e164_format": NUMBER}])
        return response

    with patch(FETCH, _fetching(post_with_list)):
        result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.retryable is True


def test_livekit_requests_never_follow_redirects_and_read_a_capped_body():
    post, _calls = _livekit_sip_server(cloud=[CLOUD_NUMBER], rules=[_rule()])
    answer = _fetching(post)
    seen = []

    def recording(url, **kwargs):
        seen.append(kwargs)
        return answer(url, **kwargs)

    with patch(FETCH, recording):
        probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert seen and all(
        kwargs["follow_redirects"] is False
        and kwargs["max_bytes"] == LIVEKIT_MAX_RESPONSE_BYTES
        and 0 < kwargs["total_timeout"] <= LIVEKIT_PROBE_BUDGET_SECONDS
        and "allow_private" not in kwargs
        for kwargs in seen
    )
    token = seen[0]["headers"]["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["exp"] - claims["nbf"] <= 60


def _livekit_pinned_answer(
    monkeypatch: pytest.MonkeyPatch, body: io.BytesIO, headers: dict[str, str]
) -> None:
    """Run the real pinned fetch with only DNS and the HTTP pool's request faked:
    the LiveKit host resolves to one public address and every request is
    answered 200 with ``headers`` and ``body``."""

    def request(pool, method, path, **kwargs):
        assert method == "POST"
        assert kwargs["redirect"] is False
        return urllib3.HTTPResponse(
            body=body, headers=headers, status=200, preload_content=False
        )

    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo", _answers("93.184.215.14")
    )
    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", request)


def test_routing_probe_treats_an_oversized_reply_as_unreadable(monkeypatch):
    body = io.BytesIO(b"{" + b" " * LIVEKIT_MAX_RESPONSE_BYTES + b"}")
    _livekit_pinned_answer(monkeypatch, body, {})

    result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.retryable is True


class _EndlessBody(io.BytesIO):
    """A body that never ends; each read takes one second of ``clock``."""

    def __init__(self, clock: list[float]) -> None:
        super().__init__()
        self.clock = clock
        self.reads = 0

    def read(self, size: int | None = -1, /) -> bytes:
        self.reads += 1
        self.clock[0] += 1
        return b" " * (size if size and size > 0 else 1)

    read1 = read


def test_a_livekit_answer_that_never_ends_stops_at_the_deadline(monkeypatch):
    clock = [0.0]
    body = _EndlessBody(clock)
    _livekit_pinned_answer(monkeypatch, body, {})
    monkeypatch.setattr("tfc.utils.ssrf_guard._monotonic", lambda: clock[0])
    deadline = time.perf_counter() + 5

    with pytest.raises(requests.Timeout):
        _livekit_call(
            "https://demo.livekit.cloud", {}, "RoomService", "ListRooms", {}, deadline
        )

    assert 0 < body.reads <= 5
    assert body.closed


class _DroppedBody(io.BytesIO):
    def read(self, *args):
        raise ConnectionResetError("connection dropped")

    read1 = read


class _StalledBody(io.BytesIO):
    def read(self, *args):
        raise TimeoutError("timed out")

    read1 = read


@pytest.mark.parametrize(
    "headers, body",
    [
        ({}, _DroppedBody),
        ({}, _StalledBody),
        ({"Content-Encoding": "gzip"}, lambda: io.BytesIO(b"not gzip data")),
    ],
    ids=["dropped", "stalled", "undecodable"],
)
def test_a_failed_livekit_body_read_is_a_connection_error(monkeypatch, headers, body):
    _livekit_pinned_answer(monkeypatch, body(), headers)
    deadline = time.perf_counter() + 30

    with pytest.raises(requests.ConnectionError) as raised:
        _livekit_call(
            "https://demo.livekit.cloud", {}, "RoomService", "ListRooms", {}, deadline
        )

    assert not isinstance(raised.value, requests.HTTPError)
    assert str(raised.value).startswith("Cannot access URL: ")


@pytest.mark.parametrize("status", [301, 302, 307])
def test_a_livekit_redirect_is_a_failure_not_followed(status):
    post, calls = _livekit_sip_server(status=status)

    with patch(FETCH, _fetching(post)):
        result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.retryable is False
    assert calls == ["ListSIPInboundTrunk"]


@pytest.mark.parametrize(
    "url",
    [
        "http://demo.livekit.cloud",
        "ws://demo.livekit.cloud",
        "https://user:pw@demo.livekit.cloud",
        "https://metadata.google.internal.",
        "wss://voice.example.invalid/path\\segment",
        "wss://voice.example.invalid/path\tsegment",
        "wss://[::1",
        "demo.livekit.cloud",
    ],
)
@patch(FETCH)
@patch("simulate.services.harness_credential_probes._request")
def test_every_livekit_probe_refuses_a_url_that_is_not_https_or_wss(request, post, url):
    values = {**ROUTING_VALUES, "LIVEKIT_URL": url}

    results = [
        probe("livekit", values),
        probe_provider_target("livekit", "returns-agent", values),
        probe_livekit_phone_routing(NUMBER, values, CALLER),
    ]

    assert [one.ok for one in results] == [False, False, False]
    assert {one.message for one in results} == {LIVEKIT_URL_REFUSED_MESSAGE}
    request.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize(
    "address",
    [
        socket.gaierror(socket.EAI_NONAME, "no such host"),
        UnicodeError(),
        "10.0.0.5",
        "127.0.0.1",
    ],
)
@patch(FETCH)
@patch("simulate.services.harness_credential_probes._request")
def test_every_livekit_probe_reports_the_same_refusal(
    request, post, public_hosts, address
):
    from tfc.utils.ssrf_guard import assert_url_host_public

    public_hosts.side_effect = assert_url_host_public
    values = {**ROUTING_VALUES, "LIVEKIT_URL": "wss://voice.example.invalid"}

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve:
        if isinstance(address, Exception):
            resolve.side_effect = address
        else:
            resolve.return_value = [(socket.AF_INET, 1, 6, "", (address, 0))]
        results = [
            probe("livekit", values),
            probe_provider_target("livekit", "returns-agent", values),
            probe_livekit_phone_routing(NUMBER, values, CALLER),
        ]

    assert [one.ok for one in results] == [False, False, False]
    assert {one.message for one in results} == {LIVEKIT_URL_REFUSED_MESSAGE}
    assert not any(one.rejected or one.retryable for one in results)
    request.assert_not_called()
    post.assert_not_called()


def test_routing_results_get_their_own_preflight_check():
    probe = [
        {"provider": "livekit", "ok": True, "message": "key ok", "aliases": []},
        {
            "provider": "livekit_routing",
            "ok": False,
            "message": "no dispatch rule routes calls to +14844815043",
            "aliases": ["LIVEKIT_URL"],
        },
    ]

    checks = {
        check["id"]: check
        for check in _preflight_checks("provider", None, 0, [], [], probe, "phone")
    }

    assert checks["provider_target"]["status"] == "skipped"
    assert checks["phone_routing"]["status"] == "failed"
    assert "no dispatch rule" in checks["phone_routing"]["detail"]
    assert checks["phone_routing"]["fix"] == (
        "Fix the number, trunk or dispatch rule named above on your LiveKit project"
    )
    assert "phone_routing" not in {
        check["id"]
        for check in _preflight_checks("provider", None, 0, [], [], probe[:1], "phone")
    }


def test_routing_probe_reports_an_unreachable_server():
    post, _calls = _livekit_sip_server(error=ValueError("Cannot access URL: refused"))

    with patch(FETCH, _fetching(post)):
        result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE
    assert result.retryable is True


@patch(
    "simulate.services.harness_credential_probes.load_extra",
    side_effect=ImportError("install the voice extra"),
)
@patch(FETCH)
def test_routing_probe_reports_a_missing_voice_extra(fetch, _load_extra):
    result = probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER)

    assert result is not None and result.ok is False
    assert result.message == "Install the voice extra to check LiveKit."
    fetch.assert_not_called()


@pytest.mark.parametrize(
    "number, values",
    [
        ("", ROUTING_VALUES),
        (NUMBER, {**ROUTING_VALUES, "LIVEKIT_AGENT_NAME": " "}),
        (NUMBER, {**ROUTING_VALUES, "LIVEKIT_API_SECRET": ""}),
    ],
)
@patch(FETCH)
def test_routing_probe_skips_without_a_number_agent_or_full_credentials(
    fetch, number, values
):
    assert probe_livekit_phone_routing(number, values, CALLER) is None
    fetch.assert_not_called()


@patch(
    "simulate.services.phone_telephony.platform_phone_telephony",
    return_value={"SIP_OUTBOUND_FROM_NUMBER": CALLER},
)
@patch("simulate.services.harness_credential_probes.probe_all", return_value=[])
@patch("simulate.services.harness_credential_probes.probe_livekit_phone_routing")
def test_preflight_checks_a_phone_target_routing_from_our_caller_number(
    probe_routing, _probe_all, _telephony
):
    probe_routing.return_value = Mock(as_dict=lambda: {"provider": "livekit_target"})
    payload = {
        "source": {"kind": "provider"},
        "agent": {
            "connector": "phone",
            "mode": "connect_only",
            "config": {"phone_number": NUMBER, "target_system_prompt": "Help."},
        },
        "credential_values": ROUTING_VALUES,
    }

    assert _preflight_credential_probe(payload) == [{"provider": "livekit_target"}]
    number, values, caller = probe_routing.call_args.args
    assert (number, values, caller) == (NUMBER, ROUTING_VALUES, CALLER)


def _answers(*addresses):
    """A name that answers each lookup with the next address, the last one after."""
    answers = iter(addresses)

    def resolve(host, *_args, **_kwargs):
        address = next(answers, addresses[-1])
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    return resolve


def test_a_base_that_resolves_privately_at_send_is_refused_after_passing_the_check():
    """The base is checked again as the probe is sent: a name that answers with a public address at the
    check and a private one at the send (rebinding) is refused, naming the variable."""
    with patch(
        "agentcc.services.url_safety.socket.getaddrinfo",
        _answers("93.184.215.14", "169.254.169.254"),
    ):
        result = probe(
            "openai",
            {
                "OPENAI_API_KEY": "k",
                "OPENAI_BASE_URL": "https://gateway.example.com/v1",
            },
        )

    assert result.ok is False
    assert result.message == (
        "OpenAI check could not run: OPENAI_BASE_URL does not resolve to an address"
        " this check may call"
    )


def test_the_probe_connects_to_the_address_it_checked_whatever_the_name_answers_next():
    """Rebinding after both checks: the third lookup would answer a private address, but the connection
    goes to the address the send checked, with no lookup of its own."""
    connected = []

    def connect(address, *_args, **_kwargs):
        connected.append(address)
        raise OSError("stop here")

    with (
        patch(
            "agentcc.services.url_safety.socket.getaddrinfo",
            _answers("93.184.215.14", "93.184.215.14", "169.254.169.254"),
        ),
        patch("urllib3.util.connection.create_connection", connect),
    ):
        result = probe(
            "openai",
            {
                "OPENAI_API_KEY": "k",
                "OPENAI_BASE_URL": "https://gateway.example.com/v1",
            },
        )

    assert connected == [("93.184.215.14", 443)]
    assert result.ok is False
    assert result.message == (
        "OpenAI is unreachable at OPENAI_BASE_URL (ConnectionError); check OPENAI_BASE_URL"
    )


@pytest.mark.parametrize("address", ["10.0.0.5", "169.254.169.254", "fd00:ec2::254"])
def test_safe_fetch_called_as_before_still_refuses_private_and_metadata(address):
    """Every other caller passes neither new option: it refuses what it refused before."""
    from tfc.utils.ssrf_guard import SsrfBlocked, safe_fetch

    with (
        patch("agentcc.services.url_safety.socket.getaddrinfo", _answers(address)),
        pytest.raises(SsrfBlocked),
    ):
        safe_fetch("https://files.example.com/a.txt", method="GET")


@pytest.mark.parametrize(
    ("allowed", "address", "connected"),
    [
        (False, "10.0.0.5", False),
        (True, "10.0.0.5", True),
        (True, "169.254.169.254", False),
        (True, "fd00:ec2::254", False),
    ],
)
def test_the_private_opt_in_reaches_a_private_gateway_but_never_metadata(
    monkeypatch, allowed, address, connected
):
    """Only the deployment's opt-in (off by default, as on dev) lets a configured base reach a
    private address; a metadata address is refused at send even then."""
    from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV

    if allowed:
        monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, "true")
    else:
        monkeypatch.delenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, raising=False)
    reached = []

    def connect(address, *_args, **_kwargs):
        reached.append(address[0])
        raise OSError("stop here")

    with (
        # The check sees a public address; the send's own lookup sees ``address``.
        patch(
            "agentcc.services.url_safety.socket.getaddrinfo",
            _answers("93.184.215.14", address),
        ),
        patch("urllib3.util.connection.create_connection", connect),
    ):
        result = probe(
            "openai",
            {
                "OPENAI_API_KEY": "k",
                "OPENAI_BASE_URL": "https://gateway.example.com/v1",
            },
        )

    assert result.ok is False
    assert reached == ([address] if connected else [])
    if not connected:
        assert result.message == (
            "OpenAI check could not run: OPENAI_BASE_URL does not resolve to an address"
            " this check may call"
        )


LIVEKIT_PROBES = {
    "credentials": lambda: probe("livekit", ROUTING_VALUES),
    "agent": lambda: probe_provider_target("livekit", "returns-agent", ROUTING_VALUES),
    "routing": lambda: probe_livekit_phone_routing(NUMBER, ROUTING_VALUES, CALLER),
}


@pytest.mark.parametrize("entry", sorted(LIVEKIT_PROBES))
def test_a_livekit_probe_connects_to_the_address_it_checked_without_a_proxy(
    monkeypatch, public_hosts, entry
):
    """The LiveKit server is checked as its URL is built and again as the request
    connects. The connection goes to that checked address, never through a proxy
    from the environment, whatever the name answers next."""
    from tfc.utils.ssrf_guard import assert_url_host_public

    public_hosts.side_effect = assert_url_host_public
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("ALL_PROXY", "http://10.0.0.1:3128")
    connected = []

    def connect(address, *_args, **_kwargs):
        connected.append(address)
        raise OSError("stop here")

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            _answers("93.184.215.14", "93.184.215.14", "169.254.169.254"),
        ),
        patch("urllib3.util.connection.create_connection", connect),
    ):
        result = LIVEKIT_PROBES[entry]()

    assert connected == [("93.184.215.14", 443)]
    assert result is not None and result.ok is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE


@pytest.mark.parametrize("entry", sorted(LIVEKIT_PROBES))
def test_livekit_lookup_failure_at_send_is_retryable(entry):
    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        side_effect=socket.gaierror(socket.EAI_AGAIN, "Try again"),
    ) as resolve:
        result = LIVEKIT_PROBES[entry]()

    resolve.assert_called_once()
    assert result is not None and result.ok is False
    assert result.retryable is True
    assert result.rejected is False
    assert result.message == LIVEKIT_CHECK_FAILED_MESSAGE


@pytest.mark.parametrize("entry", sorted(LIVEKIT_PROBES))
@pytest.mark.parametrize(
    ("address", "private_opt_in"),
    [("169.254.169.254", "false"), ("10.0.0.5", "true")],
)
def test_a_livekit_server_that_resolves_privately_at_send_is_refused(
    monkeypatch, public_hosts, entry, address, private_opt_in
):
    """LiveKit requires a public address regardless of the provider opt-in."""
    from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV
    from tfc.utils.ssrf_guard import assert_url_host_public

    monkeypatch.setenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, private_opt_in)
    public_hosts.side_effect = assert_url_host_public
    connected = []

    def connect(address, *_args, **_kwargs):
        connected.append(address)
        raise OSError("stop here")

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            _answers("93.184.215.14", address),
        ),
        patch("urllib3.util.connection.create_connection", connect),
    ):
        result = LIVEKIT_PROBES[entry]()

    assert connected == []
    assert result is not None and result.ok is False
    assert result.retryable is False
    assert result.message == LIVEKIT_URL_REFUSED_MESSAGE


REAL_PROBES = "simulate.services.harness_agent_versions._probe_values"
GATEWAY_VALUES = {
    "OPENAI_API_KEY": "k",
    "OPENAI_BASE_URL": "https://gateway.example.com/v1",
}


def _rejected_by_real_probe(values):
    from simulate.services.harness_credential_probes import probe_all

    with patch(REAL_PROBES, side_effect=probe_all):
        return rejected_value_names(values)


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize("status", [401, 403])
def test_an_explicit_refusal_of_a_key_counts_as_a_rejection(provider_request, status):
    provider_request.return_value = Mock(status_code=status)

    assert _rejected_by_real_probe(GATEWAY_VALUES) == ["OPENAI_API_KEY"]


def test_a_check_of_some_keys_calls_only_their_providers(provider_request):
    from simulate.services.harness_credential_probes import probe_all

    provider_request.return_value = Mock(status_code=401)
    values = {"OPENAI_API_KEY": "k", "ANTHROPIC_API_KEY": "k"}

    with patch(REAL_PROBES, side_effect=probe_all):
        rejected = rejected_value_names(values, among=["OPENAI_API_KEY"])

    assert rejected == ["OPENAI_API_KEY"]
    assert provider_request.call_count == 1


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize("status", [302, 400, 404, 410, 429, 500, 503])
def test_other_answers_from_a_provider_are_not_a_rejection(provider_request, status):
    provider_request.return_value = Mock(status_code=status)

    assert _rejected_by_real_probe(GATEWAY_VALUES) == []


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("Name or service not known"),
        requests.ConnectTimeout("slow"),
        RuntimeError("boom"),
    ],
)
def test_a_provider_that_cannot_be_called_is_not_a_rejection(provider_request, error):
    provider_request.side_effect = error

    assert _rejected_by_real_probe(GATEWAY_VALUES) == []


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("provider", "key", "base_key"),
    [
        ("openai", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
        ("anthropic", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"),
        ("gemini", "GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL"),
    ],
)
def test_a_base_that_does_not_resolve_is_not_a_rejection(provider, key, base_key):
    values = {key: "k", base_key: "https://no-such-host.example.org"}

    assert probe(provider, values).rejected is False
    assert _rejected_by_real_probe(values) == []


def test_a_livekit_host_that_does_not_resolve_is_not_a_rejection():
    with patch(FETCH) as call:
        call.side_effect = HostNotResolved("Cannot resolve URL host 'demo'.")
        assert _rejected_by_real_probe(LIVEKIT_VALUES) == []


@pytest.mark.parametrize("status", [401, 403])
def test_livekit_refusing_the_keys_is_a_rejection(status):
    with patch(FETCH) as call:
        call.return_value = Mock(status_code=status)
        assert _rejected_by_real_probe(LIVEKIT_VALUES) == [
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "LIVEKIT_URL",
        ]


def _google_error(reason):
    return Mock(
        status_code=400,
        json=Mock(
            return_value={
                "error": {
                    "code": 400,
                    "status": "INVALID_ARGUMENT",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": reason,
                        }
                    ],
                }
            }
        ),
    )


def test_gemini_documented_invalid_key_answer_is_a_rejection(provider_request):
    provider_request.return_value = _google_error("API_KEY_INVALID")

    assert _rejected_by_real_probe({"GEMINI_API_KEY": "k"}) == ["GEMINI_API_KEY"]


@pytest.mark.parametrize(
    "answer",
    [
        _google_error("BAD_REQUEST"),
        Mock(status_code=400, json=Mock(side_effect=ValueError("not json"))),
    ],
    ids=["other-reason", "no-json"],
)
def test_gemini_other_bad_requests_are_not_a_rejection(provider_request, answer):
    provider_request.return_value = answer

    assert _rejected_by_real_probe({"GEMINI_API_KEY": "k"}) == []


def test_a_report_names_only_refused_keys_as_rejected(provider_request):
    provider_request.return_value = Mock(status_code=404)
    failed = probe("openai", {"OPENAI_API_KEY": "k"})
    provider_request.return_value = Mock(status_code=401)
    refused = probe("anthropic", {"ANTHROPIC_API_KEY": "k"})

    report = _report([], [], [failed.as_dict(), refused.as_dict()], None)

    assert report["invalid"] == ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    assert report["rejected"] == ["ANTHROPIC_API_KEY"]


def _failed_runtime(report):
    from types import SimpleNamespace

    from simulate.models import HarnessAgentVersionRuntime

    return SimpleNamespace(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED,
        preflight_report=report,
    )


def test_a_check_that_failed_on_an_unreachable_provider_stays_retryable():
    failure = check_failure(
        _failed_runtime(
            {
                "missing": [],
                "invalid": ["OPENAI_API_KEY"],
                "rejected": [],
                "checks": [
                    {
                        "id": "credentials_valid",
                        "label": "OpenAI is unreachable",
                        "status": "failed",
                    }
                ],
            }
        )
    )

    assert failure["code"] == "credentials_valid_failed"
    assert failure["retryable"] is True


def test_a_check_the_provider_refused_names_the_rejected_keys():
    failure = check_failure(
        _failed_runtime(
            {
                "missing": [],
                "invalid": ["OPENAI_API_KEY", "OPENAI_BASE_URL"],
                "rejected": ["OPENAI_API_KEY"],
                "checks": [],
            }
        )
    )

    assert failure["code"] == "credentials_rejected"
    assert failure["retryable"] is False
    assert failure["invalid"] == ["OPENAI_API_KEY"]


def test_openai_401_on_models_is_rejected(provider_request):
    provider_request.return_value = Mock(status_code=401)

    result = probe("openai", {"OPENAI_API_KEY": "k"})

    assert result.ok is False
    assert result.rejected is True
    assert _rejected_by_real_probe({"OPENAI_API_KEY": "k"}) == ["OPENAI_API_KEY"]


def test_openai_403_on_models_is_not_rejected(provider_request):
    # Restricted OpenAI project keys (e.g. chat-only without api.model.read) get 403 on GET /v1/models.
    provider_request.return_value = Mock(status_code=403)

    result = probe("openai", {"OPENAI_API_KEY": "k"})

    assert result.rejected is False
    assert provider_request.call_count == 1
    assert _rejected_by_real_probe({"OPENAI_API_KEY": "k"}) == []


@pytest.mark.usefixtures("gateway_dns")
def test_openai_gateway_403_on_models_falls_back_to_chat_completions(provider_request):
    provider_request.side_effect = [Mock(status_code=403), Mock(status_code=200)]

    result = probe("openai", GATEWAY_VALUES)

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 2


@pytest.mark.parametrize(
    ("provider", "alias"),
    [
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("deepgram", "DEEPGRAM_API_KEY"),
        ("cartesia", "CARTESIA_API_KEY"),
        ("elevenlabs", "ELEVENLABS_API_KEY"),
    ],
)
def test_scoped_provider_403_is_not_rejected_while_401_is(
    provider_request, provider, alias
):
    provider_request.return_value = Mock(status_code=403)
    forbidden = probe(provider, {alias: "k"})
    assert forbidden.rejected is False
    assert _rejected_by_real_probe({alias: "k"}) == []

    provider_request.return_value = Mock(status_code=401)
    unauthorized = probe(provider, {alias: "k"})
    assert unauthorized.rejected is True
    assert _rejected_by_real_probe({alias: "k"}) == [alias]


def test_probe_all_runs_providers_concurrently_and_preserves_order():
    delays = {"openai": 0.18, "anthropic": 0.12, "gemini": 0.06}
    barrier = threading.Barrier(len(delays), timeout=2.0)

    def fake_probe(name, _values):
        barrier.wait()
        time.sleep(delays[name])
        return ProbeResult(name, name, (f"{name.upper()}_API_KEY",), True, "ok")

    values = {
        "OPENAI_API_KEY": "k",
        "ANTHROPIC_API_KEY": "k",
        "GEMINI_API_KEY": "k",
    }
    with patch(
        "simulate.services.harness_credential_probes.probe", side_effect=fake_probe
    ):
        started = time.monotonic()
        results = probe_all(values)
        elapsed = time.monotonic() - started

    assert [result.provider for result in results] == ["openai", "anthropic", "gemini"]
    assert all(result.ok for result in results)
    assert elapsed < sum(delays.values())


def test_probe_all_stops_at_budget_and_does_not_reject_slow_provider():
    release = threading.Event()

    def slow_probe(name, _values):
        if name == "anthropic":
            release.wait(timeout=5.0)
        return ProbeResult(name, name, (f"{name.upper()}_API_KEY",), True, "ok")

    values = {"OPENAI_API_KEY": "k", "ANTHROPIC_API_KEY": "k"}
    try:
        with (
            patch(
                "simulate.services.harness_credential_probes.PROBE_ALL_BUDGET_SECONDS",
                0.05,
            ),
            patch(
                "simulate.services.harness_credential_probes.probe",
                side_effect=slow_probe,
            ),
        ):
            started = time.monotonic()
            results = probe_all(values)
            elapsed = time.monotonic() - started
    finally:
        release.set()

    assert elapsed < 1.0
    assert [result.provider for result in results] == ["openai", "anthropic"]
    assert results[0].ok is True
    assert results[0].rejected is False
    assert results[1].ok is False
    assert results[1].rejected is False
    assert results[1].retryable is True
    assert results[1].aliases == ("ANTHROPIC_API_KEY",)
    assert results[1].message == "Anthropic did not answer in time; try again"


def test_an_elevenlabs_key_under_its_alternate_name_is_probed():
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        return_value=Mock(status_code=401, content=b'{"detail":"invalid"}'),
    ) as direct:
        (result,) = probe_all({"ELEVEN_API_KEY": "k"})

    assert direct.call_args.args[:2] == ("GET", "https://api.elevenlabs.io/v1/user")
    assert direct.call_args.kwargs["headers"]["xi-api-key"] == "k"
    assert result.provider == "elevenlabs"
    assert result.aliases == ("ELEVEN_API_KEY",)
    assert result.rejected is True
    assert "ELEVEN_API_KEY" in result.message
    assert "ELEVENLABS_API_KEY" not in result.message


def _elevenlabs_response(spec):
    if spec == "connection_error":
        return requests.ConnectionError("down")
    if spec == "scoped":
        return Mock(
            status_code=401, content=jsonlib.dumps(ELEVENLABS_NO_USER_READ).encode()
        )
    if spec == 401:
        return Mock(status_code=401, content=b'{"detail":"invalid"}')
    return Mock(status_code=spec, content=b"{}")


def _elevenlabs_by_key(specs):
    def send(_method, _url, *, headers, **_kwargs):
        answer = _elevenlabs_response(specs[headers["xi-api-key"]])
        if isinstance(answer, Exception):
            raise answer
        return answer

    return send


def test_both_distinct_elevenlabs_names_are_probed():
    values = {"ELEVENLABS_API_KEY": "main", "ELEVEN_API_KEY": "other"}
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        return_value=Mock(status_code=200, content=b"{}"),
    ) as direct:
        (result,) = probe_all(values)

    assert direct.call_count == 2
    keys = {call.kwargs["headers"]["xi-api-key"] for call in direct.call_args_list}
    assert keys == {"main", "other"}
    assert result.ok is True
    assert result.rejected is False
    assert result.retryable is False
    assert result.aliases == ("ELEVENLABS_API_KEY", "ELEVEN_API_KEY")
    assert result.message == "ElevenLabs accepted ELEVENLABS_API_KEY and ELEVEN_API_KEY"

    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        return_value=Mock(status_code=200, content=b"{}"),
    ) as direct_single:
        direct_result = probe("elevenlabs", values)

    assert direct_single.call_count == 2
    assert direct_result == result


@pytest.mark.parametrize(
    ("values", "used"),
    [
        ({"ELEVENLABS_API_KEY": "labs-key"}, "ELEVENLABS_API_KEY"),
        ({"ELEVEN_API_KEY": "eleven-key"}, "ELEVEN_API_KEY"),
    ],
)
def test_elevenlabs_probe_checks_either_single_key_name(values, used):
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        return_value=Mock(status_code=401, content=b'{"detail":"invalid"}'),
    ) as direct:
        (batch_result,) = probe_all(values)
        direct_result = probe("elevenlabs", values)

    assert direct.call_count == 2
    for result in (batch_result, direct_result):
        assert result.ok is False
        assert result.rejected is True
        assert result.retryable is False
        assert result.reason_code == "auth_rejected"
        assert result.aliases == (used,)
        assert result.message == f"ElevenLabs rejected {used} (HTTP 401)"


def test_elevenlabs_probe_ignores_blank_or_missing_keys():
    assert not PROVIDER_PROBES["elevenlabs"].applies({})
    assert not PROVIDER_PROBES["elevenlabs"].applies({"ELEVEN_API_KEY": "  "})
    assert not PROVIDER_PROBES["elevenlabs"].applies(
        {"ELEVENLABS_API_KEY": "  ", "ELEVEN_API_KEY": ""}
    )
    assert not PROVIDER_PROBES["livekit"].applies(
        {"LIVEKIT_URL": "wss://x", "LIVEKIT_API_KEY": "k"}
    )
    with patch(
        "simulate.services.harness_credential_probes.requests.request"
    ) as direct:
        assert probe_all({"ELEVENLABS_API_KEY": "  ", "ELEVEN_API_KEY": ""}) == []
    direct.assert_not_called()


@pytest.mark.parametrize(
    ("values", "used", "expected_key"),
    [
        (
            {"ELEVENLABS_API_KEY": "main", "ELEVEN_API_KEY": "   "},
            "ELEVENLABS_API_KEY",
            "main",
        ),
        (
            {"ELEVENLABS_API_KEY": "   ", "ELEVEN_API_KEY": "alt"},
            "ELEVEN_API_KEY",
            "alt",
        ),
    ],
)
def test_elevenlabs_probe_skips_blank_sibling_alias(values, used, expected_key):
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        return_value=Mock(status_code=200, content=b"{}"),
    ) as direct:
        (result,) = probe_all(values)

    assert direct.call_count == 1
    assert direct.call_args.kwargs["headers"]["xi-api-key"] == expected_key
    assert result.ok is True
    assert result.aliases == (used,)
    assert result.message == f"ElevenLabs accepted {used}"


@pytest.mark.parametrize(
    ("statuses", "expected_aliases", "expected_message"),
    [
        (
            (200, 401),
            ("ELEVEN_API_KEY",),
            "ElevenLabs rejected ELEVEN_API_KEY (HTTP 401)",
        ),
        (
            (401, 200),
            ("ELEVENLABS_API_KEY",),
            "ElevenLabs rejected ELEVENLABS_API_KEY (HTTP 401)",
        ),
        (
            (401, 401),
            ("ELEVENLABS_API_KEY", "ELEVEN_API_KEY"),
            "ElevenLabs rejected ELEVENLABS_API_KEY (HTTP 401); "
            "ElevenLabs rejected ELEVEN_API_KEY (HTTP 401)",
        ),
    ],
)
def test_elevenlabs_distinct_keys_report_each_rejected_alias(
    monkeypatch, statuses, expected_aliases, expected_message
):
    from simulate.services import harness_agent_versions

    values = {"ELEVENLABS_API_KEY": "main", "ELEVEN_API_KEY": "other"}
    specs = {"main": statuses[0], "other": statuses[1]}
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        side_effect=_elevenlabs_by_key(specs),
    ) as direct:
        (result,) = probe_all(values)
        direct_result = probe("elevenlabs", values)

    assert direct.call_count == 4
    for outcome in (result, direct_result):
        assert outcome.ok is False
        assert outcome.rejected is True
        assert outcome.retryable is False
        assert outcome.unverified is False
        assert outcome.reason_code == "auth_rejected"
        assert outcome.aliases == expected_aliases
        assert outcome.message == expected_message

    monkeypatch.setattr(harness_agent_versions, "_probe_values", probe_all)
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        side_effect=_elevenlabs_by_key(specs),
    ):
        assert rejected_value_names(values) == sorted(expected_aliases)


@pytest.mark.parametrize(
    ("status", "body", "ok", "rejected", "reason_code", "expected_snippet"),
    [
        (
            200,
            b"{}",
            True,
            False,
            "",
            "ElevenLabs accepted ELEVENLABS_API_KEY + ELEVEN_API_KEY",
        ),
        (
            401,
            b'{"detail":"invalid"}',
            False,
            True,
            "auth_rejected",
            "ElevenLabs rejected ELEVENLABS_API_KEY + ELEVEN_API_KEY (HTTP 401)",
        ),
        (
            401,
            jsonlib.dumps(ELEVENLABS_NO_USER_READ).encode(),
            True,
            False,
            "",
            "ElevenLabs recognised ELEVENLABS_API_KEY + ELEVEN_API_KEY, "
            "but the key lacks permission for this check (HTTP 401); treated as valid",
        ),
    ],
)
def test_shared_elevenlabs_key_probes_once_and_names_both_aliases(
    status, body, ok, rejected, reason_code, expected_snippet
):
    values = {"ELEVENLABS_API_KEY": " one-key ", "ELEVEN_API_KEY": "one-key"}
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        return_value=Mock(status_code=status, content=body),
    ) as direct:
        (batch_result,) = probe_all(values)

    assert direct.call_count == 1
    assert direct.call_args.kwargs["headers"]["xi-api-key"] == "one-key"
    assert batch_result.ok is ok
    assert batch_result.rejected is rejected
    assert batch_result.reason_code == reason_code
    assert batch_result.aliases == ("ELEVENLABS_API_KEY", "ELEVEN_API_KEY")
    assert batch_result.message == expected_snippet

    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        return_value=Mock(status_code=status, content=body),
    ) as direct_single:
        direct_result = probe("elevenlabs", values)

    assert direct_single.call_count == 1
    assert direct_result == batch_result


@pytest.mark.parametrize(
    ("main_spec", "other_spec"),
    [
        (200, "scoped"),
        ("scoped", 200),
        ("scoped", "scoped"),
    ],
)
def test_elevenlabs_distinct_keys_treat_scoped_missing_permissions_as_valid(
    main_spec, other_spec
):
    values = {"ELEVENLABS_API_KEY": "main", "ELEVEN_API_KEY": "other"}
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        side_effect=_elevenlabs_by_key({"main": main_spec, "other": other_spec}),
    ):
        (result,) = probe_all(values)

    assert result.ok is True
    assert result.rejected is False
    assert result.retryable is False
    assert result.aliases == ("ELEVENLABS_API_KEY", "ELEVEN_API_KEY")
    assert "ELEVENLABS_API_KEY" in result.message
    assert "ELEVEN_API_KEY" in result.message
    assert "lacks permission for this check (HTTP 401)" in result.message


@pytest.mark.parametrize(
    (
        "main_spec",
        "other_spec",
        "expected_aliases",
        "expected_rejected",
        "expected_retryable",
        "expected_reason",
        "expected_fragments",
    ),
    [
        (
            200,
            500,
            ("ELEVEN_API_KEY",),
            False,
            True,
            "provider_error",
            ("ElevenLabs returned HTTP 500; try again",),
        ),
        (
            200,
            "connection_error",
            ("ELEVEN_API_KEY",),
            False,
            True,
            "unreachable",
            ("Couldn't reach ElevenLabs (ConnectionError); try again",),
        ),
        (
            401,
            "connection_error",
            ("ELEVENLABS_API_KEY",),
            True,
            False,
            "auth_rejected",
            (
                "ElevenLabs rejected ELEVENLABS_API_KEY (HTTP 401)",
                "Couldn't reach ElevenLabs (ConnectionError); try again",
            ),
        ),
        (
            "connection_error",
            401,
            ("ELEVEN_API_KEY",),
            True,
            False,
            "auth_rejected",
            (
                "Couldn't reach ElevenLabs (ConnectionError); try again",
                "ElevenLabs rejected ELEVEN_API_KEY (HTTP 401)",
            ),
        ),
        (
            401,
            500,
            ("ELEVENLABS_API_KEY",),
            True,
            False,
            "auth_rejected",
            (
                "ElevenLabs rejected ELEVENLABS_API_KEY (HTTP 401)",
                "ElevenLabs returned HTTP 500; try again",
            ),
        ),
        (
            "connection_error",
            "connection_error",
            ("ELEVENLABS_API_KEY", "ELEVEN_API_KEY"),
            False,
            True,
            "unreachable",
            ("Couldn't reach ElevenLabs (ConnectionError); try again",),
        ),
    ],
    ids=[
        "200-and-500",
        "200-and-connection-error",
        "401-and-connection-error",
        "connection-error-and-401",
        "401-and-500",
        "connection-error-and-connection-error",
    ],
)
def test_elevenlabs_distinct_keys_aggregate_mixed_and_retryable_failures(
    main_spec,
    other_spec,
    expected_aliases,
    expected_rejected,
    expected_retryable,
    expected_reason,
    expected_fragments,
):
    values = {"ELEVENLABS_API_KEY": "main", "ELEVEN_API_KEY": "other"}
    specs = {"main": main_spec, "other": other_spec}
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        side_effect=_elevenlabs_by_key(specs),
    ):
        (batch_result,) = probe_all(values)
        direct_result = probe("elevenlabs", values)

    for result in (batch_result, direct_result):
        assert result.ok is False
        assert result.rejected is expected_rejected
        assert result.retryable is expected_retryable
        assert result.unverified is False
        assert result.reason_code == expected_reason
        assert result.aliases == expected_aliases
        assert result.message == "; ".join(expected_fragments)


def test_elevenlabs_distinct_keys_run_concurrently_as_sole_provider():
    barrier = threading.Barrier(2, timeout=2.0)
    seen: list[str] = []
    lock = threading.Lock()

    def concurrent_request(_method, _url, *, headers, **_kwargs):
        with lock:
            seen.append(headers["xi-api-key"])
        barrier.wait()
        return Mock(status_code=200, content=b"{}")

    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        side_effect=concurrent_request,
    ):
        (result,) = probe_all({"ELEVENLABS_API_KEY": "main", "ELEVEN_API_KEY": "other"})

    assert result.ok is True
    assert result.aliases == ("ELEVENLABS_API_KEY", "ELEVEN_API_KEY")
    assert set(seen) == {"main", "other"}


def test_elevenlabs_timeout_preserves_alternate_alias():
    release = threading.Event()

    def hang_on_slow(name, values):
        key = values["ELEVENLABS_API_KEY"]
        if key == "slow":
            release.wait(timeout=5.0)
        if key == "bad":
            return ProbeResult(
                name,
                "ElevenLabs",
                ("ELEVENLABS_API_KEY",),
                False,
                "ElevenLabs rejected ELEVENLABS_API_KEY (HTTP 401)",
                rejected=True,
                reason_code="auth_rejected",
            )
        if key == "server_error":
            return ProbeResult(
                name,
                "ElevenLabs",
                ("ELEVENLABS_API_KEY",),
                False,
                "ElevenLabs returned HTTP 500; try again",
                retryable=True,
                reason_code="provider_error",
            )
        return ProbeResult(
            name,
            "ElevenLabs",
            ("ELEVENLABS_API_KEY",),
            True,
            "ElevenLabs accepted ELEVENLABS_API_KEY",
        )

    try:
        with (
            patch(
                "simulate.services.harness_credential_probes.PROBE_ALL_BUDGET_SECONDS",
                0.05,
            ),
            patch(
                "simulate.services.harness_credential_probes.probe",
                side_effect=hang_on_slow,
            ),
        ):
            (sole_alt,) = probe_all({"ELEVEN_API_KEY": "slow"})
            (ok_and_timeout,) = probe_all(
                {"ELEVENLABS_API_KEY": "good", "ELEVEN_API_KEY": "slow"}
            )
            (rejected_and_timeout,) = probe_all(
                {"ELEVENLABS_API_KEY": "bad", "ELEVEN_API_KEY": "slow"}
            )
            (timeout_and_500,) = probe_all(
                {"ELEVENLABS_API_KEY": "slow", "ELEVEN_API_KEY": "server_error"}
            )
            (server_error_and_timeout,) = probe_all(
                {"ELEVENLABS_API_KEY": "server_error", "ELEVEN_API_KEY": "slow"}
            )
    finally:
        release.set()

    assert sole_alt.ok is False
    assert sole_alt.retryable is True
    assert sole_alt.rejected is False
    assert sole_alt.aliases == ("ELEVEN_API_KEY",)
    assert sole_alt.message == "ElevenLabs did not answer in time; try again"

    assert ok_and_timeout.ok is False
    assert ok_and_timeout.retryable is True
    assert ok_and_timeout.rejected is False
    assert ok_and_timeout.aliases == ("ELEVEN_API_KEY",)
    assert ok_and_timeout.message == "ElevenLabs did not answer in time; try again"

    assert rejected_and_timeout.ok is False
    assert rejected_and_timeout.rejected is True
    assert rejected_and_timeout.retryable is False
    assert rejected_and_timeout.reason_code == "auth_rejected"
    assert rejected_and_timeout.aliases == ("ELEVENLABS_API_KEY",)
    assert rejected_and_timeout.message == (
        "ElevenLabs rejected ELEVENLABS_API_KEY (HTTP 401); "
        "ElevenLabs did not answer in time; try again"
    )

    for transient in (timeout_and_500, server_error_and_timeout):
        assert transient.ok is False
        assert transient.retryable is True
        assert transient.rejected is False
        assert transient.unverified is False
        assert transient.reason_code == "provider_error"
        assert transient.aliases == ("ELEVENLABS_API_KEY", "ELEVEN_API_KEY")
    assert timeout_and_500.message == (
        "ElevenLabs did not answer in time; try again; "
        "ElevenLabs returned HTTP 500; try again"
    )
    assert server_error_and_timeout.message == (
        "ElevenLabs returned HTTP 500; try again; "
        "ElevenLabs did not answer in time; try again"
    )


def test_elevenlabs_merge_preserves_unverified_when_only_failed_outcome_is_unverified():
    def fake_probe(name, values):
        key = values["ELEVENLABS_API_KEY"]
        if key == "unverified":
            return ProbeResult(
                name,
                "ElevenLabs",
                ("ELEVENLABS_API_KEY",),
                False,
                "ElevenLabs could not verify ELEVENLABS_API_KEY",
                unverified=True,
            )
        if key == "bad":
            return ProbeResult(
                name,
                "ElevenLabs",
                ("ELEVENLABS_API_KEY",),
                False,
                "ElevenLabs rejected ELEVENLABS_API_KEY (HTTP 401)",
                rejected=True,
                reason_code="auth_rejected",
            )
        return ProbeResult(
            name,
            "ElevenLabs",
            ("ELEVENLABS_API_KEY",),
            True,
            "ElevenLabs accepted ELEVENLABS_API_KEY",
        )

    with patch(
        "simulate.services.harness_credential_probes.probe",
        side_effect=fake_probe,
    ):
        (ok_and_unverified,) = probe_all(
            {"ELEVENLABS_API_KEY": "good", "ELEVEN_API_KEY": "unverified"}
        )
        (rejected_and_unverified,) = probe_all(
            {"ELEVENLABS_API_KEY": "bad", "ELEVEN_API_KEY": "unverified"}
        )

    assert ok_and_unverified.ok is False
    assert ok_and_unverified.unverified is True
    assert ok_and_unverified.rejected is False
    assert ok_and_unverified.retryable is False
    assert ok_and_unverified.aliases == ("ELEVEN_API_KEY",)
    assert ok_and_unverified.message == "ElevenLabs could not verify ELEVEN_API_KEY"

    assert rejected_and_unverified.ok is False
    assert rejected_and_unverified.rejected is True
    assert rejected_and_unverified.unverified is False
    assert rejected_and_unverified.retryable is False
    assert rejected_and_unverified.reason_code == "auth_rejected"
    assert rejected_and_unverified.aliases == ("ELEVENLABS_API_KEY",)


def test_a_rejected_alternate_elevenlabs_name_is_named(monkeypatch):
    from simulate.services import harness_agent_versions

    monkeypatch.setattr(harness_agent_versions, "_probe_values", probe_all)
    with patch(
        "simulate.services.harness_credential_probes.requests.request",
        return_value=Mock(status_code=401, content=b'{"detail":"invalid"}'),
    ):
        rejected = rejected_value_names(
            {"ELEVEN_API_KEY": "k"}, among=["ELEVEN_API_KEY"]
        )

    assert rejected == ["ELEVEN_API_KEY"]


def test_a_google_generative_ai_key_is_probed_as_a_gemini_key(provider_request):
    (result,) = probe_all({"GOOGLE_GENERATIVE_AI_API_KEY": "k"})

    assert result.ok is True
    assert result.label == "Gemini"
    assert result.aliases == ("GOOGLE_GENERATIVE_AI_API_KEY",)
    assert provider_request.call_args.args == (
        "GET",
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
    )
    assert provider_request.call_args.kwargs["headers"] == {"x-goog-api-key": "k"}


@pytest.mark.usefixtures("gateway_dns")
def test_each_google_key_is_probed_at_its_own_base(provider_request):
    results = probe_all(
        {
            "GEMINI_API_KEY": "direct-key",
            "GOOGLE_GENERATIVE_AI_API_KEY": "gateway-key",
            "GOOGLE_GENERATIVE_AI_BASE_URL": "https://gateway.example.com/v1beta",
        }
    )

    assert [result.aliases for result in results] == [
        ("GEMINI_API_KEY",),
        ("GOOGLE_GENERATIVE_AI_API_KEY",),
    ]
    assert {
        call.kwargs["headers"]["x-goog-api-key"]: call.args[1]
        for call in provider_request.call_args_list
    } == {
        "direct-key": (
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
        ),
        "gateway-key": "https://gateway.example.com/v1beta/models?pageSize=1",
    }


@pytest.mark.usefixtures("gateway_dns")
def test_a_google_generative_ai_gateway_without_model_list_is_asked_to_generate(
    provider_request,
):
    from simulate.services.harness_credential_probes import GEMINI_FALLBACK_MODEL

    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(
            status_code=400,
            json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
        ),
        Mock(status_code=401),
    ]

    (result,) = probe_all(
        {
            "GOOGLE_GENERATIVE_AI_API_KEY": "gateway-key",
            "GOOGLE_GENERATIVE_AI_BASE_URL": "https://gateway.example.com/v1beta",
        }
    )

    assert result.ok is True
    assert provider_request.call_args_list[1].args == (
        "POST",
        f"https://gateway.example.com/v1beta/models/{GEMINI_FALLBACK_MODEL}:generateContent",
    )


GOOGLE_GENERATIVE_AI_GATEWAY = {
    "GOOGLE_GENERATIVE_AI_API_KEY": "gateway-key",
    "GOOGLE_GENERATIVE_AI_BASE_URL": "https://gateway.example.com/v1beta",
}


@pytest.mark.usefixtures("gateway_dns")
def test_a_google_generative_ai_gateway_is_checked_with_a_key_no_provider_issues(
    provider_request,
):
    from simulate.services.harness_credential_probes import INVALID_PROBE_KEY

    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(
            status_code=400,
            json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
        ),
        _google_error("API_KEY_INVALID"),
    ]

    result = probe("google_generative_ai", GOOGLE_GENERATIVE_AI_GATEWAY)

    assert result.ok is True
    assert result.rejected is False
    assert (
        provider_request.call_args_list[2].kwargs["headers"]["x-goog-api-key"]
        == INVALID_PROBE_KEY
    )


@pytest.mark.usefixtures("gateway_dns")
def test_a_google_generative_ai_key_answered_api_key_invalid_is_rejected(
    provider_request,
):
    provider_request.return_value = _google_error("API_KEY_INVALID")

    result = probe("google_generative_ai", GOOGLE_GENERATIVE_AI_GATEWAY)

    assert result.ok is False
    assert result.rejected is True
    assert provider_request.call_count == 1


@pytest.mark.usefixtures("gateway_dns")
def test_a_refused_google_generative_ai_base_is_not_called(provider_request):
    result = probe(
        "google_generative_ai",
        {
            "GOOGLE_GENERATIVE_AI_API_KEY": "k",
            "GOOGLE_GENERATIVE_AI_BASE_URL": "https://metadata.example.com",
        },
    )

    assert result.ok is False
    assert result.rejected is False
    assert result.aliases == ("GOOGLE_GENERATIVE_AI_BASE_URL",)
    provider_request.assert_not_called()


@pytest.mark.usefixtures("gateway_dns")
def test_google_generative_ai_gateway_retries_prefixed_model_on_404(provider_request):
    from simulate.services.harness_credential_probes import INVALID_PROBE_KEY

    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        Mock(
            status_code=400,
            json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
        ),
        Mock(status_code=401),
    ]

    result = probe(
        "google_generative_ai",
        {
            **GOOGLE_GENERATIVE_AI_GATEWAY,
            "GEMINI_MODEL": "vertex_ai/gemini-3.7-flash",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_args_list[2].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/vertex_ai/gemini-3.7-flash:generateContent",
    )
    assert provider_request.call_args_list[3].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/vertex_ai/gemini-3.7-flash:generateContent",
    )
    assert (
        provider_request.call_args_list[3].kwargs["headers"]["x-goog-api-key"]
        == INVALID_PROBE_KEY
    )


@pytest.mark.usefixtures("gateway_dns")
def test_google_generative_ai_gateway_passes_on_404_when_invalid_key_is_rejected(
    provider_request,
):
    provider_request.side_effect = [
        Mock(status_code=404),
        Mock(status_code=404),
        Mock(status_code=401),
    ]

    result = probe("google_generative_ai", GOOGLE_GENERATIVE_AI_GATEWAY)

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 3


def test_custom_base_request_sets_default_user_agent_and_bounded_error_body_read():
    from simulate.services.harness_credential_probes import (
        _PROBE_USER_AGENT,
        SCOPE_BODY_BYTES,
        _request,
    )
    from tfc.utils.ssrf_guard import SsrfResponse

    fake_resp = SsrfResponse(
        200, {}, b"{}", "https://gateway.example.com/v1beta/models"
    )
    with patch(
        "simulate.services.harness_credential_probes.safe_fetch", return_value=fake_resp
    ) as fetch:
        _request(
            "GET",
            "https://gateway.example.com/v1beta/models?pageSize=1",
            base_name="GOOGLE_GEMINI_BASE_URL",
            headers={"x-goog-api-key": "k"},
            timeout=5,
        )
        assert fetch.call_args.kwargs["headers"]["User-Agent"] == _PROBE_USER_AGENT
        assert fetch.call_args.kwargs["read_error_body_max_bytes"] == SCOPE_BODY_BYTES

        _request(
            "GET",
            "https://gateway.example.com/v1beta/models?pageSize=1",
            base_name="GOOGLE_GEMINI_BASE_URL",
            headers={"x-goog-api-key": "k", "user-agent": "custom-agent/2.0"},
            timeout=5,
        )
        assert fetch.call_args.kwargs["headers"]["user-agent"] == "custom-agent/2.0"
        assert "User-Agent" not in fetch.call_args.kwargs["headers"]


def test_direct_google_gemini_403_remains_auth_rejected(provider_request):
    provider_request.return_value = Mock(status_code=403, headers={}, content=b"")

    result = probe("gemini", {"GEMINI_API_KEY": "bad-direct-key"})

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert provider_request.call_count == 1


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_custom_base_403_on_models_falls_back_to_generate_content(
    provider_request,
):
    provider_request.side_effect = [
        Mock(status_code=403, headers={}, content=b""),
        Mock(status_code=200, headers={}, content=b"{}"),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 2
    assert provider_request.call_args_list[1].args[0] == "POST"
    assert ":generateContent" in provider_request.call_args_list[1].args[1]


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_custom_base_403_on_models_and_400_fallback_uses_invalid_key_control(
    provider_request,
):
    provider_request.side_effect = [
        Mock(status_code=403, headers={}, content=b""),
        Mock(
            status_code=400,
            headers={},
            json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
        ),
        Mock(status_code=401, headers={}, content=b""),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 3


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_custom_base_403_on_bare_model_retries_prefixed_model_before_refusal(
    provider_request,
):
    provider_request.side_effect = [
        Mock(status_code=403, headers={}, content=b""),
        Mock(
            status_code=403,
            headers={},
            content=b'{"error":{"code":"model_not_permitted"}}',
        ),
        Mock(status_code=200, headers={}, content=b"{}"),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GEMINI_MODEL": "vertex_ai/gemini-3.8-flash",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 3
    assert provider_request.call_args_list[1].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/gemini-3.8-flash:generateContent",
    )
    assert provider_request.call_args_list[2].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/vertex_ai/gemini-3.8-flash:generateContent",
    )


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_custom_base_403_on_both_bare_and_prefixed_rejects_and_logs_safe_diagnostics(
    provider_request,
):
    from tfc.utils.ssrf_guard import SsrfResponse

    denied = SsrfResponse(
        403,
        {"Content-Type": "application/json; charset=utf-8"},
        b'{"error":{"code":"key_scope_denied","status":"PERMISSION_DENIED","message":"secret-token-leak"}}',
        "https://gateway.example.com/v1beta/models/vertex_ai/gemini-3.8-flash:generateContent",
    )
    provider_request.side_effect = [denied, denied, denied]

    with patch("simulate.services.harness_credential_probes.logger") as mock_logger:
        result = probe(
            "gemini",
            {
                "GEMINI_API_KEY": "scoped-key",
                "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
                "GEMINI_MODEL": "vertex_ai/gemini-3.8-flash",
            },
        )

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert provider_request.call_count == 3
    rejected_calls = [
        call
        for call in mock_logger.warning.call_args_list
        if call.args and call.args[0] == "credential_probe_rejected"
    ]
    assert len(rejected_calls) == 1
    kwargs = rejected_calls[0].kwargs
    assert kwargs["content_type"] == "application/json"
    assert kwargs["error_code"] == "key_scope_denied"
    assert kwargs["error_status"] == "PERMISSION_DENIED"
    assert "secret-token-leak" not in str(kwargs)


@pytest.mark.usefixtures("gateway_dns")
def test_credential_probe_rejected_never_logs_echoed_secret_in_error_code(
    provider_request,
):
    from tfc.utils.ssrf_guard import SsrfResponse

    submitted_key = "AIzaSyEchoedSecretKey1234567890"
    echoed = SsrfResponse(
        403,
        {"Content-Type": "application/json"},
        f'{{"error":{{"code":"{submitted_key}","status":"PERMISSION_DENIED"}}}}'.encode(),
        "https://gateway.example.com/v1beta/models/gemini-3.8-flash:generateContent",
    )
    provider_request.side_effect = [echoed, echoed]

    with patch("simulate.services.harness_credential_probes.logger") as mock_logger:
        result = probe(
            "gemini",
            {
                "GEMINI_API_KEY": submitted_key,
                "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            },
        )

    assert result.ok is False
    assert result.rejected is True
    rejected_calls = [
        call
        for call in mock_logger.warning.call_args_list
        if call.args and call.args[0] == "credential_probe_rejected"
    ]
    assert len(rejected_calls) == 1
    kwargs = rejected_calls[0].kwargs
    assert "error_code" not in kwargs
    assert kwargs["error_status"] == "PERMISSION_DENIED"
    assert submitted_key not in str(kwargs)


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize("fallback_status", [404, 400])
def test_gemini_control_returning_403_does_not_false_positive_pass(
    provider_request, fallback_status
):
    fallback_resp = (
        Mock(
            status_code=400,
            headers={},
            json=Mock(return_value={"error": {"status": "INVALID_ARGUMENT"}}),
        )
        if fallback_status == 400
        else Mock(status_code=404, headers={}, content=b"")
    )
    provider_request.side_effect = [
        Mock(status_code=403, headers={}, content=b""),
        fallback_resp,
        Mock(status_code=403, headers={}, content=b"<html>WAF blocked</html>"),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is False
    assert result.rejected is False


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            b'{"error":{"code":403,"message":"model \\"vertex_ai/gemini-2.5-flash\\" is not available for this API key","status":"PERMISSION_DENIED"}}',
            id="agentcc-handlers-lowercase-escaped-quotes",
        ),
        pytest.param(
            b'{"error":{"message":"Model \\"gemini-2.5-flash\\" is not available for this API key. Available groups: default: gemini-3.7-flash","type":"permission_error","code":"permission_denied"}}',
            id="agentcc-access-groups",
        ),
        pytest.param(
            b'{"error":{"message":"Model \\"team-model\\" is routed to a model that is not available for this API key.","code":"permission_denied"}}',
            id="agentcc-routed-model-acl",
        ),
        pytest.param(
            b'{"error":{"code":"model_not_permitted","message":"API key does not have access to model: vertex_ai/gemini-3.7-flash"}}',
            id="agentcc-auth-plugin-model-not-permitted",
        ),
        pytest.param(
            b'{"error":{"message":"API key does not have access to model: vertex_ai/gemini-3.7-flash (it is routed to a model the key may not use)"}}',
            id="agentcc-auth-plugin-message-only",
        ),
        pytest.param(
            b'{"error":{"message":"model \\"gemini-2.5-flash\\" is not available for this API key on Future AGI credits: plan limit"}}',
            id="agentcc-managed-router-refusal",
        ),
        pytest.param(
            b'{"error":{"message":"Key not allowed to access model gemini-3.7-flash"}}',
            id="litellm-not-allowed-to-access-model",
        ),
        pytest.param(
            b'model "gemini-2.5-flash" is not available for this API key',
            id="plain-text-proxy-refusal",
        ),
        pytest.param(
            b'{"error":{"code":403,"message":"model \\"vertex_ai/gemini-2.5-flash\\" is not available for this API key","padding":"'
            + b"x" * 4200,
            id="truncated-4k-json-ssrf-response",
        ),
    ],
)
@pytest.mark.parametrize("control_kind", ["http_401", "api_key_invalid"])
def test_gemini_custom_base_model_scoped_403_passes_when_invalid_key_control_refused(
    provider_request, body, control_kind
):
    from simulate.services.harness_credential_probes import INVALID_PROBE_KEY
    from tfc.utils.ssrf_guard import SsrfResponse

    model_denied = SsrfResponse(
        403,
        {"Content-Type": "application/json"},
        body,
        "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
    )
    control_resp = (
        SsrfResponse(
            401,
            {"Content-Type": "application/json"},
            b'{"error":{"code":"invalid_api_key"}}',
            "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
        )
        if control_kind == "http_401"
        else _google_error("API_KEY_INVALID")
    )
    provider_request.side_effect = [
        SsrfResponse(404, {}, b"", "https://gateway.example.com/v1beta/models"),
        model_denied,
        control_resp,
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "model-scoped-valid-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GOOGLE_GENAI_MODEL": "gemini-2.5-flash",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert "lacks permission for this check (HTTP 403)" in result.message
    assert provider_request.call_count == 3
    assert provider_request.call_args_list[1].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
    )
    assert provider_request.call_args_list[2].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
    )
    assert (
        provider_request.call_args_list[2].kwargs["headers"]["x-goog-api-key"]
        == INVALID_PROBE_KEY
    )


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_custom_base_model_scoped_403_handles_mock_content_response(
    provider_request,
):
    provider_request.side_effect = [
        Mock(status_code=404, content=b""),
        Mock(
            status_code=403,
            headers={},
            content=b'{"error":{"code":403,"message":"model \\"gemini-2.5-flash\\" is not available for this API key","status":"PERMISSION_DENIED"}}',
        ),
        Mock(status_code=401, headers={}, content=b""),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "model-scoped-valid-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GOOGLE_GENAI_MODEL": "gemini-2.5-flash",
        },
    )

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 3


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("provider", "values", "expected_prefixed_url"),
    [
        (
            "gemini",
            {
                "GEMINI_API_KEY": "model-scoped-valid-key",
                "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
                "GOOGLE_GENAI_MODEL": "vertex_ai/gemini-2.5-flash",
            },
            "https://gateway.example.com/v1beta/models/vertex_ai/gemini-2.5-flash:generateContent",
        ),
        (
            "google_generative_ai",
            {
                **GOOGLE_GENERATIVE_AI_GATEWAY,
                "GOOGLE_GENERATIVE_AI_MODEL": "vertex_ai/gemini-2.5-flash",
            },
            "https://gateway.example.com/v1beta/models/vertex_ai/gemini-2.5-flash:generateContent",
        ),
    ],
)
def test_gemini_and_google_generative_ai_prefixed_model_scoped_403_uses_prefixed_control(
    provider_request, provider, values, expected_prefixed_url
):
    from simulate.services.harness_credential_probes import INVALID_PROBE_KEY
    from tfc.utils.ssrf_guard import SsrfResponse

    prefixed_denied = SsrfResponse(
        403,
        {"Content-Type": "application/json"},
        b'{"error":{"code":403,"message":"model \\"vertex_ai/gemini-2.5-flash\\" is not available for this API key","status":"PERMISSION_DENIED"}}',
        expected_prefixed_url,
    )
    provider_request.side_effect = [
        SsrfResponse(404, {}, b"", "https://gateway.example.com/v1beta/models"),
        SsrfResponse(
            404,
            {},
            b"",
            "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
        ),
        prefixed_denied,
        SsrfResponse(401, {}, b"", expected_prefixed_url),
    ]

    result = probe(provider, values)

    assert result.ok is True
    assert result.rejected is False
    assert provider_request.call_count == 4
    assert provider_request.call_args_list[2].args == ("POST", expected_prefixed_url)
    assert provider_request.call_args_list[3].args == ("POST", expected_prefixed_url)
    assert (
        provider_request.call_args_list[3].kwargs["headers"]["x-goog-api-key"]
        == INVALID_PROBE_KEY
    )


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize("control_status", [403, 404, 400, 200])
def test_gemini_model_scoped_403_fails_closed_when_invalid_key_control_not_refused(
    provider_request, control_status
):
    from tfc.utils.ssrf_guard import SsrfResponse

    model_denied = SsrfResponse(
        403,
        {"Content-Type": "application/json"},
        b'{"error":{"code":403,"message":"model \\"gemini-2.5-flash\\" is not available for this API key","status":"PERMISSION_DENIED"}}',
        "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
    )
    provider_request.side_effect = [
        SsrfResponse(404, {}, b"", "https://gateway.example.com/v1beta/models"),
        model_denied,
        SsrfResponse(
            control_status,
            {"Content-Type": "application/json"},
            b'{"error":{"message":"model \\"gemini-2.5-flash\\" is not available for this API key"}}',
            "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
        ),
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "bad-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GOOGLE_GENAI_MODEL": "gemini-2.5-flash",
        },
    )

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert provider_request.call_count == 3


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            b'{"error":{"code":403,"message":"provider \\"gemini\\" is not available for this API key","status":"PERMISSION_DENIED"}}',
            id="provider-named-unavailable",
        ),
        pytest.param(
            b'{"error":{"code":403,"message":"provider is not available for this API key","status":"PERMISSION_DENIED"}}',
            id="provider-generic-unavailable",
        ),
        pytest.param(
            b'{"error":{"code":"provider_model_not_permitted","message":"provider disabled"}}',
            id="provider-model-not-permitted-code",
        ),
        pytest.param(
            b'{"error":{"code":"key_disabled","message":"API key has been revoked"}}',
            id="key-disabled-revoked",
        ),
        pytest.param(
            b"<html>403 Forbidden - WAF blocked</html>",
            id="waf-html-403",
        ),
        pytest.param(b"", id="empty-403-body"),
    ],
)
def test_gemini_custom_base_non_model_403_rejects_without_calling_control(
    provider_request, body
):
    from tfc.utils.ssrf_guard import SsrfResponse

    denied = SsrfResponse(
        403,
        {"Content-Type": "application/json"},
        body,
        "https://gateway.example.com/v1beta/models/gemini-3.7-flash:generateContent",
    )
    provider_request.side_effect = [
        SsrfResponse(404, {}, b"", "https://gateway.example.com/v1beta/models"),
        denied,
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "revoked-or-blocked-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        },
    )

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert provider_request.call_count == 2


def test_direct_google_403_with_model_scope_body_remains_auth_rejected(
    provider_request,
):
    provider_request.return_value = Mock(
        status_code=403,
        headers={},
        content=b'{"error":{"code":403,"message":"model \\"gemini-2.5-flash\\" is not available for this API key"}}',
    )

    result = probe("gemini", {"GEMINI_API_KEY": "bad-direct-key"})

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert provider_request.call_count == 1


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_custom_base_403_with_api_key_invalid_reason_rejects_immediately(
    provider_request,
):
    from tfc.utils.ssrf_guard import SsrfResponse

    bad_key_403 = SsrfResponse(
        403,
        {"Content-Type": "application/json"},
        b'{"error":{"code":403,"message":"model \\"gemini-2.5-flash\\" is not available for this API key","details":[{"reason":"API_KEY_INVALID"}]}}',
        "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
    )
    provider_request.side_effect = [
        SsrfResponse(404, {}, b"", "https://gateway.example.com/v1beta/models"),
        bad_key_403,
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "bad-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GOOGLE_GENAI_MODEL": "gemini-2.5-flash",
        },
    )

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert provider_request.call_count == 2


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("control_outcome", "expected_reason"),
    [
        (requests.ReadTimeout("timed out"), "unreachable"),
        (Mock(status_code=503, headers={}, content=b""), "provider_error"),
    ],
)
def test_gemini_model_scoped_403_control_transient_error_fails_closed_retryably(
    provider_request, control_outcome, expected_reason
):
    from tfc.utils.ssrf_guard import SsrfResponse

    model_denied = SsrfResponse(
        403,
        {"Content-Type": "application/json"},
        b'{"error":{"code":403,"message":"model \\"gemini-2.5-flash\\" is not available for this API key","status":"PERMISSION_DENIED"}}',
        "https://gateway.example.com/v1beta/models/gemini-2.5-flash:generateContent",
    )
    provider_request.side_effect = [
        SsrfResponse(404, {}, b"", "https://gateway.example.com/v1beta/models"),
        model_denied,
        control_outcome,
    ]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "model-scoped-valid-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "GOOGLE_GENAI_MODEL": "gemini-2.5-flash",
        },
    )

    assert result.ok is False
    assert result.rejected is False
    assert result.retryable is True
    assert result.reason_code == expected_reason
    assert result.aliases == ("GOOGLE_GEMINI_BASE_URL",)


@pytest.mark.usefixtures("gateway_dns")
@pytest.mark.parametrize(
    ("env_name", "configured_value", "expected_model"),
    [
        ("GOOGLE_GENAI_MODEL", "gemini-3.8-flash", "gemini-3.8-flash"),
        ("GOOGLE_GENERATIVE_AI_MODEL", "gemini-2.5-pro", "gemini-2.5-pro"),
        ("GOOGLE_MODEL", "models/gemini-3.7-flash", "gemini-3.7-flash"),
        ("ADK_MODEL", "vertex_ai/gemini-3.7-flash", "gemini-3.7-flash"),
        ("MODEL_NAME", "gemini-3.8-flash", "gemini-3.8-flash"),
        ("LLM_MODEL", "gemini-3.7-flash", "gemini-3.7-flash"),
    ],
)
def test_gemini_gateway_fallback_honors_adk_and_gemini_model_aliases(
    provider_request, env_name, configured_value, expected_model
):
    provider_request.side_effect = [Mock(status_code=404), Mock(status_code=200)]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            env_name: configured_value,
        },
    )

    assert result.ok is True
    assert provider_request.call_args_list[1].args == (
        "POST",
        f"https://gateway.example.com/v1beta/models/{expected_model}:generateContent",
    )


@pytest.mark.usefixtures("gateway_dns")
def test_gemini_gateway_fallback_skips_non_gemini_model_name_for_next_alias(
    provider_request,
):
    provider_request.side_effect = [Mock(status_code=404), Mock(status_code=200)]

    result = probe(
        "gemini",
        {
            "GEMINI_API_KEY": "gateway-key",
            "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
            "MODEL_NAME": "gpt-4o",
            "LLM_MODEL": "openai/vertex_ai/gemini-3.7-flash",
            "MODEL": "gemini-3.8-flash",
        },
    )

    assert result.ok is True
    assert provider_request.call_args_list[1].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/gemini-3.8-flash:generateContent",
    )


@pytest.mark.usefixtures("gateway_dns")
def test_rejected_value_names_preserves_gemini_model_context_aliases(provider_request):
    from simulate.services.harness_credential_probes import probe_all

    provider_request.side_effect = [Mock(status_code=404), Mock(status_code=200)]
    values = {
        "GEMINI_API_KEY": "gateway-key",
        "GOOGLE_GEMINI_BASE_URL": "https://gateway.example.com",
        "GOOGLE_GENAI_MODEL": "gemini-3.8-flash",
    }

    with patch(REAL_PROBES, side_effect=probe_all):
        rejected = rejected_value_names(values, among=["GEMINI_API_KEY"])

    assert rejected == []
    assert provider_request.call_args_list[1].args == (
        "POST",
        "https://gateway.example.com/v1beta/models/gemini-3.8-flash:generateContent",
    )


_AGENTCC_DEFAULT_ENV_VARS = (
    "AGENTCC_DEFAULT_BASE_URL",
    "AGENTCC_DEFAULT_BASE_URL_US",
    "AGENTCC_DEFAULT_BASE_URL_EU",
    "AGENTCC_DEFAULT_BASE_URL_DEV",
    "ALK_HOSTED_AGENTCC_BASE_URL",
    "AGENTCC_GATEWAY_PUBLIC_URL",
    "AGENTCC_BASE_URL",
    "FUTUREAGI_CLOUD_GATEWAY_URL",
)


def _clear_agentcc_default_config(monkeypatch, settings):
    for name in _AGENTCC_DEFAULT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    settings.CLOUD_DEPLOYMENT = ""
    settings.REGION = "us"
    settings.AGENTCC_BASE_URL = ""
    settings.FUTUREAGI_CLOUD_GATEWAY_URL = ""
    for attr in (
        "AGENTCC_DEFAULT_BASE_URL",
        "AGENTCC_DEFAULT_BASE_URL_US",
        "AGENTCC_DEFAULT_BASE_URL_EU",
        "AGENTCC_DEFAULT_BASE_URL_DEV",
        "AGENTCC_DEFAULT_BASE_URLS",
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "AGENTCC_GATEWAY_PUBLIC_URL",
    ):
        setattr(settings, attr, "")


@pytest.mark.parametrize(
    ("cloud_deployment", "expected_host"),
    [
        ("US", "gateway.us.futureagi.com"),
        ("EU", "gateway.eu.futureagi.com"),
        ("DEV", "gateway.dev.futureagi.com"),
    ],
)
def test_agentcc_probe_resolves_separate_us_eu_dev_defaults(
    monkeypatch, settings, provider_request, cloud_deployment, expected_host
):
    from simulate.services.harness_credential_probes import (
        default_agentcc_base_url,
        default_agentcc_host,
    )

    _clear_agentcc_default_config(monkeypatch, settings)
    monkeypatch.setenv(
        "AGENTCC_DEFAULT_BASE_URL_US", "https://gateway.us.futureagi.com"
    )
    monkeypatch.setenv(
        "AGENTCC_DEFAULT_BASE_URL_EU", "https://gateway.eu.futureagi.com"
    )
    monkeypatch.setenv(
        "AGENTCC_DEFAULT_BASE_URL_DEV", "https://gateway.dev.futureagi.com"
    )
    # Keep REGION="us" to prove CLOUD_DEPLOYMENT=DEV/EU still wins over REGION.
    settings.REGION = "us"
    settings.CLOUD_DEPLOYMENT = cloud_deployment
    provider_request.return_value = Mock(status_code=200)

    result = probe("agentcc", {"AGENTCC_API_KEY": "sk-agentcc-valid"})

    assert result.ok is True
    assert default_agentcc_base_url() == f"https://{expected_host}"
    assert default_agentcc_host() == expected_host
    assert provider_request.call_args.args == (
        "GET",
        f"https://{expected_host}/v1/models",
    )


def test_agentcc_probe_uses_region_setting_and_settings_map(
    monkeypatch, settings, provider_request
):
    from simulate.services.harness_credential_probes import default_agentcc_base_url

    _clear_agentcc_default_config(monkeypatch, settings)
    settings.CLOUD_DEPLOYMENT = ""
    settings.REGION = "eu"
    settings.AGENTCC_DEFAULT_BASE_URLS = {
        "us": "https://gateway.us.example.com",
        "eu": "https://gateway.eu.example.com",
        "dev": "https://gateway.dev.example.com",
    }
    provider_request.return_value = Mock(status_code=200)

    result = probe("agentcc", {"AGENTCC_API_KEY": "sk-eu-key"})

    assert result.ok is True
    assert default_agentcc_base_url() == "https://gateway.eu.example.com"
    assert provider_request.call_args.args == (
        "GET",
        "https://gateway.eu.example.com/v1/models",
    )


def test_agentcc_probe_default_fallback_precedence(monkeypatch, settings):
    from simulate.services.harness_credential_probes import default_agentcc_base_url

    _clear_agentcc_default_config(monkeypatch, settings)
    settings.CLOUD_DEPLOYMENT = "DEV"
    assert default_agentcc_base_url() == "https://gateway.futureagi.com"

    settings.FUTUREAGI_CLOUD_GATEWAY_URL = "https://cloud-gw.example.com"
    assert default_agentcc_base_url() == "https://cloud-gw.example.com"

    monkeypatch.setenv("AGENTCC_BASE_URL", "https://env-base.example.com")
    assert default_agentcc_base_url() == "https://env-base.example.com"

    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://public-gw.example.com")
    assert default_agentcc_base_url() == "https://public-gw.example.com"

    monkeypatch.setenv("ALK_HOSTED_AGENTCC_BASE_URL", "https://hosted-gw.example.com")
    assert default_agentcc_base_url() == "https://hosted-gw.example.com"

    monkeypatch.setenv("AGENTCC_DEFAULT_BASE_URL", "https://default-gw.example.com")
    assert default_agentcc_base_url() == "https://default-gw.example.com"

    monkeypatch.setenv("AGENTCC_DEFAULT_BASE_URL_DEV", "https://dev-gw.example.com")
    assert default_agentcc_base_url() == "https://dev-gw.example.com"


def test_agentcc_probe_normalizes_bare_host_dedups_v1_and_skips_invalid(
    monkeypatch, settings, provider_request
):
    from simulate.services.harness_credential_probes import default_agentcc_base_url

    _clear_agentcc_default_config(monkeypatch, settings)
    settings.CLOUD_DEPLOYMENT = "DEV"
    # Invalid / credential-bearing URL is skipped in favor of next valid fallback.
    monkeypatch.setenv(
        "AGENTCC_DEFAULT_BASE_URL_DEV", "https://user:secret@bad.example.com"
    )
    monkeypatch.setenv("ALK_HOSTED_AGENTCC_BASE_URL", "gateway.dev.futureagi.com/v1/")
    provider_request.return_value = Mock(status_code=200)

    result = probe("agentcc", {"AGENTCC_API_KEY": "sk-dev-key"})

    assert result.ok is True
    assert default_agentcc_base_url() == "https://gateway.dev.futureagi.com/v1"
    assert provider_request.call_args.args == (
        "GET",
        "https://gateway.dev.futureagi.com/v1/models",
    )


@pytest.mark.usefixtures("gateway_dns")
def test_agentcc_probe_explicit_base_url_overrides_deployment_default(
    monkeypatch, settings, provider_request
):
    _clear_agentcc_default_config(monkeypatch, settings)
    settings.CLOUD_DEPLOYMENT = "DEV"
    monkeypatch.setenv(
        "AGENTCC_DEFAULT_BASE_URL_DEV", "https://gateway.dev.futureagi.com"
    )
    provider_request.return_value = Mock(status_code=200)

    result = probe(
        "agentcc",
        {
            "AGENTCC_API_KEY": "sk-custom-key",
            "AGENTCC_BASE_URL": "https://gateway.example.com/v1",
        },
    )

    assert result.ok is True
    assert provider_request.call_args.args == (
        "GET",
        "https://gateway.example.com/v1/models",
    )


@pytest.mark.parametrize("status_code", [401, 403])
def test_agentcc_probe_rejection_names_default_probed_host_and_advises_base_url(
    monkeypatch, settings, provider_request, status_code
):
    _clear_agentcc_default_config(monkeypatch, settings)
    settings.CLOUD_DEPLOYMENT = "DEV"
    monkeypatch.setenv(
        "ALK_HOSTED_AGENTCC_BASE_URL", "https://gateway.dev.futureagi.com"
    )
    provider_request.return_value = Mock(status_code=status_code)

    result = probe("agentcc", {"AGENTCC_API_KEY": "sk-secret-value-123"})

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert result.aliases == ("AGENTCC_API_KEY",)
    assert "gateway.dev.futureagi.com" in result.message
    assert "AGENTCC_BASE_URL" in result.message
    assert f"HTTP {status_code}" in result.message
    assert "sk-secret-value-123" not in result.message


@pytest.mark.usefixtures("gateway_dns")
def test_agentcc_probe_rejection_names_explicit_base_host_and_advises_base_url(
    monkeypatch, settings, provider_request
):
    _clear_agentcc_default_config(monkeypatch, settings)
    provider_request.return_value = Mock(status_code=401)

    result = probe(
        "agentcc",
        {
            "AGENTCC_API_KEY": "sk-secret-value-456",
            "AGENTCC_BASE_URL": "https://gateway.example.com/v1",
        },
    )

    assert result.ok is False
    assert result.rejected is True
    assert result.reason_code == "auth_rejected"
    assert result.aliases == ("AGENTCC_API_KEY",)
    assert "gateway.example.com" in result.message
    assert "AGENTCC_BASE_URL" in result.message
    assert "HTTP 401" in result.message
    assert "sk-secret-value-456" not in result.message
