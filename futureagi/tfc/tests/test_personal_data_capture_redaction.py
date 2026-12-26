"""Regression tests keeping email and full_name out of spans, logs and Temporal."""

import asyncio
import json
import logging
import smtplib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import structlog
from django.http import HttpResponse, JsonResponse
from django.test import RequestFactory
from structlog.testing import capture_logs
from temporalio.api.failure.v1 import Failure
from temporalio.converter import DataConverter
from temporalio.testing import ActivityEnvironment

from tfc.logging.config import get_logging_config, get_processors
from tfc.logging.processors import drop_user_email, redact_clickhouse_query_sql
from tfc.logging.signals import bind_user_and_org_context
from tfc.logging.temporal.logger import bind_context, configure_temporal_logging
from tfc.telemetry.context import set_user_context
from tfc.telemetry.middleware import OTelContextMiddleware
from tfc.telemetry.naming import django_response_hook
from tfc.temporal.drop_in.decorator import _create_real_activity
from tfc.utils import email as email_module
from tfc.utils.email import SMTPDeliveryError, email_helper, sanitize_smtp_exception
from tfc.utils.email_unsubscribe import INTEGRATION_ERRORS, Link

pytestmark = pytest.mark.unit

SAMPLE_EMAIL = "ada.lovelace@example.test"
SAMPLE_FULL_NAME = "Ada Lovelace"
USER_ID = "user-0001"
ORG_ID = "org-0002"
WORKSPACE_ID = "ws-0003"
SEND_TARGET = "tfc.utils.email.EmailMultiAlternatives.send"
LINKS_TARGET = "tfc.utils.email_unsubscribe.recipient_links"
LINK_URL_TARGET = "tfc.utils.email_unsubscribe.link_url"


def _attributes(span: MagicMock) -> dict[str, object]:
    return {call.args[0]: call.args[1] for call in span.set_attribute.call_args_list}


def _authenticated_user() -> SimpleNamespace:
    org = SimpleNamespace(id=ORG_ID, name="Acme")
    return SimpleNamespace(
        is_authenticated=True,
        id=USER_ID,
        email=SAMPLE_EMAIL,
        organization_id=ORG_ID,
        organization=org,
    )


def _refused_recipient_error() -> smtplib.SMTPRecipientsRefused:
    detail = f"5.1.1 <{SAMPLE_EMAIL}>: Recipient address rejected: User unknown"
    return smtplib.SMTPRecipientsRefused({SAMPLE_EMAIL: (550, detail.encode())})


