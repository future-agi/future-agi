"""Managed-port display contract: exact tuples, D3 copy, and C3 retry guards.

These are presentation assertions, never evidence authorizing a debit/refund.
"""

from types import SimpleNamespace

import pytest

from tfc.utils.error_codes import (
    classify_managed_refusal,
    get_error_message,
    get_specific_error_message,
    get_usage_error_code,
    managed_gateway_display,
)

pytestmark = pytest.mark.unit

D3_COPY = "Not enough credits for this model; add credits or use your own key"
RULE_7 = [
    ("managed_not_enabled", "MANAGED_CREDITS_OFF", "enable_credits"),
    (
        "managed_model_not_allowed",
        "MANAGED_MODEL_NOT_PERMITTED",
        "choose_allowed_model",
    ),
    ("billing_mode_restricted", "MANAGED_BILLING_RESTRICTED", "check_access"),
]


def _sdk_error(status, code, *, metadata=None, retry_after=None):
    error = RuntimeError("untrusted provider text: retry; insufficient credits")
    error.status_code = status
    error.body = {
        "error": {
            "code": code,
            "type": "payment_required",
            "message": "untrusted provider text: retry; insufficient credits",
            "metadata": metadata or {},
        }
    }
    error.response = SimpleNamespace(
        headers={} if retry_after is None else {"Retry-After": retry_after}
    )
    return error


@pytest.mark.parametrize("code,message_key,remedy", RULE_7)
def test_rule_7_exact_tuple_is_terminal_permission_display(code, message_key, remedy):
    raw = _sdk_error(403, code, retry_after="1")
    display = managed_gateway_display(raw)

    assert display["contract_valid"] is True
    assert (display["status"], display["code"]) == (403, code)
    assert display["category"] == "permission"
    assert display["type"] == "permission_error"
    assert display["message"] == get_error_message(message_key)
    assert display["remedy"] == remedy
    assert display["retryable"] is False
    assert display["retry_after"] is None
    assert get_specific_error_message(raw, managed_context=True) == display["message"]
    assert get_usage_error_code(raw, managed_context=True) == code


@pytest.mark.parametrize(
    "status,code",
    [
        (403, "managed_not_enabled"),
        (403, "managed_model_not_allowed"),
        (403, "billing_mode_restricted"),
        (409, "idempotency_in_progress"),
        (422, "idempotency_key_reused"),
        (402, "managed_credits_exhausted"),
        (402, "managed_credits_insufficient"),
    ],
)
def test_refusal_codes_require_their_exact_status(status, code):
    assert classify_managed_refusal(400, code, retry_after="1") is None
    assert classify_managed_refusal(status, code.upper(), retry_after="1") is None
    display = managed_gateway_display(_sdk_error(400, code, retry_after="1"))
    assert display["contract_valid"] is False
    assert display["category"] == "generic"
    assert display["retryable"] is False


@pytest.mark.parametrize(
    "code", ["managed_credits_exhausted", "managed_credits_insufficient"]
)
@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {
            "limit_source": "agentcc_credits",
            "remedy_hint": "add_credits",
            "required_usd": "0.04",
            "available_usd": "0.01",
        },
    ],
    ids=["no-metadata", "with-amounts"],
)
def test_out_of_credit_refusals_use_exact_d3_copy(code, metadata):
    raw = _sdk_error(402, code, metadata=metadata, retry_after="1")
    display = managed_gateway_display(raw)

    assert display["message"] == D3_COPY
    assert display["category"] == "out_of_credits"
    assert display["retryable"] is False
    assert display["retry_after"] is None
    assert display["remedy"] == "add_credits"
    assert get_specific_error_message(raw, managed_context=True) == D3_COPY
    assert get_usage_error_code(raw, managed_context=True) == code
    if metadata:
        # Amounts remain structured data, not a replacement for the D3 copy.
        assert display["metadata"]["required_usd"] == "0.04"
        assert display["metadata"]["available_usd"] == "0.01"


@pytest.mark.parametrize(
    "source,hint,wait,retryable",
    [
        ("agentcc_in_flight", "retry", "1", True),
        ("agentcc_in_flight", "retry", "0.25", True),
        (None, "retry", "1", False),
        ("agentcc_credits", "retry", "1", False),
        ("agentcc_in_flight", None, "1", False),
        ("agentcc_in_flight", "add_credits", "1", False),
        ("agentcc_in_flight", "retry", None, False),
        ("agentcc_in_flight", "retry", "0", False),
        ("agentcc_in_flight", "retry", "-1", False),
        ("agentcc_in_flight", "retry", "NaN", False),
        ("agentcc_in_flight", "retry", "Infinity", False),
        ("agentcc_in_flight", "retry", "later", False),
        ("agentcc_in_flight", "retry", True, False),
    ],
)
def test_in_flight_display_requires_all_three_conditions(source, hint, wait, retryable):
    raw = _sdk_error(
        402,
        "managed_credits_insufficient",
        metadata={"limit_source": source, "remedy_hint": hint},
        retry_after=wait,
    )
    display = managed_gateway_display(raw)

    assert display["retryable"] is retryable
    if retryable:
        assert display["display_classification"] == "in_flight"
        assert display["retry_after"] == float(wait)
        assert display["remedy"] == "retry"
        assert "holding your Future AGI credits" in display["message"]
        assert get_usage_error_code(raw, managed_context=True) is None
    else:
        assert display["display_classification"] is None
        assert display["retry_after"] is None
        assert display["message"] == D3_COPY
        assert (
            get_usage_error_code(raw, managed_context=True)
            == "managed_credits_insufficient"
        )


