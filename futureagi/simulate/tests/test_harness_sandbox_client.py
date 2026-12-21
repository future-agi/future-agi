import hashlib
import io
from types import SimpleNamespace

import pytest

from simulate.services import harness_refusals, harness_sandbox
from simulate.services.harness_refusals import our_side_sentence, refusal_sentence
from simulate.services.harness_sandbox import (
    HarnessSandboxClient,
    HarnessSandboxRejected,
    HarnessSandboxUnavailable,
)

TOKEN = "tok-sentinel-9548"


def _short_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@pytest.fixture
def sandbox(monkeypatch):
    sent = {}

    def respond_with(status_code, detail="refused"):
        def fake_request(method, url, *, headers, timeout, **kwargs):
            sent["headers"] = headers
            return SimpleNamespace(
                status_code=status_code,
                json=lambda: {"detail": detail},
                text=str(detail),
            )

        monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
        return HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    respond_with.sent = sent
    return respond_with


@pytest.fixture
def sandbox_logs(monkeypatch):
    seen = []

    class _Log:
        def error(self, event, **fields):
            seen.append(("error", event, fields))

        def warning(self, event, **fields):
            seen.append(("warning", event, fields))

    monkeypatch.setattr(harness_sandbox, "logger", _Log())
    return seen


def _validation_errors(*messages):
    return [
        {"type": "value_error", "loc": ["body"], "msg": f"Value error, {message}"}
        for message in messages
    ]


def _uploaded_file(content=b"print('hi')\n"):
    return SimpleNamespace(file=io.BytesIO(content), content_type="text/plain")


# The frontend logs the user out on any 401, so a token the sandbox refuses
# must surface as unavailable (503), never as a pass-through 401.
@pytest.mark.parametrize("status_code", [401])
def test_token_refusal_is_unavailable_without_the_token(sandbox, status_code):
    # The upstream detail echoes the token, so a message built from it would leak it.
    client = sandbox(status_code, detail=f"invalid token {TOKEN}")

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.list_jobs()

    assert sandbox.sent["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert str(caught.value) == our_side_sentence("sandbox_token_rejected")
    assert "(sandbox_token_rejected)" in str(caught.value)
    assert TOKEN not in str(caught.value)
    assert "Try again" not in str(caught.value)


@pytest.mark.parametrize("status_code", [400, 404, 422])
def test_other_client_errors_are_still_rejected(sandbox, status_code):
    client = sandbox(status_code, detail="no such job")

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.get("missing")

    assert caught.value.status_code == status_code
    assert str(caught.value) == "no such job"


def test_server_error_is_unavailable(sandbox):
    # The page shows a fixed sentence with the status; upstream detail goes to server logs only.
    client = sandbox(500, detail="boom sk-live-in-a-traceback")

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.list_jobs()

    assert str(caught.value) == (
        "The agent sandbox couldn't take this right now (HTTP 500). Try again in a "
        "few minutes."
    )
    assert "boom" not in str(caught.value)
    assert "sk-live" not in str(caught.value)


def test_a_refusal_with_no_token_set_shows_no_setting_name(monkeypatch):
    def fake_request(method, url, *, headers, timeout, **kwargs):
        assert "Authorization" not in headers
        return SimpleNamespace(status_code=401, json=lambda: {}, text="")

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token="")

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.list_jobs()

    assert "ALK_HARNESS_SANDBOX_TOKEN" not in str(caught.value)
    assert str(caught.value) == our_side_sentence("sandbox_token_missing")


@pytest.mark.parametrize(
    "token",
    [
        f"{TOKEN}\n",
        f"{TOKEN}\r\nX-Injected: 1",
        f"{TOKEN}\nX-Injected: 1",
        f"{TOKEN}\u2603",
    ],
    ids=["trailing-newline", "embedded-crlf", "embedded-lf", "non-latin-1"],
)
def test_a_malformed_token_is_unavailable_without_the_token(token):
    client = HarnessSandboxClient(base_url="http://127.0.0.1:9", token=token)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.list_jobs()

    assert TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


