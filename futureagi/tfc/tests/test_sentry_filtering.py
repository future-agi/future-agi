"""Tests for Sentry noise filtering and PII scrubbing in `tfc.logging.sentry`.

These exercise the pure `before_send` pipeline and the scrubbing helpers, which
import without the Sentry SDK or Django settings. They lock in the two things
that keep the issue stream clean and safe:

- Infrastructure / expected events are dropped (logger prefix, ignored
  explicitly classified log-only outcomes).
- Real errors survive, with their secrets/PII redacted before send.
"""

from __future__ import annotations

import json

import pytest

import tfc.logging.sentry as sentry_logging
from tfc.logging.sentry import (
    _REDACTED,
    _before_breadcrumb,
    _event_scrubber,
    _get_before_send,
    _is_sensitive_key,
    _scrub,
    _scrub_event,
)
from tfc.tests.sentry_capture import EnvelopeTransport

before_send = _get_before_send()


class _Exc(Exception):
    """Exception carrying a status_code attribute, like DRF/HTTP exceptions."""

    def __init__(self, status_code):
        super().__init__("boom")
        self.status_code = status_code


def _hint(exc):
    return {"exc_info": (type(exc), exc, None)}


def _log_hint(logger_name, exc=None, msg=None):
    """The hint Sentry's logging integration passes for a log record."""
    hint = _hint(exc) if exc is not None else {}
    hint["log_record"] = SimpleNamespace(
        name=logger_name, msg=msg, exc_info=hint.get("exc_info")
    )
    return hint


# Noise: dropped


def test_drops_opentelemetry_logger_events():
    event = {"logger": "opentelemetry.sdk.metrics._internal.export", "message": "x"}
    assert before_send(event, {}) is None


def test_drops_opentelemetry_child_loggers_by_prefix():
    event = {"logger": "opentelemetry.exporter.otlp.proto.grpc.exporter"}
    assert before_send(event, {}) is None


def test_drops_saml_dependency_loggers_but_keeps_saml2_auth():
    """The pysaml2 prefix must not swallow the app's own saml2_auth loggers."""

    assert before_send({"logger": "saml2.response", "message": "x"}, {}) is None
    for name in ("saml2_auth.views", "saml2_auth.security"):
        assert before_send({"logger": name, "message": "boom"}, {}) is not None


def test_keeps_disconnects_and_security_failures():
    from django.core.exceptions import (
        DisallowedHost,
        SuspiciousFileOperation,
        SuspiciousOperation,
    )

    for error in (
        ConnectionResetError(104, "reset"),
        BrokenPipeError(),
        SuspiciousOperation(),
        DisallowedHost("Invalid HTTP_HOST header"),
    ):
        assert before_send({}, _hint(error)) is not None

    # Django logs each security failure on django.security.<ClassName>. Only
    # the invalid Host header (scanner traffic answered with 400) is expected.
    for error in (SuspiciousOperation("tampered"), SuspiciousFileOperation("path")):
        name = f"django.security.{type(error).__name__}"
        event = {"logger": name, "message": str(error)}
        assert before_send(event, _log_hint(name, error)) is not None
    name = "django.security.DisallowedHost"
    error = DisallowedHost("Invalid HTTP_HOST header: 'scanner.example.invalid'.")
    event = {"logger": name, "message": str(error)}
    assert before_send(event, _log_hint(name, error)) is None
    # A child or similarly named logger is not the expected one.
    for other in ("django.security.DisallowedHost.extra", "django.security"):
        assert before_send({"logger": other}, _log_hint(other, error)) is not None


def test_keeps_http_errors_without_explicit_outcome_classification():
    for code in (400, 401, 402, 403, 404, 422, 429, 500, 503):
        assert before_send({}, _hint(_Exc(code))) is not None


def test_feature_denial_requires_the_actual_exception_type():
    class FeatureUnavailable(Exception):
        status_code = 402

    assert before_send({}, _hint(FeatureUnavailable("synthetic"))) is not None
    event = {
        "exception": {"values": [{"type": "FeatureUnavailable", "value": "synthetic"}]}
    }
    # No live exception in the hint: serialized names are not a type check.
    for hint in ({}, {"exc_info": (None,)}, {"exc_info": "FeatureUnavailable"}):
        assert before_send(event, hint) is event


