"""The OpenAI preflight probe against an OpenAI-compatible base that has no OpenAI-style model list.

Another vendor's OpenAI-compatible API (for example Anthropic's at https://api.anthropic.com/v1/) answers
``GET /models`` with a request error (400) while serving ``POST /chat/completions``, the call the agent makes.
Preflight must not block a valid key there, and must still fail a key the base rejects. An empty chat body is
refused with a request error (400/422) by some bases whatever the key, so such an answer counts as "accepted" only
when the same call with a key that cannot be valid is refused as a key error; otherwise the key could not be
verified, which never passes.
"""

import threading
from unittest.mock import Mock, patch

import pytest

from simulate.services.harness_credential_probes import (
    INVALID_PROBE_KEY,
    probe,
    probe_all,
)

BASE = {"OPENAI_BASE_URL": "https://compat.example.com/v1/", "OPENAI_API_KEY": "k"}


@pytest.fixture
def compat_dns():
    with patch(
        "simulate.services.harness_credential_probes.ensure_public_http_url",
        return_value=None,
    ):
        yield


def _answers(*statuses):
    return patch(
        "simulate.services.harness_credential_probes._request",
        side_effect=[Mock(status_code=s) for s in statuses],
    )


@pytest.mark.usefixtures("compat_dns")
def test_a_compatible_base_that_serves_the_chat_call_accepts_the_key():
    with _answers(400, 200) as request:
        result = probe("openai", BASE)

    assert result.ok is True
    assert "accepted OPENAI_API_KEY" in result.message
    first, second = request.call_args_list
    assert first.args[:2] == ("GET", "https://compat.example.com/v1/models")
    assert second.args[:2] == ("POST", "https://compat.example.com/v1/chat/completions")
    assert second.kwargs["headers"]["Authorization"] == "Bearer k"


@pytest.mark.usefixtures("compat_dns")
@pytest.mark.parametrize("chat_status", [400, 422])
@pytest.mark.parametrize("control_status", [401, 403])
def test_a_request_error_counts_as_accepted_only_when_an_invalid_key_is_refused(
    chat_status, control_status
):
    with _answers(400, chat_status, control_status) as request:
        result = probe("openai", BASE)

    assert result.ok is True
    assert "accepted OPENAI_API_KEY" in result.message
    control = request.call_args_list[2]
    assert control.args[:2] == (
        "POST",
        "https://compat.example.com/v1/chat/completions",
    )
    assert control.kwargs["headers"]["Authorization"] == f"Bearer {INVALID_PROBE_KEY}"


@pytest.mark.usefixtures("compat_dns")
@pytest.mark.parametrize(
    "control", [400, 422, 404, 200, ConnectionError("reset")], ids=str
)
def test_a_base_that_answers_any_key_alike_cannot_verify_it(control):
    # A bad key answered 400 on both calls must not pass preflight: a paid build would start and fail later.
    answers = [Mock(status_code=400), Mock(status_code=400)]
    answers.append(
        control if isinstance(control, Exception) else Mock(status_code=control)
    )
    with patch(
        "simulate.services.harness_credential_probes._request", side_effect=answers
    ):
        result = probe("openai", BASE)

    assert result.ok is False
    assert "could not verify OPENAI_API_KEY" in result.message
    assert result.as_dict()["unverified"] is True


@pytest.mark.usefixtures("compat_dns")
def test_a_chat_check_that_could_not_run_says_so():
    answers = [Mock(status_code=400), ConnectionError("reset")]
    with patch(
        "simulate.services.harness_credential_probes._request", side_effect=answers
    ):
        result = probe("openai", BASE)

    assert result.ok is False
    assert (
        "chat-call check of OPENAI_API_KEY could not run (ConnectionError)"
        in result.message
    )


@pytest.mark.usefixtures("compat_dns")
def test_a_control_call_past_the_budget_did_not_answer_in_time():
    release = threading.Event()
    answers = iter([Mock(status_code=400), Mock(status_code=400)])

    def slow_control(*_args, **_kwargs):
        answer = next(answers, None)
        if answer is None:
            release.wait(timeout=5.0)
            return Mock(status_code=401)
        return answer

    try:
        with (
            patch(
                "simulate.services.harness_credential_probes.PROBE_ALL_BUDGET_SECONDS",
                0.2,
            ),
            patch(
                "simulate.services.harness_credential_probes._request",
                side_effect=slow_control,
            ) as request,
        ):
            (result,) = probe_all(BASE)
    finally:
        release.set()

    assert request.call_count == 3
    assert result.ok is False
    assert result.rejected is False
    assert result.retryable is True
    assert result.aliases == ("OPENAI_BASE_URL",)
    assert (
        result.message
        == "OpenAI at OPENAI_BASE_URL did not answer in time; check OPENAI_BASE_URL"
    )


@pytest.mark.usefixtures("compat_dns")
@pytest.mark.parametrize("chat_status", [401, 403])
def test_a_compatible_base_still_fails_a_rejected_key(chat_status):
    with _answers(400, chat_status):
        result = probe("openai", BASE)

    assert result.ok is False
    assert f"rejected OPENAI_API_KEY (HTTP {chat_status})" in result.message