def test_a_403_off_the_connect_path_is_kept_as_rejected(sandbox):
    client = sandbox(403, detail="source_path is outside allowed roots")

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.list_jobs()

    assert caught.value.status_code == 403
    assert str(caught.value) == "source_path is outside allowed roots"


@pytest.mark.parametrize(
    "token",
    [
        f"{TOKEN}\n",
        f"{TOKEN}\r\nX-Injected: 1",
        f"{TOKEN}\nX-Injected: 1",
        f"{TOKEN}\u2603",
        f" {TOKEN}",
        f"{TOKEN} ",
        f"{TOKEN} extra",
        f"{TOKEN}\x00",
        f"{TOKEN}\x0b",
        f"{TOKEN}\x7f",
        f"{TOKEN}\x80",
        f"{TOKEN}\x85",
        f"{TOKEN}\x9f",
        f"{TOKEN}\xa0",
        f"{TOKEN}\xad",
        f"{TOKEN}\xe9",
        "   ",
    ],
    ids=[
        "trailing-newline",
        "embedded-crlf",
        "embedded-lf",
        "non-latin-1",
        "leading-space",
        "trailing-space",
        "interior-space",
        "embedded-nul",
        "embedded-vt",
        "embedded-del",
        "c1-start",
        "c1-nel",
        "c1-end",
        "nbsp",
        "soft-hyphen",
        "latin-1-non-ascii",
        "whitespace-only",
    ],
)
def test_a_malformed_token_is_refused_before_any_request(
    monkeypatch, sandbox_logs, token
):
    def no_request(*args, **kwargs):
        raise AssertionError("a malformed token must not reach the HTTP stack")

    monkeypatch.setattr(harness_sandbox.requests, "request", no_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=token)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.list_jobs()

    assert str(caught.value) == our_side_sentence("sandbox_token_invalid")
    assert TOKEN not in str(caught.value)
    assert "Try again" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__
    assert sandbox_logs == [
        ("error", "harness_sandbox_token_invalid", {"code": "sandbox_token_invalid"})
    ]
    assert TOKEN not in repr(sandbox_logs)
    assert token not in repr(sandbox_logs)


@pytest.mark.parametrize(
    "token",
    [TOKEN, f"{TOKEN}\n", f" {TOKEN}", f"{TOKEN}\u2603"],
    ids=["valid-token", "trailing-newline", "leading-space", "non-latin-1"],
)
def test_unauthenticated_health_does_not_send_or_validate_token(monkeypatch, token):
    seen = {}

    def fake_request(method, url, *, headers, timeout, **kwargs):
        seen["headers"] = headers
        return SimpleNamespace(status_code=200, json=lambda: {"status": "ok"}, text="")

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=token)

    assert client.health() == {"status": "ok"}
    assert "Authorization" not in seen["headers"]


def test_another_value_error_is_not_called_a_token_problem(monkeypatch):
    def closed_upload(*args, **kwargs):
        raise ValueError("I/O operation on closed file.")

    monkeypatch.setattr(harness_sandbox.requests, "request", closed_upload)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(ValueError, match="closed file"):
        client.list_jobs()


def test_a_401_on_a_request_that_carried_no_token_does_not_blame_the_token(monkeypatch):
    def fake_request(method, url, *, headers, timeout, **kwargs):
        assert "Authorization" not in headers
        return SimpleNamespace(status_code=401, json=lambda: {}, text="")

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.health()

    assert "(sandbox_token_rejected)" not in str(caught.value)
    assert str(caught.value) == our_side_sentence("sandbox_refused_unauthenticated")


def test_a_github_source_without_a_commit_is_refused_in_a_sentence(sandbox):
    client = sandbox(422, detail=_validation_errors("github_commit_sha_required"))

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert str(caught.value) == refusal_sentence("github_commit_sha_required")
    assert str(caught.value).startswith("We couldn't start the check")
    assert "Try again" not in str(caught.value)


def test_a_code_the_user_can_fix_reaches_the_page_as_its_sentence(sandbox):
    client = sandbox(
        422, detail=_validation_errors("environment_value_contains_nul: API_URL")
    )

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.submit({"source_id": "abc"})

    assert str(caught.value) == refusal_sentence(
        "environment_value_contains_nul: API_URL"
    )
    assert "API_URL" in str(caught.value)
    assert "environment_value_contains_nul" not in str(caught.value)