class TestSpanBodyRedaction:
    def test_json_request_body_redacts_email_and_full_name(self, settings):
        settings.OTEL_CAPTURE_REQUEST_BODY = True
        payload = {
            "email": SAMPLE_EMAIL,
            "full_name": SAMPLE_FULL_NAME,
            "name": "Acme Workspace",
            "profile": {"user_email": SAMPLE_EMAIL, "fullName": SAMPLE_FULL_NAME},
            "members": [
                {
                    "email": SAMPLE_EMAIL,
                    "full-name": SAMPLE_FULL_NAME,
                    "role": "member",
                }
            ],
        }
        request = RequestFactory().post(
            "/tracer/example/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        span = MagicMock()
        middleware = OTelContextMiddleware(lambda req: HttpResponse())

        middleware._capture_request(span, request)

        attrs = _attributes(span)
        assert SAMPLE_EMAIL not in str(attrs)
        assert SAMPLE_FULL_NAME not in str(attrs)
        captured = json.loads(str(attrs["http.request.body"]))
        assert captured["email"] == "[REDACTED]"
        assert captured["full_name"] == "[REDACTED]"
        assert captured["name"] == "Acme Workspace"
        assert captured["profile"] == {
            "user_email": "[REDACTED]",
            "fullName": "[REDACTED]",
        }
        assert captured["members"] == [
            {
                "email": "[REDACTED]",
                "full-name": "[REDACTED]",
                "role": "member",
            }
        ]

    def test_list_body_form_body_and_query_redact_email_and_full_name(self, settings):
        settings.OTEL_CAPTURE_REQUEST_BODY = True
        middleware = OTelContextMiddleware(lambda req: HttpResponse())

        list_payload = [
            {
                "email": SAMPLE_EMAIL,
                "full_name": SAMPLE_FULL_NAME,
                "role": "admin",
            }
        ]
        list_request = RequestFactory().post(
            "/tracer/example/",
            data=json.dumps(list_payload),
            content_type="application/json",
        )
        list_span = MagicMock()
        middleware._capture_request(list_span, list_request)
        list_attrs = _attributes(list_span)
        assert SAMPLE_EMAIL not in str(list_attrs)
        assert SAMPLE_FULL_NAME not in str(list_attrs)
        assert json.loads(str(list_attrs["http.request.body"])) == [
            {"email": "[REDACTED]", "full_name": "[REDACTED]", "role": "admin"}
        ]

        form_payload = {
            "email": SAMPLE_EMAIL,
            "full_name": SAMPLE_FULL_NAME,
            "action": "invite",
        }
        form_request = RequestFactory().post("/tracer/example/", form_payload)
        form_span = MagicMock()
        middleware._capture_request(form_span, form_request)
        form_attrs = _attributes(form_span)
        assert SAMPLE_EMAIL not in str(form_attrs)
        assert SAMPLE_FULL_NAME not in str(form_attrs)
        assert json.loads(str(form_attrs["http.request.body"])) == {
            "email": "[REDACTED]",
            "full_name": "[REDACTED]",
            "action": "invite",
        }

        query_params = {
            "email": SAMPLE_EMAIL,
            "full_name": SAMPLE_FULL_NAME,
            "page": "1",
        }
        query_request = RequestFactory().get("/tracer/example/", query_params)
        query_span = MagicMock()
        middleware._capture_request(query_span, query_request)
        query_attrs = _attributes(query_span)
        assert SAMPLE_EMAIL not in str(query_attrs)
        assert SAMPLE_FULL_NAME not in str(query_attrs)
        assert json.loads(str(query_attrs["http.query_params"])) == {
            "email": "[REDACTED]",
            "full_name": "[REDACTED]",
            "page": "1",
        }

    def test_json_error_response_body_redacts_email_and_full_name(self, settings):
        settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True
        request = RequestFactory().post("/tracer/example/")
        request.user = SimpleNamespace(is_authenticated=False)
        response = JsonResponse(
            {
                "detail": "invalid_input",
                "email": SAMPLE_EMAIL,
                "full_name": SAMPLE_FULL_NAME,
            },
            status=400,
        )
        span = MagicMock()
        middleware = OTelContextMiddleware(lambda req: response)

        middleware._capture_response(span, request, response, 4.2)

        attrs = _attributes(span)
        assert SAMPLE_EMAIL not in str(attrs)
        assert SAMPLE_FULL_NAME not in str(attrs)
        assert json.loads(str(attrs["http.response.body"])) == {
            "detail": "invalid_input",
            "email": "[REDACTED]",
            "full_name": "[REDACTED]",
        }


class TestUserEmailContextDropped:
    def test_signal_binds_ids_without_user_email(self):
        request = RequestFactory().get("/health/", HTTP_X_WORKSPACE_ID=WORKSPACE_ID)
        request.user = _authenticated_user()
        structlog.contextvars.clear_contextvars()
        try:
            bind_user_and_org_context(request, logger=None)
            ctx = structlog.contextvars.get_contextvars()
        finally:
            structlog.contextvars.clear_contextvars()

        assert ctx["user_id"] == USER_ID
        assert ctx["organization_id"] == ORG_ID
        assert ctx["workspace_id"] == WORKSPACE_ID
        assert "user_email" not in ctx
        assert SAMPLE_EMAIL not in str(ctx)

    def test_otel_middleware_context_and_naming_keep_ids_without_email(self):
        request = RequestFactory().get("/health/")
        request.user = _authenticated_user()
        span = MagicMock()
        span.is_recording.return_value = True
        middleware = OTelContextMiddleware(lambda req: HttpResponse())

        structlog.contextvars.clear_contextvars()
        try:
            with patch("tfc.telemetry.context.get_current_span", return_value=span):
                middleware._capture_user_context(span, request)
            ctx = structlog.contextvars.get_contextvars()
        finally:
            structlog.contextvars.clear_contextvars()

        attrs = _attributes(span)
        assert attrs["enduser.id"] == USER_ID
        assert attrs["organization.id"] == ORG_ID
        assert "enduser.email" not in attrs
        assert SAMPLE_EMAIL not in str(attrs)
        assert ctx["user_id"] == USER_ID
        assert ctx["organization_id"] == ORG_ID
        assert "user_email" not in ctx
        assert SAMPLE_EMAIL not in str(ctx)

        direct_span = MagicMock()
        direct_span.is_recording.return_value = True
        with patch("tfc.telemetry.context.get_current_span", return_value=direct_span):
            set_user_context(
                user_id=USER_ID,
                user_email=SAMPLE_EMAIL,
                organization_id=ORG_ID,
                organization_name="Acme",
            )
        direct_attrs = _attributes(direct_span)
        assert direct_attrs["enduser.id"] == USER_ID
        assert direct_attrs["organization.id"] == ORG_ID
        assert "enduser.email" not in direct_attrs
        assert SAMPLE_EMAIL not in str(direct_attrs)

        hook_span = MagicMock()
        hook_span.is_recording.return_value = True
        django_response_hook(hook_span, request, HttpResponse())
        hook_attrs = _attributes(hook_span)
        assert hook_attrs["enduser.id"] == USER_ID
        assert "enduser.email" not in hook_attrs
        assert SAMPLE_EMAIL not in str(hook_attrs)

    def test_structlog_chains_and_temporal_bind_context_drop_user_email(self, tmp_path):
        event = {
            "event": "request_finished",
            "user_id": USER_ID,
            "user_email": SAMPLE_EMAIL,
        }
        cleaned = drop_user_email(None, "info", dict(event))
        assert cleaned == {"event": "request_finished", "user_id": USER_ID}

        assert drop_user_email in get_processors()
        logging_cfg = get_logging_config(str(tmp_path))
        foreign_chain = logging_cfg["formatters"]["structured"]["foreign_pre_chain"]
        assert drop_user_email in foreign_chain

        with patch.object(structlog, "configure") as configure_mock:
            configure_temporal_logging()
        temporal_processors = configure_mock.call_args.kwargs["processors"]
        assert drop_user_email in temporal_processors

        structlog.contextvars.clear_contextvars()
        try:
            bind_context(
                user_id=USER_ID,
                user_email=SAMPLE_EMAIL,
                organization_id=ORG_ID,
            )
            ctx = structlog.contextvars.get_contextvars()
        finally:
            structlog.contextvars.clear_contextvars()
        assert ctx == {"user_id": USER_ID, "organization_id": ORG_ID}

    def test_clickhouse_query_processor_replaces_sql_with_fingerprint_and_tables(
        self, tmp_path
    ):
        q1 = (
            "/* fetch */ SELECT span_id FROM default.spans "
            "JOIN trace_evals ON spans.id = trace_evals.span_id "
            "WHERE user_email = 'alice@example.com' AND latency_ms > 250"
        )
        q2 = (
            "SELECT span_id\nFROM default.spans\n"
            "JOIN trace_evals ON spans.id = trace_evals.span_id\n"
            "WHERE user_email = 'bob@other.org' AND latency_ms > 9999 -- note"
        )
        ev1 = redact_clickhouse_query_sql(
            None,
            "info",
            {
                "event": "ClickHouse read query completed",
                "query": q1,
                "backend": "clickhouse",
            },
        )
        ev2 = redact_clickhouse_query_sql(
            None,
            "info",
            {
                "event": "ClickHouse read query completed",
                "query": q2,
                "backend": "clickhouse",
            },
        )

        assert "query" not in ev1 and "query" not in ev2
        assert ev1["query_fingerprint"] == ev2["query_fingerprint"]
        assert len(ev1["query_fingerprint"]) == 16
        assert ev1["query_tables"] == ["default.spans", "trace_evals"]
        assert "alice@example.com" not in str(ev1)
        assert "bob@other.org" not in str(ev2)

        # Single-pass tokenization: comment markers inside string literals do not
        # eat closing quotes or leak subsequent literal text into query_tables.
        quoted_comment = (
            "SELECT span_id FROM spans "
            "WHERE body = 'a -- b' AND note = 'from secret_table /* x */'"
        )
        ev3 = redact_clickhouse_query_sql(
            None,
            "info",
            {"event": "ClickHouse query completed", "query": quoted_comment},
        )
        assert "query" not in ev3
        assert ev3["query_tables"] == ["spans"]
        assert "secret_table" not in str(ev3)

        # Non-ClickHouse events keep their own query field untouched.
        other = redact_clickhouse_query_sql(
            None, "info", {"event": "search_performed", "query": "hello"}
        )
        assert other == {"event": "search_performed", "query": "hello"}

        assert redact_clickhouse_query_sql in get_processors()
        logging_cfg = get_logging_config(str(tmp_path))
        foreign_chain = logging_cfg["formatters"]["structured"]["foreign_pre_chain"]
        assert redact_clickhouse_query_sql in foreign_chain

        with patch.object(structlog, "configure") as configure_mock:
            configure_temporal_logging()
        temporal_processors = configure_mock.call_args.kwargs["processors"]
        assert redact_clickhouse_query_sql in temporal_processors

    @pytest.mark.parametrize(
        "event",
        [
            "ClickHouse query failed",
            "ClickHouse read query failed",
            "ClickHouse insert failed",
            "ClickHouse ping failed",
            "CDC lag check failed",
        ],
    )
    def test_clickhouse_failure_keeps_the_error_code_and_drops_its_text(self, event):
        # The driver writes the bound values into the statement it sends, and
        # the server quotes the part it could not read.
        error = f"Code: 62.\nDB::Exception: Syntax error near '{SAMPLE_EMAIL}'"
        line = redact_clickhouse_query_sql(
            None, "error", {"event": event, "error": error, "backend": "clickhouse"}
        )
        assert line == {"event": event, "error_code": 62, "backend": "clickhouse"}
        # An error with no server code leaves nothing of its text either.
        line = redact_clickhouse_query_sql(
            None, "error", {"event": event, "error": SAMPLE_EMAIL}
        )
        assert line == {"event": event}

        other = {"event": "import_failed", "error": "Code: 62. kept"}
        assert redact_clickhouse_query_sql(None, "error", dict(other)) == other


class TestSmtpRefusedRecipientSanitization:
    def test_email_helper_transactional_strips_recipient_from_smtp_error(self):
        raw_error = _refused_recipient_error()
        with (
            patch(SEND_TARGET, side_effect=raw_error),
            pytest.raises(SMTPDeliveryError) as exc_info,
        ):
            email_helper(
                "Reset Password",
                "reset_password.html",
                {"uid": "UID123", "token": "TOKEN456"},
                [SAMPLE_EMAIL],
                from_email="noreply@example.test",
            )

        err = exc_info.value
        assert isinstance(err, smtplib.SMTPException)
        assert err.smtp_error_type == "SMTPRecipientsRefused"
        assert err.smtp_codes == (550,)
        assert "SMTPRecipientsRefused" in str(err)
        assert "550" in str(err)
        assert SAMPLE_EMAIL not in str(err)
        assert SAMPLE_EMAIL not in repr(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_email_helper_notification_logs_and_raises_without_recipient(
        self, monkeypatch
    ):
        raw_error = _refused_recipient_error()
        link = Link(email=SAMPLE_EMAIL, category=INTEGRATION_ERRORS, user_id=USER_ID)
        unsub_url = "https://app.example.test/unsubscribe?token=tok"
        fresh_logger = structlog.get_logger(email_module.__name__)
        monkeypatch.setattr(email_module, "logger", fresh_logger)
        with (
            patch(LINKS_TARGET, return_value=[link]),
            patch(LINK_URL_TARGET, return_value=unsub_url),
            patch(SEND_TARGET, side_effect=raw_error),
            capture_logs() as logs,
            pytest.raises(SMTPDeliveryError) as exc_info,
        ):
            email_helper(
                "Integration Error",
                "reset_password.html",
                {"uid": "UID123", "token": "TOKEN456"},
                [SAMPLE_EMAIL],
                from_email="noreply@example.test",
                notification_category=INTEGRATION_ERRORS,
            )

        assert SAMPLE_EMAIL not in str(logs)
        failure_logs = [
            entry
            for entry in logs
            if entry.get("event") == "notification_email_send_failed"
        ]
        assert len(failure_logs) == 1
        assert failure_logs[0]["error_type"] == "SMTPRecipientsRefused"
        assert "error" not in failure_logs[0]

        err = exc_info.value
        assert SAMPLE_EMAIL not in str(err)
        assert SAMPLE_EMAIL not in repr(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_sanitize_smtp_exception_covers_sender_and_data_errors(self):
        sender_msg = f"5.1.0 <{SAMPLE_EMAIL}> rejected".encode()
        sender_err = smtplib.SMTPSenderRefused(550, sender_msg, SAMPLE_EMAIL)
        sanitized_sender = sanitize_smtp_exception(sender_err)
        assert sanitized_sender.smtp_error_type == "SMTPSenderRefused"
        assert sanitized_sender.smtp_codes == (550,)
        assert SAMPLE_EMAIL not in str(sanitized_sender)

        data_msg = f"5.7.1 <{SAMPLE_EMAIL}> blocked".encode()
        data_err = smtplib.SMTPDataError(554, data_msg)
        sanitized_data = sanitize_smtp_exception(data_err)
        assert sanitized_data.smtp_error_type == "SMTPDataError"
        assert sanitized_data.smtp_codes == (554,)
        assert SAMPLE_EMAIL not in str(sanitized_data)

    @pytest.mark.parametrize("via_email_helper", [True, False])
    def test_temporal_activity_failure_history_strips_refused_recipient(
        self, caplog, via_email_helper
    ):
        raw_error = _refused_recipient_error()

        def failing_activity():
            if via_email_helper:
                email_helper(
                    "Reset Password",
                    "reset_password.html",
                    {"uid": "UID123", "token": "TOKEN456"},
                    [SAMPLE_EMAIL],
                    from_email="noreply@example.test",
                )
            else:
                raise raw_error

        registered = _create_real_activity("smtp_redaction_activity", failing_activity)
        activity_logger = logging.getLogger("temporalio.activity")
        caplog.set_level(logging.ERROR, logger=activity_logger.name)
        activity_logger.addHandler(caplog.handler)
        try:
            with (
                patch(SEND_TARGET, side_effect=raw_error),
                pytest.raises(SMTPDeliveryError) as exc_info,
            ):
                asyncio.run(ActivityEnvironment().run(registered, {"args": []}))
        finally:
            activity_logger.removeHandler(caplog.handler)

        err = exc_info.value
        assert err.smtp_error_type == "SMTPRecipientsRefused"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert SAMPLE_EMAIL not in str(err)

        error_messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == activity_logger.name and record.levelno == logging.ERROR
        ]
        assert any("SMTPRecipientsRefused" in msg for msg in error_messages)
        assert all(SAMPLE_EMAIL not in msg for msg in error_messages)

        failure = Failure()
        failure_converter = DataConverter.default.failure_converter
        payload_converter = DataConverter.default.payload_converter
        failure_converter.to_failure(err, payload_converter, failure)
        assert "SMTPRecipientsRefused" in failure.message
        assert "550" in failure.message
        assert SAMPLE_EMAIL not in failure.message
        assert SAMPLE_EMAIL not in failure.stack_trace
        assert SAMPLE_EMAIL not in str(failure)
        assert not failure.HasField("cause")

    def test_temporal_activity_preserves_non_smtp_error_type_and_message(self):
        def failing_activity():
            raise RuntimeError("downstream timeout")

        registered = _create_real_activity("non_smtp_activity", failing_activity)
        with pytest.raises(RuntimeError, match="downstream timeout"):
            asyncio.run(ActivityEnvironment().run(registered, {"args": []}))
