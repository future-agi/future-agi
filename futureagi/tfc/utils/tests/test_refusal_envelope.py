"""The refusal envelope: code, kind, cause, next; legacy fields unchanged."""

import pytest
from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied

from accounts.authentication import custom_exception_handler
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.refusals import (
    RefusalError,
    is_refusal,
    is_refusal_body,
    refusal_body,
    refusal_response,
)

ENVELOPE_KEYS = {"type", "kind", "code", "cause", "next"}


def test_refusal_response_adds_the_envelope_and_keeps_the_standard_fields():
    response = refusal_response(
        kind="input",
        code="KEYS_NAME_TAKEN",
        cause="An API key with this name already exists in this workspace.",
        next="Choose a different name for the key.",
        status=status.HTTP_409_CONFLICT,
    )

    legacy = build_error_envelope(
        "An API key with this name already exists in this workspace.",
        status_code=status.HTTP_409_CONFLICT,
    )
    assert response.status_code == 409
    for key in ("status", "type", "code", "detail", "message", "result"):
        assert response.data[key] == legacy[key]
    error = response.data["error"]
    assert set(error) == ENVELOPE_KEYS
    assert error["type"] == "refusal"
    assert error["kind"] == "input"
    assert error["code"] == "KEYS_NAME_TAKEN"
    assert error["cause"] == legacy["message"]
    assert error["next"] == "Choose a different name for the key."


def test_refusal_body_keeps_a_route_legacy_body_byte_for_byte():
    legacy = {"status": False, "detail": "Runs are not comparable.", "extra": [1]}
    body = refusal_body(
        kind="input",
        code="EXPERIMENT_RUNS_NOT_COMPARABLE",
        cause="The selected runs do not share a dataset.",
        next="Pick runs from the same dataset.",
        status=409,
        legacy=legacy,
        docs="docs/public-docs/refusals.md#experiment_runs_not_comparable",
        retryable=False,
    )

    assert {k: v for k, v in body.items() if k != "error"} == legacy
    assert body["error"]["docs"].startswith("docs/")
    assert body["error"]["retryable"] is False
    assert legacy == {
        "status": False,
        "detail": "Runs are not comparable.",
        "extra": [1],
    }


def test_legacy_fields_merge_onto_the_standard_fields():
    body = refusal_body(
        kind="limit",
        code="GATEWAY_BUDGET_EXHAUSTED",
        cause="The budget for this key is used up.",
        next="Wait for the budget period to reset.",
        status=429,
        retryable=True,
        message="Budget exceeded",
        resets_at="2026-12-01T00:00:00Z",
    )

    assert body["status"] is False
    assert body["message"] == "Budget exceeded"
    assert body["resets_at"] == "2026-12-01T00:00:00Z"
    assert body["error"]["retryable"] is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "crash"},
        {"code": "lowercase_code"},
        {"code": "NOPREFIX"},
        {"cause": "  "},
        {"next": ""},
        {"docs": "docs/reference/refusal-codes.md"},
        {"docs": "docs/public-docs/../internal/x.md"},
    ],
)
def test_malformed_refusals_are_rejected_where_they_are_built(kwargs):
    fields = {
        "kind": "input",
        "code": "KEYS_NAME_TAKEN",
        "cause": "A cause.",
        "next": "A next step.",
        **kwargs,
    }
    with pytest.raises(ValueError):
        refusal_body(status=400, **fields)


def test_cause_and_next_are_scrubbed_before_they_are_stored():
    body = refusal_body(
        kind="setup",
        code="SANDBOX_NOT_READY",
        cause=(
            "Fetching https://user:hunter2@example.test/x?api_key=abc123 "
            "with sk-abcdefghijklmnopqrstuvwxyz0123456789 failed in /home/alice/app."
        ),
        next="Check /Users/bob/.config then retry.",
        status=503,
    )

    cause = body["error"]["cause"]
    assert "hunter2" not in cause
    assert "abc123" not in cause
    assert "sk-abcdefghijklmnopqrstuvwxyz0123456789" not in cause
    assert "/home/alice" not in cause
    assert "~/app" in cause
    assert body["error"]["next"] == "Check ~/.config then retry."


def test_the_exception_handler_turns_a_refusal_error_into_the_envelope():
    exc = RefusalError(
        kind="auth",
        code="GATEWAY_ADMIN_ONLY",
        cause="Only workspace Owners and Admins can change gateway settings.",
        next="Ask an Owner or Admin of this workspace to make the change.",
        status=status.HTTP_403_FORBIDDEN,
    )

    response = custom_exception_handler(exc, context={})

    assert is_refusal(exc)
    assert response.status_code == 403
    assert response.data["status"] is False
    assert response.data["type"] == "permission_error"
    assert response.data["code"] == "permission_denied"
    assert response.data["detail"] == exc.envelope["cause"]
    assert response.data["message"] == exc.envelope["cause"]
    assert response.data["error"]["type"] == "refusal"
    assert response.data["error"]["code"] == "GATEWAY_ADMIN_ONLY"
    assert response.data["error"]["kind"] == "auth"
    assert is_refusal_body(response.data)