def test_an_endpoint_refusal_string_reaches_the_page_as_its_sentence(sandbox):
    client = sandbox(404, detail="uploaded source was not found")

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.submit({"source_id": "abc"})

    assert str(caught.value) == refusal_sentence("uploaded source was not found")


def test_a_validation_list_without_a_known_code_never_shows_the_kits_text(sandbox):
    client = sandbox(
        422,
        detail=_validation_errors(
            "a_code_the_kit_adds_later",
            "a_code_the_kit_adds_later",
            "Unexpected value sk-live-pasted-here",
        ),
    )

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.submit({"github_repository": "acme/agent"})

    message = str(caught.value)
    assert message == (
        refusal_sentence("a_code_the_kit_adds_later").rstrip(".")
        + ". "
        + refusal_sentence("Unexpected value sk-live-pasted-here")
    )
    assert "sk-live" not in message
    assert "[{" not in message and "Value error" not in message


def test_a_configuration_refusal_shows_the_our_side_sentence_not_unavailable(sandbox):
    client = sandbox(
        500,
        detail=[
            {
                "type": "sandbox_configuration",
                "loc": ["sandbox"],
                "msg": "Value error, hosted_isolation_must_be_dedicated_vm",
            }
        ],
    )

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert str(caught.value) == refusal_sentence(
        "hosted_isolation_must_be_dedicated_vm"
    )
    assert "(hosted_isolation_must_be_dedicated_vm)" in str(caught.value)
    assert "couldn't take this right now" not in str(caught.value)


def test_a_500_list_without_a_configuration_entry_is_still_unavailable(sandbox):
    client = sandbox(
        500,
        detail=[{"type": "value_error", "loc": ["body"], "msg": "Value error, boom"}],
    )

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.list_jobs()

    assert "couldn't take this right now (HTTP 500)" in str(caught.value)


@pytest.mark.parametrize(
    ("call", "status_code", "detail", "expected"),
    [
        (lambda client: client.get("job-1"), 404, "job not found", "job not found"),
        (lambda client: client.cancel("job-1"), 404, "job not found", "job not found"),
        (
            lambda client: client.rerun("job-1", {}),
            409,
            "harness job is already running",
            "harness job is already running",
        ),
        (
            lambda client: client.adjust("job-1", {}),
            409,
            "the run is already finalizing; start a follow-up run to change it",
            "the run is already finalizing; start a follow-up run to change it",
        ),
        (
            lambda client: client.adjust("job-1", {}),
            409,
            "a completed run cannot be adjusted",
            "a completed run cannot be adjusted",
        ),
        (
            lambda client: client.adjust("job-1", {}),
            422,
            _validation_errors("scenario_count must be positive"),
            "scenario_count must be positive.",
        ),
        (
            lambda client: client.environment_sources({"operation": "prepare"}),
            422,
            "source_request_invalid",
            "source_request_invalid",
        ),
    ],
    ids=[
        "get",
        "cancel",
        "rerun",
        "adjust-finalizing",
        "adjust-completed",
        "adjust-validation-list",
        "environment-sources",
    ],
)
def test_a_refusal_off_the_connect_path_keeps_the_kits_fixed_text(
    sandbox, call, status_code, detail, expected
):
    client = sandbox(status_code, detail=detail)

    with pytest.raises(HarnessSandboxRejected) as caught:
        call(client)

    assert caught.value.status_code == status_code
    assert str(caught.value) == expected


@pytest.mark.parametrize(
    ("call", "status_code", "detail"),
    [
        (
            lambda client: client.submit({"source_id": "abc"}),
            404,
            "uploaded source was not found",
        ),
        (
            lambda client: client.preflight({"source_id": "abc"}),
            404,
            "uploaded source was not found",
        ),
        (
            lambda client: client.upload_source(
                [_uploaded_file()], ["app/main.py"], "agent"
            ),
            400,
            "duplicate source path: app/main.py",
        ),
        (
            lambda client: client.upload_secret_file(
                _uploaded_file(b""), "GOOGLE_APPLICATION_CREDENTIALS"
            ),
            400,
            "credential file is empty",
        ),
    ],
    ids=["submit", "preflight", "upload_source", "upload_secret_file"],
)
def test_a_refusal_on_the_connect_path_reads_as_the_platforms_sentence(
    sandbox, call, status_code, detail
):
    client = sandbox(status_code, detail=detail)

    with pytest.raises(HarnessSandboxRejected) as caught:
        call(client)

    assert caught.value.status_code == status_code
    assert str(caught.value) == refusal_sentence(detail)