@pytest.mark.parametrize(
    "wait,retryable", [("1", True), (None, False), ("0", False), ("NaN", False)]
)
def test_existing_idempotency_in_progress_display_needs_valid_retry_after(
    wait, retryable
):
    display = managed_gateway_display(
        _sdk_error(409, "idempotency_in_progress", retry_after=wait)
    )
    assert display["contract_valid"] is True
    assert display["code"] == "idempotency_in_progress"
    assert display["category"] == "generic"
    assert display["retryable"] is retryable
    assert display["retry_after"] == (1 if retryable else None)
    # This display never implements the send-path retry or chooses a new key.
    assert "same request and key" in display["message"]


def test_existing_idempotency_key_reused_display_is_terminal():
    display = managed_gateway_display(
        _sdk_error(422, "idempotency_key_reused", retry_after="1")
    )
    assert display["contract_valid"] is True
    assert display["code"] == "idempotency_key_reused"
    assert display["category"] == "generic"
    assert display["retryable"] is False
    assert display["retry_after"] is None
    assert display["message"] == get_error_message("MANAGED_IDEMPOTENCY_KEY_REUSED")


G3_CODES = [
    (409, "idempotency_stream_not_replayable"),
    (409, "idempotency_response_not_replayable"),
    (503, "idempotency_unavailable"),
    (400, "idempotency_key_required"),
    (400, "invalid_json"),
]


@pytest.mark.parametrize("status,code", G3_CODES)
def test_g3_refusal_display_requires_exact_status_and_code(status, code):
    display = managed_gateway_display(_sdk_error(status, code, retry_after="1"))
    assert display["contract_valid"] is True
    assert display["code"] == code
    assert display["category"] == "generic"
    assert classify_managed_refusal(502, code, retry_after="1") is None
    assert classify_managed_refusal(status, code.upper(), retry_after="1") is None
    assert managed_gateway_display(_sdk_error(502, code))["contract_valid"] is False


@pytest.mark.parametrize(
    "code", ["idempotency_stream_not_replayable", "idempotency_response_not_replayable"]
)
def test_g3_nonreplayable_display_is_terminal_c4(code):
    display = managed_gateway_display(_sdk_error(409, code, retry_after="1"))
    assert (
        display["message"]
        == "This call may have been charged; its outcome is being checked"
    )
    assert display["retryable"] is False
    assert display["retry_after"] is None
    assert display["remedy"] == "check_outcome"


@pytest.mark.parametrize(
    "wait,retryable",
    [
        ("0.5", True),
        ("1", True),
        ("1.01", False),
        (None, False),
        ("0", False),
        ("NaN", False),
    ],
)
def test_g3_unavailable_display_requires_bounded_retry_after(wait, retryable):
    display = managed_gateway_display(
        _sdk_error(503, "idempotency_unavailable", retry_after=wait)
    )
    assert display["contract_valid"] is True
    assert display["retryable"] is retryable
    assert display["retry_after"] == (float(wait) if retryable else None)
    assert display["remedy"] == "keep_idempotency_key"


@pytest.mark.parametrize("code", ["idempotency_key_required", "invalid_json"])
def test_g3_request_bug_display_is_terminal_generic(code):
    display = managed_gateway_display(_sdk_error(400, code, retry_after="1"))
    assert display["message"] == get_error_message("MANAGED_REFUSAL_UNKNOWN")
    assert display["retryable"] is False
    assert display["retry_after"] is None


def test_envelope_name_is_not_an_error_code_and_stays_terminal_generic():
    raw = _sdk_error(
        402,
        "error-402-v1",
        metadata={"limit_source": "agentcc_in_flight", "remedy_hint": "retry"},
        retry_after="1",
    )
    assert classify_managed_refusal(402, "error-402-v1") is None
    display = managed_gateway_display(raw)
    assert display["contract_valid"] is False
    assert display["category"] == "generic"
    assert display["code"] == "MANAGED_ROUTE_CALL_FAILED"
    assert display["retryable"] is False
    assert display["retry_after"] is None
    assert display["message"] == get_error_message("MANAGED_REFUSAL_UNKNOWN")
    assert get_usage_error_code(raw, managed_context=True) is None