def test_keeps_messages_that_only_resemble_expected_outcomes():
    for message in (
        "trace_payload_not_found_in_redis",
        "Failed to load vertex credentials",
    ):
        assert before_send({"message": message}, {}) is not None


def test_only_drops_litellm_credential_records_from_its_own_logger():
    with pytest.raises(MalformedError, match="missing fields token_uri") as caught:
        service_account.Credentials.from_service_account_info(
            {"type": "service_account", "client_email": "test@example.invalid"}
        )
    error = caught.value
    msg = (
        "Failed to load vertex credentials. Check to see if credentials "
        f"containing partial/invalid information. Error: {error}"
    )
    event = {"logger": "LiteLLM", "message": msg}
    assert before_send(event, _log_hint("LiteLLM", error, msg)) is None
    # LiteLLM also catches SDK setup and network failures at this call site.
    for unexpected in (None, ImportError(), ConnectionError()):
        assert before_send(event, _log_hint("LiteLLM", unexpected, msg)) is event
    # The same words in a direct capture or elsewhere in an error aren't enough.
    assert before_send(event, _hint(error)) is event
    for other_msg in (f"unexpected parsing error: {msg}", None, {"message": msg}):
        assert before_send(event, _log_hint("LiteLLM", error, other_msg)) is event
    for name in ("model_hub.utils.utils", "LiteLLM Router", "LiteLLM.child", "litellm"):
        event = {"logger": name, "message": msg}
        assert before_send(event, _log_hint(name, error, msg)) is event


