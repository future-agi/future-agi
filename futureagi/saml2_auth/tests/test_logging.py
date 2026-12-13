from __future__ import annotations

import contextlib
import io
import logging

import pytest

from saml2_auth.tests.log_capture import capture_security_logging

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def test_no_traceback_with_request_body_on_deny():
    """SAML dependency diagnostics must not serialize an assertion-like marker."""

    marker = "SAMLResponse=<saml:Assertion>private-marker@example.test</saml:Assertion>"
    dependency = logging.getLogger("saml2.response")
    # Logging is reconfigured while sys.stderr is still pytest's own capture
    # file: under capsys, closing an earlier handler bound to that file (absl's,
    # once rouge_score is imported) would close pytest's capture and end the run.
    stderr = io.StringIO()
    try:
        raise ValueError(marker)
    except ValueError:
        with capture_security_logging() as captured:
            with contextlib.redirect_stderr(stderr):
                dependency.error(
                    "signature processing failed: %s", marker, exc_info=True
                )

    rendered = captured.rendered + stderr.getvalue()
    assert "private-marker@example.test" not in rendered
    assert "SAMLResponse" not in rendered
    assert "Traceback" not in rendered


def test_acs_store_failure_scrubs_assertion_from_sentry_locals(monkeypatch):
    """Review finding 1 (P1): an uncaught database error while storing the ACS
    candidate must not export the raw assertion through Sentry stack locals.

    Sentry captures local variables (include_local_variables=True). The ACS
    view holds the decoded assertion in `saml_response` and `payload` when it
    calls store_candidate; if that raises, those locals ride the exception
    stack frame. The scrubber must redact them before the event leaves.
    """

    import base64
    import json

    from tfc.logging.sentry import _scrub_event

    marker = "<saml:Assertion>private-marker@example.test</saml:Assertion>"
    event = {
        "exception": {
            "values": [
                {
                    "type": "OperationalError",
                    "value": "database unavailable",
                    "stacktrace": {
                        "frames": [
                            {
                                "filename": "saml2_auth/views.py",
                                "function": "post",
                                # As the view holds them: the posted field is
                                # still base64, so it carries no XML marker.
                                "vars": {
                                    "saml_response": base64.b64encode(
                                        marker.encode()
                                    ).decode(),
                                    "payload": repr(marker.encode()),
                                    "relay_state": "server-issued-relay",
                                },
                            }
                        ]
                    },
                }
            ]
        }
    }
    _scrub_event(event)
    rendered = json.dumps(event)
    assert "private-marker@example.test" not in rendered
    assert "<saml:Assertion>" not in rendered
    assert base64.b64encode(marker.encode()).decode() not in rendered
    assert "server-issued-relay" not in rendered


def test_acs_body_is_not_copied_onto_the_tracing_span():
    """Verifier finding 1 (P1): the ACS form body must never reach a tracing span.

    OTelContextMiddleware copies request.POST onto the current span unless the
    path is sensitive. The ACS endpoint receives the raw
    SAMLResponse, so /saml2_auth/ must be treated as sensitive or the assertion
    is exported on every request, success or failure.
    """

    from tfc.telemetry.middleware import is_sensitive_body_path

    assert is_sensitive_body_path("/saml2_auth/acs/"), (
        "ACS path is not excluded from request-body span capture"
    )


def test_denials_log_their_own_reason(api_client, idp_a):
    """The response stays generic; the security log says what actually happened."""

    with capture_security_logging() as captured:
        api_client.get("/saml2_auth/idp-login/", {"email": "nobody@example.test"})
        api_client.post(
            "/saml2_auth/acs/",
            {"RelayState": "never-issued", "SAMLResponse": "PHNhbWxwOlJlc3BvbnNlLz4="},
        )

    assert "identity_missing" in captured.rendered
    assert "attempt_unavailable" in captured.rendered


def test_capture_leaves_the_test_logging_setup_as_it_found_it():
    """The production config it applies makes temporalio stop propagating;
    left in place, caplog in later tests never sees temporal activity logs."""

    temporalio = logging.getLogger("temporalio")
    before = (temporalio.propagate, list(temporalio.handlers), temporalio.level)

    with capture_security_logging():
        pass

    assert (temporalio.propagate, list(temporalio.handlers), temporalio.level) == before