def test_the_exception_handler_keeps_a_refusal_error_legacy_body():
    legacy = {"status": False, "detail": "Comparison refused.", "reason": "x"}
    exc = RefusalError(
        kind="input",
        code="EXPERIMENT_RUNS_NOT_COMPARABLE",
        cause="The selected runs cannot be compared.",
        next="Pick runs from the same experiment.",
        status=409,
        legacy=legacy,
    )

    response = custom_exception_handler(exc, context={})

    assert response.status_code == 409
    assert {k: v for k, v in response.data.items() if k != "error"} == legacy
    assert response.data["error"]["code"] == "EXPERIMENT_RUNS_NOT_COMPARABLE"


@pytest.mark.parametrize(
    "exc",
    [
        PermissionDenied("The provider refused the request."),
        APIException("Upstream tool refused: policy violation (refused)."),
    ],
)
def test_an_error_whose_text_says_refused_is_still_a_failure(exc):
    response = custom_exception_handler(exc, context={})

    assert not is_refusal(exc)
    assert not is_refusal_body(response.data)
    assert not isinstance(response.data["error"], dict)
    assert response.data["error"] == response.data["message"]


LEAKY_CAUSE = (
    "Cannot reach https://u:hunter2pw@h.test/x?token=abc123 from /home/alice/proj."
)


def _assert_no_leak(value):
    text = str(value)
    assert "hunter2pw" not in text
    assert "abc123" not in text
    assert "/home/alice" not in text


def test_legacy_text_fields_carry_the_scrubbed_cause_on_both_paths():
    response = refusal_response(
        kind="setup",
        code="SANDBOX_NOT_READY",
        cause=LEAKY_CAUSE,
        next="Run the setup check.",
        status=503,
    )
    for key in ("detail", "message", "result"):
        _assert_no_leak(response.data[key])
    assert response.data["message"] == response.data["error"]["cause"]

    exc = RefusalError(
        kind="setup",
        code="SANDBOX_NOT_READY",
        cause=LEAKY_CAUSE,
        next="Run the setup check.",
        status=503,
    )
    _assert_no_leak(exc)
    _assert_no_leak(exc.detail)
    handled = custom_exception_handler(exc, context={})
    for key in ("detail", "message", "result"):
        _assert_no_leak(handled.data[key])


def test_legacy_fields_alone_keep_the_standard_fields_and_the_legacy_code():
    body = refusal_body(
        kind="input",
        code="KEYS_NAME_TAKEN",
        cause="A key with this name exists.",
        next="Choose another name.",
        status=409,
        legacy_code="key_name_taken",
        reason="duplicate",
    )

    assert body["status"] is False
    assert body["type"] == "conflict"
    assert body["code"] == "key_name_taken"
    assert body["detail"] == body["message"] == body["result"]
    assert body["reason"] == "duplicate"
    assert body["error"]["code"] == "KEYS_NAME_TAKEN"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/var/root/x and /srv/home/alice/x", "/var/root/x and /srv/home/alice/x"),
        ("open /root/.ssh now", "open ~/.ssh now"),
        ("file:///home/alice/x", "file://~/x"),
        (r"C:\Users\alice\x", r"~\x"),
    ],
)
def test_only_home_directories_are_shown_as_tilde(text, expected):
    body = refusal_body(
        kind="setup", code="SANDBOX_NOT_READY", cause=text, next="n.", status=503
    )
    assert body["error"]["cause"] == expected


@pytest.mark.parametrize(
    "docs",
    [
        "docs/public-docs/%2e%2e/x",
        "docs/public-docs//etc/passwd",
        "docs/public-docs/x\nmore",
        "docs/public-docs/javascript:alert(1)",
        "docs/public-docs/./x.md",
    ],
)
def test_docs_must_be_a_plain_public_docs_page(docs):
    with pytest.raises(ValueError):
        refusal_body(
            kind="input",
            code="KEYS_NAME_TAKEN",
            cause="c.",
            next="n.",
            status=409,
            docs=docs,
        )


def test_retryable_must_be_a_real_boolean():
    with pytest.raises(ValueError):
        refusal_body(
            kind="limit",
            code="GATEWAY_BUDGET_EXHAUSTED",
            cause="c.",
            next="n.",
            status=429,
            retryable="false",
        )


def test_a_refusal_error_survives_pickling_and_carries_its_headers():
    import pickle

    exc = RefusalError(
        kind="limit",
        code="GATEWAY_BUDGET_EXHAUSTED",
        cause="The budget is used up.",
        next="Wait for the budget period to reset.",
        status=429,
        retryable=True,
        headers={"Retry-After": "60"},
        resets_at="2026-12-01T00:00:00Z",
    )
    copy = pickle.loads(pickle.dumps(exc))
    assert copy.envelope == exc.envelope
    assert copy.status_code == 429

    response = custom_exception_handler(copy, context={})
    assert response.status_code == 429
    assert response["Retry-After"] == "60"
    assert response.data["resets_at"] == "2026-12-01T00:00:00Z"
    assert response.data["error"]["retryable"] is True