def test_a_sandbox_without_its_token_reads_as_our_side_not_an_outage(sandbox):
    client = sandbox(503, detail="sandbox_token_not_configured")

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"source_id": "abc"})

    assert str(caught.value) == refusal_sentence("sandbox_token_not_configured")
    assert "(sandbox_token_not_configured)" in str(caught.value)


@pytest.mark.parametrize(
    ("status_code", "detail", "message"),
    [
        (
            422,
            _validation_errors("github_commit_sha_required"),
            "github_commit_sha_required",
        ),
        (
            403,
            "source_path is outside allowed roots",
            "source_path is outside allowed roots",
        ),
    ],
    ids=["422-validation-list", "403-source-path"],
)
def test_an_our_side_4xx_comes_back_as_unavailable(
    sandbox, status_code, detail, message
):
    client = sandbox(status_code, detail=detail)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert str(caught.value) == refusal_sentence(message)


def test_a_4xx_mixing_our_side_and_user_refusals_stays_rejected(sandbox):
    client = sandbox(
        422,
        detail=_validation_errors(
            "github_commit_sha_required", "environment_value_contains_nul: API_URL"
        ),
    )

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.submit({"source_id": "abc"})

    assert caught.value.status_code == 422


def test_an_unreachable_sandbox_shows_a_fixed_sentence(monkeypatch):
    def fake_request(method, url, **kwargs):
        raise harness_sandbox.requests.ConnectionError(
            "HTTPConnectionPool(host='host.docker.internal', port=8788): Max retries"
        )

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(
        base_url="http://host.docker.internal:8788", token=TOKEN
    )

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"source_id": "abc"})

    message = str(caught.value)
    assert "host.docker.internal" not in message and "8788" not in message
    assert "HTTPConnectionPool" not in message and "/v1/jobs" not in message
    assert message == (
        "The agent sandbox couldn't be reached right now. Try again in a few minutes."
    )


@pytest.mark.parametrize(
    ("raw_msg", "expected_code", "expected_clean_msg"),
    [
        (
            "Value error, future_sandbox_config_flag",
            "future_sandbox_config_flag",
            "future_sandbox_config_flag",
        ),
        (
            "Unexpected config error sk-live-123",
            "sandbox_configuration",
            "Unexpected config error sk-live-123",
        ),
    ],
    ids=["unknown-slug", "free-form-prose"],
)
def test_a_configuration_refusal_with_unknown_code_stays_our_side_and_logs_error(
    sandbox, monkeypatch, raw_msg, expected_code, expected_clean_msg
):
    refusal_logs = []

    class _RefusalLog:
        def error(self, event, **fields):
            refusal_logs.append(("error", event, fields))

        def warning(self, event, **fields):
            refusal_logs.append(("warning", event, fields))

    monkeypatch.setattr(harness_refusals, "logger", _RefusalLog())
    client = sandbox(
        500,
        detail=[
            {
                "type": "sandbox_configuration",
                "loc": ["sandbox"],
                "msg": raw_msg,
            }
        ],
    )

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert str(caught.value) == our_side_sentence(expected_code)
    assert "sk-live" not in str(caught.value)
    assert "sk-live" not in repr(refusal_logs)
    assert "Try again" not in str(caught.value)
    assert "try again" not in str(caught.value)
    assert refusal_logs == [
        (
            "error",
            "harness_sandbox_refusal_on_our_side",
            {
                "code": expected_code,
                "status_code": 500,
                "path": "/v1/jobs",
                "message_len": len(expected_clean_msg),
                "message_sha256": _short_sha256(expected_clean_msg),
            },
        )
    ]


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "sandbox_configuration", "loc": ["sandbox"], "msg": ""},
        {"type": "sandbox_configuration", "loc": ["sandbox"], "msg": "   "},
        {"type": "sandbox_configuration", "loc": ["sandbox"]},
    ],
    ids=["empty-msg", "whitespace-msg", "missing-msg"],
)
def test_a_configuration_refusal_with_empty_msg_falls_back_to_generic_5xx(
    sandbox, sandbox_logs, entry
):
    client = sandbox(500, detail=[entry])

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert str(caught.value) == (
        "The agent sandbox couldn't take this right now (HTTP 500). Try again in a "
        "few minutes."
    )
    assert len(sandbox_logs) == 1
    level, event, fields = sandbox_logs[0]
    assert (level, event, fields["status_code"]) == (
        "warning",
        "harness_sandbox_unavailable",
        500,
    )