@pytest.mark.usefixtures("compat_dns")
def test_a_base_that_serves_neither_call_is_still_the_base_fault():
    with _answers(404, 404):
        result = probe("openai", BASE)

    assert result.ok is False
    assert result.aliases == ("OPENAI_BASE_URL",)


def test_the_openai_api_itself_is_never_asked_twice():
    # Without a configured base a request error from api.openai.com stays a failure: no fallback call.
    with _answers(400) as request:
        result = probe("openai", {"OPENAI_API_KEY": "k"})

    assert result.ok is False
    assert request.call_count == 1


# Below the probe's own request helper: the fallback must actually reach the checked connection. Patching
# `_request` above hid that the helper refused every POST to a configured base, so the fallback never ran
# live (Northwind on Anthropic's OpenAI-compatible API kept failing preflight with the model list's 400).


def _fetches(*statuses):
    return patch(
        "simulate.services.harness_credential_probes.safe_fetch",
        side_effect=[Mock(status_code=s) for s in statuses],
    )


@pytest.mark.usefixtures("compat_dns")
@pytest.mark.parametrize(
    "statuses", [(400, 200), (400, 400, 401)], ids=["served", "control_refused"]
)
def test_the_fallback_post_goes_through_the_checked_connection_with_its_body(statuses):
    with _fetches(*statuses) as fetch:
        result = probe("openai", BASE)

    assert result.ok is True
    first, second = fetch.call_args_list[:2]
    assert (first.kwargs["method"], first.kwargs.get("body")) == ("GET", None)
    assert second.args[0] == "https://compat.example.com/v1/chat/completions"
    assert second.kwargs["method"] == "POST"
    assert second.kwargs["body"] == b"{}"
    assert second.kwargs["headers"]["Content-Type"] == "application/json"
    assert second.kwargs["follow_redirects"] is False


@pytest.mark.usefixtures("compat_dns")
def test_a_rejected_key_on_the_checked_fallback_still_fails():
    with _fetches(400, 401):
        result = probe("openai", BASE)

    assert result.ok is False


def test_the_stored_report_names_an_unverified_key_apart_from_a_rejected_one():
    # The drawer must not tell the user a key it could not check was refused.
    from simulate.services.harness_agent_versions import _report
    from simulate.services.harness_provider import _probe_check

    probes = [
        {
            "aliases": ["OPENAI_API_KEY"],
            "ok": False,
            "unverified": True,
            "message": "could not verify",
        },
        {"aliases": ["ANTHROPIC_API_KEY"], "ok": False, "message": "rejected"},
    ]
    check = _probe_check(
        "credentials_valid",
        "Credentials accepted by provider",
        probes,
        "",
        "Replace {aliases}",
    )
    report = _report([check], [], probes, None)

    assert report["invalid"] == ["ANTHROPIC_API_KEY"]
    assert report["unverified"] == ["OPENAI_API_KEY"]
    assert report["checks"][0]["status"] == "failed"
    assert report["checks"][0]["missing"] == ["ANTHROPIC_API_KEY"]


def _stored(report):
    from simulate.models import HarnessAgentVersionRuntime

    return HarnessAgentVersionRuntime(preflight_report=report)


@pytest.mark.usefixtures("compat_dns")
def test_an_unverified_key_is_never_stored_as_rejected():
    from simulate.services.harness_agent_versions import (
        _report,
        rejected_value_names,
        stored_rejections,
    )

    with _answers(400, 400, 400):
        result = probe("openai", BASE)

    assert result.unverified is True
    assert result.rejected is False
    assert "rejected" not in result.as_dict()
    report = _report([], [], [result.as_dict()], None)
    assert report["unverified"] == ["OPENAI_API_KEY"]
    assert report["rejected"] == []
    assert stored_rejections(_stored(report)) == []
    with patch(
        "simulate.services.harness_agent_versions._probe_values",
        return_value=[result],
    ):
        assert rejected_value_names(BASE) == []


@pytest.mark.usefixtures("compat_dns")
def test_a_key_refused_on_the_fallback_call_is_stored_as_rejected():
    from simulate.services.harness_agent_versions import (
        _report,
        rejected_value_names,
        stored_rejections,
    )

    with _answers(400, 401):
        result = probe("openai", BASE)

    assert result.ok is False
    assert result.rejected is True
    assert result.unverified is False
    assert result.as_dict()["rejected"] is True
    report = _report([], [], [result.as_dict()], None)
    assert report["rejected"] == ["OPENAI_API_KEY"]
    assert report["unverified"] == []
    assert stored_rejections(_stored(report)) == ["OPENAI_API_KEY"]

    seen = []

    def probed(values):
        seen.append(dict(values))
        with _answers(400, 401):
            return [probe("openai", values)]

    with patch(
        "simulate.services.harness_agent_versions._probe_values", side_effect=probed
    ):
        assert rejected_value_names(
            {**BASE, "ANTHROPIC_API_KEY": "a"}, among=["OPENAI_API_KEY"]
        ) == ["OPENAI_API_KEY"]
    assert seen == [BASE]