@pytest.fixture
def vertex_capture(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    from litellm.llms.vertex_ai.vertex_llm_base import VertexBase

    # Keep the production hooks, frame policy and scrubber. Replace the
    # transport and don't auto-instrument unrelated packages in the test process.
    transport = EnvelopeTransport()
    real_init = sentry_sdk.init

    def recording_init(**options):
        return real_init(**options, transport=transport, default_integrations=False)

    monkeypatch.setattr(sentry_sdk, "init", recording_init)
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(sentry, "SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setattr(sentry, "_initialized_components", set())
    scope = sentry_sdk.get_global_scope()
    previous = scope.client
    with sentry_sdk.isolation_scope() as isolated:
        isolated.clear_breadcrumbs()
        try:
            assert sentry.init_sentry(component="temporal")
            assert not sentry_sdk.get_client().options["include_local_variables"]
            yield VertexBase(), transport.events
        finally:
            if scope.client is not previous:
                scope.client.close()
            scope.set_client(previous)


# Deliberately invalid test values, never signing material or usable tokens.
_TEST_KEY = "SENTINEL-PK-vertex-privacy"
_TEST_SECRET = "SENTINEL-CS-vertex-privacy"
_TEST_REFRESH = "SENTINEL-RT-vertex-privacy"


def _capture_later_failure():
    # A separate traceback, so the only shared context is the breadcrumb trail.
    try:
        raise LookupError("unrelated failure")
    except LookupError:
        sentry_sdk.capture_exception()


@pytest.mark.parametrize(
    ("endpoint_result", "error_type", "match", "event_count"),
    [
        pytest.param(
            (
                True,
                {"access_token": "test-token", "expires_in": "not an integer"},
                False,
            ),
            ValueError,
            "not an integer",
            1,
            id="malformed-expires-in",
        ),
        pytest.param(
            (
                False,
                {"error": "invalid_grant", "error_description": "Token revoked"},
                False,
            ),
            RefreshError,
            "invalid_grant",
            0,
            id="invalid-grant",
        ),
        pytest.param(
            (False, {"error": "invalid_client"}, False),
            RefreshError,
            "invalid_client",
            0,
            id="invalid-client",
        ),
        pytest.param(
            (
                False,
                {
                    "error": "server_error",
                    "error_description": "invalid_grant: Token revoked",
                },
                True,
            ),
            RefreshError,
            "server_error",
            1,
            id="server-error",
        ),
        pytest.param(
            (
                False,
                {"error": "invalid_grant", "error_description": "Token revoked"},
                True,
            ),
            RefreshError,
            "invalid_grant",
            1,
            id="retryable-invalid-grant",
        ),
        pytest.param(None, InvalidValue, _TEST_KEY, 1, id="invalid-key-value"),
        pytest.param(
            RuntimeError("unexpected token endpoint failure"),
            RuntimeError,
            "unexpected token endpoint failure",
            1,
            id="unexpected-runtime-error",
        ),
    ],
)
def test_vertex_token_endpoint_sentry_events(
    vertex_capture, endpoint_result, error_type, match, event_count
):
    vertex, events = vertex_capture
    if error_type is InvalidValue:
        # google-auth's key converter includes the rejected value in its diagnostic.
        credentials = {
            "type": "service_account",
            "client_email": "test@example.invalid",
            "token_uri": "https://example.invalid/token",
            "private_key": [_TEST_KEY],
        }
    else:
        credentials = {
            "type": "authorized_user",
            "client_id": "test-id",
            "client_secret": _TEST_SECRET,
            "refresh_token": _TEST_REFRESH,
        }
    with patch("google.oauth2._client._token_endpoint_request_no_throw") as endpoint:
        if isinstance(endpoint_result, Exception):
            endpoint.side_effect = endpoint_result
        else:
            endpoint.return_value = endpoint_result
        with pytest.raises(error_type, match=match):
            vertex.get_access_token(credentials, project_id="test-project")
        assert endpoint.call_count == int(error_type is not InvalidValue)

    # Compare only counts/types, never print envelopes or raw frame locals on failure.
    reported = len(events)
    assert reported == event_count
    if reported:
        error = events[0]["exception"]["values"][-1]["type"]
        assert error == error_type.__name__

    _capture_later_failure()
    total = len(events)
    assert total == reported + 1
    later_type = events[-1]["exception"]["values"][-1]["type"]
    assert later_type == "LookupError"
    for index, event in enumerate(events):
        serialized = json.dumps(event)
        if any(
            marker in serialized for marker in (_TEST_KEY, _TEST_SECRET, _TEST_REFRESH)
        ):
            pytest.fail(
                f"Credential marker present in serialized event {index + 1}/{total}"
            )


def test_expected_outcome_loggers_are_dropped_by_before_send_alone():
    """Every client init_sentry creates gets the drop through before_send; no
    import-time global processor applies it to unrelated (test) clients."""
    assert not [
        processor
        for processor in global_event_processors
        if getattr(processor, "__module__", "").startswith("tfc.")
    ]
    name = "django.security.DisallowedHost"
    assert before_send({"logger": name}, _log_hint(name)) is None


def test_drops_only_the_posthog_sdk_dropped_batch_record():
    """The SDK's dropped-batch record is reported by our on_error warning; any
    other PostHog record, and our own wrapper's errors, stay issues."""
    error = ConnectionError("synthetic upload failure")
    upload = "error uploading: %s"
    for exc in (None, error):
        event = {"logger": "posthog", "message": "x"}
        assert before_send(event, _log_hint("posthog", exc, upload)) is None
    for name, msg in (
        ("posthog", "on_error handler failed: %s"),
        ("posthog", "[FEATURE FLAGS] Error loading feature flags: synthetic"),
        ("posthog", None),
        ("posthog.child", upload),
        ("posthogx", upload),
        ("analytics.posthog_util", upload),
    ):
        event = {"logger": name, "message": "x"}
        assert before_send(event, _log_hint(name, error, msg)) is not None


# Real errors: kept


def test_keeps_real_application_errors():
    event = {"logger": "tracer.utils.eval", "message": "unexpected boom"}
    assert before_send(event, {}) is not None


def test_keeps_real_exception():
    assert before_send({}, _hint(ValueError("genuine bug"))) is not None


# Scrubbing


def test_sensitive_key_detection():
    assert _is_sensitive_key("Authorization")
    assert _is_sensitive_key("X-Api-Key")
    assert _is_sensitive_key("password")
    assert _is_sensitive_key("environment_values")
    assert _is_sensitive_key("credential_values")
    # Loops over submitted values name their local for this rule.
    assert _is_sensitive_key("secret_value")
    assert not _is_sensitive_key("user_id")


@pytest.mark.parametrize(
    "key",
    ["env", "ENV", "Environment", "env_values", "Secret-Values", "variable_values"],
)
def test_value_map_keys_follow_the_usage_record_rule(key):
    from mcp_server.usage_helpers import is_redacted_param

    assert _is_sensitive_key(key)
    assert is_redacted_param(key)


def test_event_scrubber_names_the_value_map_keys():
    denylist = _event_scrubber().denylist
    for name in ("env", "environment", "env_values", "secret_values"):
        assert name in denylist


@pytest.mark.parametrize(
    "text",
    [
        "upstream rejected Bearer qa-opaque-value",
        "retry with BEARER eyJhbGciOiJIUzI1NiJ9.e30.c2ln",
        "upstream rejected Bearer abcdefghijklmnopqrstuvwxyz",
        'upstream rejected Bearer "a b"',
        "upstream rejected Bearer %r",
        "upstream rejected `Bearer qa-opaque-value`",
        "upstream rejected Bearer\tqa-opaque-value",
        "upstream rejected Bearer\nqa-opaque-value",
        "upstream rejected Bearer   qa-opaque-value",
        "bearer:qa-opaque-value",
        "bearer=abc",
        "bearer => abc",
        '{"bearer": "qa-opaque-value"}',
        "bearer='qa-opaque-value'",
        "\u201cbearer\u201d: qa-opaque-value",
        "[('Bearer', 'qa-opaque-value')]",
        '["Bearer", "qa-opaque-value"]',
        "first the bearer of the news, then Bearer qa-opaque-value",
        # URL- or form-encoded, or glued by a non-word separator.
        "callback rejected Bearer%20eyJ0eXAi1",
        "callback rejected Bearer%3Dabc",
        "callback rejected Bearer+tok-123",
        "callback rejected Bearer+abc",
        "upstream rejected Bearer;abc",
        "upstream rejected Bearer(abc)",
        "upstream rejected Bearer|abc",
        "upstream rejected Bearer/abc",
        "upstream rejected Bearer%r",
        # A percent-escape next to the scheme, or a label in front of it.
        "callback rejected x%20Bearer%20qa-opaque-value",
        "callback rejected %2520Bearer%2520qa-opaque-value",
        "callback rejected B%65arer%20qa-opaque-value",
        "callback rejected x%25252520Bearer%25252520qa-opaque-value",
        "flag bearer: Bearer qa-opaque-value",
        "retry as bearer, bearer qa-opaque-value",
    ],
)
def test_scrub_text_redacts_a_bearer_value(text):
    assert sentry._scrub_text(text) == _REDACTED


@pytest.mark.parametrize(
    "text",
    [
        "standard-bearer of the release",
        "the bearer bonds matured",
        "flag bearer: the team lead",
        "bearer, the person",
        "who is the bearer?",
        "the bearer is.",
        "bearers 12 left",
        "Bearer scheme rejected",
        "unsupported auth scheme bearer",
        # Source excerpts that only name the scheme's prefix literal.
        '        if not auth_header.startswith("Bearer "):',
        "    expected 'Bearer ' prefix",
        "standard%20bearer of the release",
        "flag bearer: bearer of the news",
        "100% of jobs finished",
        "route /jobs%2Fdaily finished",
    ],
)
def test_scrub_text_keeps_ordinary_uses_of_bearer(text):
    assert sentry._scrub_text(text) == text


def test_scrub_redacts_an_agent_check_payloads_values():
    scrubbed = _scrub(
        {"agent": {"connector": "livekit"}, "credential_values": {"K": "v"}}
    )
    assert scrubbed == {
        "agent": {"connector": "livekit"},
        "credential_values": _REDACTED,
    }


def test_scrub_redacts_nested_secrets():
    scrubbed = _scrub({"ok": 1, "token": "abc", "nested": {"password": "p"}})
    assert scrubbed["ok"] == 1
    assert scrubbed["token"] == _REDACTED
    assert scrubbed["nested"]["password"] == _REDACTED


def test_before_send_scrubs_request_and_extra():
    event = {
        "logger": "tracer.views.foo",
        "message": "real error",
        "request": {
            "headers": {"Authorization": "Bearer secret", "Accept": "application/json"},
            "cookies": {"sessionid": "xyz"},
            "query_string": "api_key=leak&page=1",
        },
        "extra": {"api_key": "leak", "count": 5},
    }
    out = before_send(event, {})
    assert out is not None
    assert out["request"]["headers"] == {"Accept": "application/json"}
    assert out["request"]["query_string"] == _REDACTED
    assert out["request"]["cookies"] == _REDACTED  # cookies redacted wholesale
    assert "api_key" not in out["extra"]
    assert out["extra"]["count"] == 5


def test_scrubber_redacts_the_gateway_provider_key_in_frame_locals():
    """The scrubber init_sentry installs matches whole key names, so the AgentCC
    header that carries an org's own provider key must be listed in full."""
    headers = {
        "Authorization": "Bearer internal-secret",
        "X-AgentCC-Provider-Key": "org-provider-secret",
        "Content-Type": "application/json",
    }
    event = {
        "exception": {
            "values": [{"stacktrace": {"frames": [{"vars": {"headers": headers}}]}}]
        },
        "request": {"headers": dict(headers)},
    }
    _event_scrubber().scrub_event(event)
    [value] = event["exception"]["values"]
    scrubbed = value["stacktrace"]["frames"][0]["vars"]["headers"]
    assert scrubbed["Content-Type"] == "application/json"
    for sent in (scrubbed, event["request"]["headers"]):
        assert "internal-secret" not in str(sent)
        assert "org-provider-secret" not in str(sent)
    # The substring scrubber used by before_send agrees.
    assert _scrub(headers)["X-AgentCC-Provider-Key"] == _REDACTED


def test_scrub_event_is_resilient_to_unexpected_shapes():
    # Non-dict request/extra must not raise.
    event = {"request": "not-a-dict", "extra": None, "message": "x"}
    _scrub_event(event)  # should be a no-op, not an error


def test_before_send_handles_unexpected_logentry_shape():
    event = {"logger": "tracer.views.foo", "message": "real error", "logentry": "x"}
    assert before_send(event, {}) is not None


def test_transaction_scrubber_accepts_list_breadcrumbs():
    event = {
        "breadcrumbs": [
            {
                "data": {
                    "url": "https://example.test/telemetry/registration/",
                    "body": "secret",
                    "data": {"token": "secret"},
                    "method": "POST",
                }
            },
            "unexpected-shape",
            {"data": "unexpected-shape"},
        ]
    }

    out = _scrub_event(event)

    assert out is event
    assert out["breadcrumbs"][0]["data"] == {
        "method": "POST",
    }


def test_transaction_scrubber_keeps_mapping_breadcrumb_contract():
    event = {
        "breadcrumbs": {
            "values": [
                {
                    "data": {
                        "url": "https://example.test/telemetry/heartbeat/",
                        "request_body": "secret",
                    }
                }
            ]
        }
    }

    out = _scrub_event(event)

    assert out["breadcrumbs"]["values"][0]["data"] == {}


def test_a_frame_with_no_module_drops_every_frames_vars():
    """Unknown modules are no exception to the no-locals policy."""
    frames = [
        {"function": "<generated>", "vars": {"batch": "span text"}},
        {"module": "accounts.views", "vars": {"user_id": "1"}},
    ]
    event = {"threads": {"values": [{"stacktrace": {"frames": frames}}]}}

    out = before_send(event, {})

    assert out is not None
    assert [
        f for f in out["threads"]["values"][0]["stacktrace"]["frames"] if "vars" in f
    ] == []


@pytest.mark.parametrize(
    "module",
    [
        "tracer.utils.trace_ingestion",
        "tracer.utils.otel.media",
        "tracer.utils.otel_metrics",
        "tracer.utils",
        "<template>",
    ],
)
def test_supplied_frames_keep_location_not_locals_regardless_of_module(module):
    frames = [
        {"module": module, "lineno": 7, "vars": {"batch": "span text"}},
        {"module": "accounts.views", "vars": {"user_id": "1"}},
    ]
    event = {"exception": {"values": [{"stacktrace": {"frames": frames}}]}}

    out = before_send(event, {})

    assert out is not None
    [value] = out["exception"]["values"]
    assert value["stacktrace"]["frames"] == [
        {"module": module, "lineno": 7},
        {"module": "accounts.views"},
    ]


def test_frame_budget_is_shared_and_checked_before_iteration(monkeypatch):
    class NonIterableFrames(list):
        def __iter__(self):
            pytest.fail("the hook iterated uninspectable frames before checking bounds")

    monkeypatch.setattr(sentry, "_MAX_FRAMES", 3)
    event = {
        "stacktrace": {"frames": [{"lineno": 2, "vars": {}}, {"lineno": 3}]},
        "exception": {
            "values": [
                {
                    "type": "LookupError",
                    "value": "unverified detail",
                    "raw_stacktrace": {"frames": [{"vars": {"detail": "raw"}}]},
                    "stacktrace": {"frames": [{"vars": {}}, {"vars": {}}]},
                }
            ]
        },
        "threads": {
            "values": [
                {"stacktrace": {"frames": NonIterableFrames([{}, {}])}},
                {"stacktrace": {"frames": [{"lineno": 9, "vars": {}}]}},
            ]
        },
    }


# MCP and connector secrets (review fix round 1): the vault's create and
# rotate, the catalogue add and the connection probe carry a customer's secret
# under names the key scrubber cannot tell from ordinary ones.

CANARY = "fake-fr1-sentry-canary-not-real"
MCP_SECRET_PATHS = (
    "/agentcc/mcp/credentials/",
    "/agentcc/mcp/credentials/0b7c9a3e-5f1d-4c39-9d1e-2a6f3b8c4d10/rotate/",
    "/agentcc/connectors/apps/acme-docs/add/",
    "/agentcc/mcp/probe/",
)


def _frame(module, variables):
    return {"module": module, "function": "f", "vars": variables}


def _event_with_frames(frames, request=None, thread_frames=()):
    event = {
        "logger": "django.request",
        "message": "Internal Server Error",
        "exception": {"values": [{"stacktrace": {"frames": list(frames)}}]},
        "threads": {"values": [{"stacktrace": {"frames": list(thread_frames)}}]},
    }
    if request is not None:
        event["request"] = request
    return event


def _secret_route_event(path):
    return _event_with_frames(
        [
            _frame("rest_framework.views", {"request": "<Request>", "body": CANARY}),
            _frame("agentcc.views.mcp_credentials", {"data": {"value": CANARY}}),
        ],
        request={
            "url": f"https://app.example.test{path}",
            "method": "POST",
            "data": {
                "value": CANARY,
                "credential": {"value": CANARY},
                "auth": {"type": "bearer", "value": CANARY},
            },
        },
        thread_frames=[_frame("django.core.handlers.base", {"raw": CANARY})],
    )


def _all_frames(event):
    return [
        frame
        for section in ("exception", "threads")
        for value in event[section]["values"]
        for frame in value["stacktrace"]["frames"]
    ]


@pytest.mark.parametrize("path", MCP_SECRET_PATHS)
def test_before_send_strips_mcp_secret_routes(path):
    out = before_send(_secret_route_event(path), {})
    assert out is not None
    assert CANARY not in json.dumps(out)
    assert "data" not in out["request"]
    assert out["request"]["url"].endswith(path)
    assert all("vars" not in frame for frame in _all_frames(out))


@pytest.mark.parametrize("path", MCP_SECRET_PATHS)
def test_transaction_hook_strips_mcp_secret_routes(path):
    event = _secret_route_event(path)
    event["type"] = "transaction"
    out = sentry_logging._before_send_transaction(event, {})
    assert CANARY not in json.dumps(out)
    assert "data" not in out["request"]


def test_other_routes_keep_their_body_and_frames():
    event = _event_with_frames(
        [_frame("tracer.views.spans", {"value": "kept", "token": "t"})],
        request={
            "url": "https://app.example.test/agentcc/org-configs/",
            "method": "POST",
            "data": {"name": "kept", "token": "t"},
        },
    )
    out = before_send(event, {})
    assert out["request"]["data"] == {"name": "kept", "token": _REDACTED}
    (frame,) = out["exception"]["values"][0]["stacktrace"]["frames"]
    assert frame["vars"] == {"value": "kept", "token": _REDACTED}


def test_agentcc_frames_lose_the_names_that_hold_a_secret():
    """With no request on the event (a push from a task), the app's agentcc
    frames lose value and credential, nested too; other frames keep them."""
    event = _event_with_frames(
        [
            _frame(
                "agentcc.services.mcp_credentials",
                {
                    "value": CANARY,
                    "pushed": {"github": {"type": "bearer", "value": CANARY}},
                    "server_id": "github",
                },
            ),
            _frame(
                "agentcc.views.connector_catalog",
                {
                    "data": {"credential": {"value": CANARY}, "mode": "agent"},
                    "credential": CANARY,
                    "Credentials": [CANARY],
                    "app_id": "acme-docs",
                },
            ),
            _frame("tfc.utils.api_contracts", {"value": "kept"}),
        ],
        thread_frames=[_frame("agentcc.services.config_push", {"value": CANARY})],
    )
    out = before_send(event, {})
    assert CANARY not in json.dumps(out)
    vault, view, contracts = out["exception"]["values"][0]["stacktrace"]["frames"]
    assert vault["vars"] == {
        "value": _REDACTED,
        "pushed": {"github": {"type": "bearer", "value": _REDACTED}},
        "server_id": "github",
    }
    assert view["vars"] == {
        "data": {"credential": _REDACTED, "mode": "agent"},
        "credential": _REDACTED,
        "Credentials": _REDACTED,
        "app_id": "acme-docs",
    }
    assert contracts["vars"] == {"value": "kept"}


def test_agentcc_frames_lose_a_raw_gateway_key():
    """A new gateway key is held in clear in the app's agentcc frames: as
    ``raw_key`` (release's key create, the Omega EE agent key mint) and as
    ``key`` in the gateway's answer to the create. Both are redacted, with or
    without a request on the event; another frame keeps an ordinary ``key``."""
    key = "fake-fr2-gateway-key-canary-not-real"
    event = _event_with_frames(
        [
            _frame(
                "agentcc.services.auth_bridge",
                {
                    "raw_key": key,
                    "result": {"id": "key_1", "key": key, "key_prefix": "fake-fr2"},
                    "name": "CI key",
                },
            ),
            _frame(
                "agentcc.services.mcp_service_provisioning",
                {"raw_key": key, "made": "key_1"},
            ),
            _frame("tracer.views.spans", {"key": "kept"}),
        ],
        thread_frames=[
            _frame("agentcc.views.mcp_service_provisioning", {"raw_key": key})
        ],
    )
    out = before_send(event, {})
    assert key not in json.dumps(out)
    bridge, mint, other = out["exception"]["values"][0]["stacktrace"]["frames"]
    assert bridge["vars"] == {
        "raw_key": _REDACTED,
        "result": {"id": "key_1", "key": _REDACTED, "key_prefix": "fake-fr2"},
        "name": "CI key",
    }
    assert mint["vars"] == {"raw_key": _REDACTED, "made": "key_1"}
    assert other["vars"] == {"key": "kept"}

    served = _event_with_frames(
        [_frame("agentcc.views.api_key", {"raw_key": key, "result": {"key": key}})],
        request={
            "url": "https://app.example.test/agentcc/api-keys/",
            "method": "POST",
            "data": {"name": "CI key"},
        },
    )
    out = before_send(served, {})
    assert key not in json.dumps(out)
    assert out["request"]["data"] == {"name": "CI key"}