def test_a_non_json_5xx_response_logs_metadata_and_stays_unavailable(
    monkeypatch, sandbox_logs
):
    html = "<html><body>502 Bad Gateway sk-live-502</body></html>"

    def fake_request(method, url, *, headers, timeout, **kwargs):
        def bad_json():
            raise ValueError("not json")

        return SimpleNamespace(status_code=502, json=bad_json, text=html)

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"source_id": "abc"})

    assert str(caught.value) == (
        "The agent sandbox couldn't take this right now (HTTP 502). Try again in a "
        "few minutes."
    )
    assert "<html>" not in str(caught.value)
    assert "<html>" not in repr(sandbox_logs)
    assert "sk-live" not in repr(sandbox_logs)
    assert sandbox_logs == [
        (
            "warning",
            "harness_sandbox_unavailable",
            {
                "status_code": 502,
                "path": "/v1/jobs",
                "detail_len": len(html),
                "detail_sha256": _short_sha256(html),
            },
        )
    ]


@pytest.mark.parametrize("status_code", [404, 413])
def test_a_non_json_4xx_on_connect_path_is_our_side_and_logged_at_error(
    monkeypatch, sandbox_logs, status_code
):
    html = f"<html><body>{status_code} Proxy Error sk-live-html</body></html>"

    def fake_request(method, url, *, headers, timeout, **kwargs):
        def bad_json():
            raise ValueError("not json")

        return SimpleNamespace(status_code=status_code, json=bad_json, text=html)

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"source_id": "abc"})

    assert str(caught.value) == our_side_sentence("sandbox_unexpected_response")
    assert "<html>" not in str(caught.value)
    assert "<html>" not in repr(sandbox_logs)
    assert "sk-live" not in repr(sandbox_logs)
    assert sandbox_logs == [
        (
            "error",
            "harness_sandbox_non_json_refusal",
            {
                "status_code": status_code,
                "path": "/v1/jobs",
                "body_len": len(html),
                "body_sha256": _short_sha256(html),
            },
        )
    ]


@pytest.mark.parametrize(
    ("status_code", "raw_body"),
    [
        (404, "Not Found"),
        (404, "<html><body>404 Proxy Error sk-live-html</body></html>"),
        (413, "<html><body>413 Request Entity Too Large sk-live-html</body></html>"),
    ],
    ids=["plain-404", "html-404", "html-413"],
)
def test_a_non_json_4xx_off_connect_path_is_our_side_and_redacted(
    monkeypatch, sandbox_logs, status_code, raw_body
):
    def fake_request(method, url, *, headers, timeout, **kwargs):
        def bad_json():
            raise ValueError("not json")

        return SimpleNamespace(status_code=status_code, json=bad_json, text=raw_body)

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.get("missing")

    assert str(caught.value) == our_side_sentence("sandbox_unexpected_response")
    assert "<html>" not in str(caught.value)
    assert "Not Found" not in str(caught.value)
    assert "sk-live" not in str(caught.value)
    assert "sk-live" not in repr(sandbox_logs)
    assert sandbox_logs == [
        (
            "error",
            "harness_sandbox_non_json_refusal",
            {
                "status_code": status_code,
                "path": "/v1/jobs/missing",
                "body_len": len(raw_body),
                "body_sha256": _short_sha256(raw_body),
            },
        )
    ]


@pytest.mark.parametrize(
    ("body", "raw_text"),
    [
        (
            {"error": "bad_request", "secret": "sk-live-999"},
            '{"error": "bad_request", "secret": "sk-live-999"}',
        ),
        (["raw-secret-sk-live-999"], '["raw-secret-sk-live-999"]'),
        ({}, "{}"),
        (
            {"detail": {"error": "x", "secret": "sk-live-999"}},
            '{"detail": {"error": "x", "secret": "sk-live-999"}}',
        ),
        ({"detail": []}, '{"detail": []}'),
        ({"detail": ""}, '{"detail": ""}'),
        ({"detail": 42}, '{"detail": 42}'),
    ],
    ids=[
        "dict-without-detail",
        "list-json",
        "empty-dict",
        "unparseable-dict-detail",
        "empty-list-detail",
        "empty-string-detail",
        "int-detail",
    ],
)
def test_a_json_4xx_without_detail_off_connect_path_does_not_leak_raw_body(
    monkeypatch, sandbox_logs, body, raw_text
):
    def fake_request(method, url, *, headers, timeout, **kwargs):
        return SimpleNamespace(status_code=400, json=lambda: body, text=raw_text)

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.get("job-1")

    assert caught.value.status_code == 400
    assert str(caught.value) == "unknown error"
    assert "sk-live" not in str(caught.value)
    assert "bad_request" not in str(caught.value)
    assert "sk-live" not in repr(sandbox_logs)
    assert sandbox_logs == [
        (
            "warning",
            "harness_sandbox_rejected_without_detail",
            {
                "status_code": 400,
                "path": "/v1/jobs/job-1",
                "body_len": len(raw_text),
                "body_sha256": _short_sha256(raw_text),
            },
        )
    ]


@pytest.mark.parametrize(
    "detail",
    [
        {"message": "github_ref_invalid"},
        [{"message": "Value error, github_ref_invalid"}],
        [{"msg": "   ", "message": "github_ref_invalid"}],
        [{"msg": 123, "message": "github_ref_invalid"}],
    ],
    ids=[
        "dict-message",
        "list-message",
        "blank-msg-fallback-to-message",
        "non-string-msg-fallback-to-message",
    ],
)
def test_connect_path_reads_message_keyed_detail_entries(sandbox, detail):
    client = sandbox(422, detail=detail)

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert caught.value.status_code == 422
    assert str(caught.value) == refusal_sentence("github_ref_invalid")


def test_connect_path_unrecognized_dict_detail_logs_metadata_without_raw_text(
    sandbox, sandbox_logs
):
    detail = {"error": "unexpected", "input": "sk-live-secret"}
    client = sandbox(400, detail=detail)

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert caught.value.status_code == 400
    assert str(caught.value).startswith("The agent sandbox refused this.")
    assert "sk-live-secret" not in str(caught.value)
    assert "sk-live-secret" not in repr(sandbox_logs)
    raw = str(detail)
    assert sandbox_logs == [
        (
            "warning",
            "harness_sandbox_refusal_unparsed",
            {
                "status_code": 400,
                "path": "/v1/jobs",
                "detail_len": len(raw),
                "detail_sha256": _short_sha256(raw),
            },
        )
    ]


@pytest.mark.parametrize(
    ("body", "raw_text"),
    [
        (
            {"error": "bad_request", "secret": "sk-live-99"},
            '{"error": "bad_request", "secret": "sk-live-99"}',
        ),
        (["sk-live-99"], '["sk-live-99"]'),
    ],
    ids=["dict-without-detail", "list-json"],
)
def test_connect_path_json_4xx_without_detail_hashes_raw_body_without_leaking(
    monkeypatch, sandbox_logs, body, raw_text
):
    def fake_request(method, url, *, headers, timeout, **kwargs):
        return SimpleNamespace(status_code=400, json=lambda: body, text=raw_text)

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert caught.value.status_code == 400
    assert str(caught.value).startswith("The agent sandbox refused this.")
    assert "sk-live-99" not in str(caught.value)
    assert "sk-live-99" not in repr(sandbox_logs)
    assert sandbox_logs == [
        (
            "warning",
            "harness_sandbox_refusal_unparsed",
            {
                "status_code": 400,
                "path": "/v1/jobs",
                "detail_len": len(raw_text),
                "detail_sha256": _short_sha256(raw_text),
            },
        )
    ]


@pytest.mark.parametrize(
    ("status_code", "raw_body"),
    [
        (200, "<html><body>200 proxy page sk-live-200</body></html>"),
        (204, ""),
    ],
    ids=["html-200", "empty-204"],
)
def test_a_non_json_2xx_response_raises_unavailable_with_metadata_only_log(
    monkeypatch, sandbox_logs, status_code, raw_body
):
    def fake_request(method, url, *, headers, timeout, **kwargs):
        def bad_json():
            raise ValueError("not json")

        return SimpleNamespace(status_code=status_code, json=bad_json, text=raw_body)

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.get("job-1")

    assert str(caught.value) == our_side_sentence("sandbox_unexpected_response")
    assert "sk-live-200" not in str(caught.value)
    assert "sk-live-200" not in repr(sandbox_logs)
    assert sandbox_logs == [
        (
            "error",
            "harness_sandbox_non_json_response",
            {
                "status_code": status_code,
                "path": "/v1/jobs/job-1",
                "body_len": len(raw_body),
                "body_sha256": _short_sha256(raw_body),
            },
        )
    ]


def test_lone_surrogate_in_unparsed_refusal_hashes_cleanly(sandbox, sandbox_logs):
    detail = {"error": "bad-\ud800-surrogate"}
    client = sandbox(400, detail=detail)

    with pytest.raises(HarnessSandboxRejected) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert caught.value.status_code == 400
    assert len(sandbox_logs) == 1
    assert sandbox_logs[0][1] == "harness_sandbox_refusal_unparsed"
    assert len(sandbox_logs[0][2]["detail_sha256"]) == 12


@pytest.mark.parametrize(
    ("body", "raw_text"),
    [
        ({"error": "bad_gateway"}, '{"error": "bad_gateway"}'),
        (["bad_gateway"], '["bad_gateway"]'),
    ],
    ids=["dict-without-detail", "non-dict-json"],
)
def test_a_json_5xx_without_detail_logs_metadata_without_raw_body(
    monkeypatch, sandbox_logs, body, raw_text
):
    def fake_request(method, url, *, headers, timeout, **kwargs):
        return SimpleNamespace(status_code=502, json=lambda: body, text=raw_text)

    monkeypatch.setattr(harness_sandbox.requests, "request", fake_request)
    client = HarnessSandboxClient(base_url="http://sandbox.test", token=TOKEN)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.list_jobs()

    assert str(caught.value) == (
        "The agent sandbox couldn't take this right now (HTTP 502). Try again in a "
        "few minutes."
    )
    assert "bad_gateway" not in str(caught.value)
    assert "bad_gateway" not in repr(sandbox_logs)
    assert sandbox_logs == [
        (
            "warning",
            "harness_sandbox_unavailable",
            {
                "status_code": 502,
                "path": "/v1/jobs",
                "detail_len": len(raw_text),
                "detail_sha256": _short_sha256(raw_text),
            },
        )
    ]


@pytest.mark.parametrize("status_code", [408, 429])
def test_connect_path_408_and_429_are_transient_unavailability(
    sandbox, sandbox_logs, status_code
):
    raw_detail = "upstream rate limit or timeout sk-live-429"
    client = sandbox(status_code, detail=raw_detail)

    with pytest.raises(HarnessSandboxUnavailable) as caught:
        client.submit({"github_repository": "acme/agent"})

    assert str(caught.value) == (
        f"The agent sandbox couldn't take this right now (HTTP {status_code}). "
        "Try again in a few minutes."
    )
    assert "agent source" not in str(caught.value)
    assert "upstream rate limit" not in str(caught.value)
    assert "sk-live" not in repr(sandbox_logs)
    assert sandbox_logs == [
        (
            "warning",
            "harness_sandbox_unavailable",
            {
                "status_code": status_code,
                "path": "/v1/jobs",
                "detail_len": len(raw_detail),
                "detail_sha256": _short_sha256(raw_detail),
            },
        )
    ]
