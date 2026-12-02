"""Request logs carry user_id but no personal fields (email or client address).

The fields are left unbound where request context is set, and a final
processor drops them from every log line in case anything else binds them.
"""

import json
import logging
import smtplib
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import structlog
from django.http import HttpResponse
from django.test import Client, RequestFactory
from django_structlog.middlewares import RequestMiddleware

from tfc.logging.processors import PERSONAL_LOG_KEYS, drop_personal_fields

ADDRESS = "203.0.113.77"
EMAIL = "person-7f3a@example.test"
USER_ID = "00000000-0000-4000-8000-0000000000a1"
SEARCHED = "someone@example.com"
SEARCHED_ENCODED = "someone%40example.com"


@pytest.fixture
def clean_context():
    structlog.contextvars.clear_contextvars()
    try:
        yield
    finally:
        structlog.contextvars.clear_contextvars()


@pytest.fixture
def preserve_root_logging():
    # The capture helper restores named loggers; this also restores pytest's
    # root handlers so no later test writes to a closed capture stream.
    root = logging.getLogger()
    level, handlers = root.level, list(root.handlers)
    try:
        yield
    finally:
        for handler in root.handlers:
            if handler not in handlers:
                handler.close()
        root.handlers[:] = handlers
        root.setLevel(level)


def _request():
    request = RequestFactory().get(
        "/accounts/user-info/",
        REMOTE_ADDR=ADDRESS,
        HTTP_X_FORWARDED_FOR=f"{ADDRESS}, 10.0.0.2",
        HTTP_X_REAL_IP=ADDRESS,
    )
    request.user = _user()
    return request


def _user():
    return SimpleNamespace(
        id=USER_ID, pk=USER_ID, email=EMAIL, is_authenticated=True, organization=None
    )


def _assert_no_personal_fields(fields):
    assert not PERSONAL_LOG_KEYS.intersection(fields)
    assert EMAIL not in repr(fields)
    assert ADDRESS not in repr(fields)


def _events(rendered):
    events = []
    for line in rendered.splitlines():
        line = line.strip()
        if line.startswith("{"):
            events.append(json.loads(line))
    return events


# -- bind sites: nothing personal enters the request context ------------------


@pytest.mark.unit
@pytest.mark.parametrize("proxies", ["10.0.0.0/24", ""], ids=["proxies", "unset"])
def test_request_context_binds_user_id_without_personal_fields(
    settings, clean_context, proxies
):
    from accounts.authentication import APIKeyAuthentication
    from tfc.logging.middleware import CallbackRequestMiddleware
    from tfc.logging.signals import bind_user_and_org_context
    from tfc.telemetry.middleware import OTelContextMiddleware

    settings.AUTH_TRUSTED_PROXY_CIDRS = proxies
    request = _request()

    with patch.object(RequestMiddleware, "bind_ip") as base:
        CallbackRequestMiddleware.bind_ip(request)
    base.assert_not_called()
    bind_user_and_org_context(request=request, logger=None)
    APIKeyAuthentication()._bind_user_context(_user())
    middleware = OTelContextMiddleware(lambda req: HttpResponse())
    middleware(request)
    middleware._capture_user_context(Mock(), request)

    bound = structlog.contextvars.get_contextvars()
    assert bound["user_id"] == USER_ID
    _assert_no_personal_fields(bound)


# -- backstop processor --------------------------------------------------------


@pytest.mark.unit
def test_backstop_drops_personal_fields_and_keeps_user_id():
    event = {
        "event": "probe_event",
        "user_id": USER_ID,
        "user_email": EMAIL,
        "email": EMAIL,
        "ip": ADDRESS,
        "client_ip": ADDRESS,
        "remote_addr": ADDRESS,
    }

    result = drop_personal_fields(None, "info", event)

    assert result is event
    assert result == {"event": "probe_event", "user_id": USER_ID}


@pytest.mark.unit
def test_backstop_drops_any_key_ending_in_email():
    event = {
        "event": "probe_event",
        "operator_id": USER_ID,
        "operator_email": EMAIL,
        "target_email": EMAIL,
        "emails_sent": 2,
    }

    result = drop_personal_fields(None, "info", event)

    assert result == {"event": "probe_event", "operator_id": USER_ID, "emails_sent": 2}


@pytest.mark.unit
def test_backstop_runs_last_in_every_chain(monkeypatch, tmp_path):
    from tfc.logging import config
    from tfc.logging.temporal import logger as temporal_logger

    assert config.get_processors()[-1] is drop_personal_fields
    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
    assert config.get_processors()[-1] is drop_personal_fields

    logging_config = config.get_logging_config(str(tmp_path))
    chain = logging_config["formatters"]["structured"]["foreign_pre_chain"]
    assert chain[-1] is drop_personal_fields

    configured = {}
    monkeypatch.setattr(
        temporal_logger.structlog,
        "configure",
        lambda **kwargs: configured.update(kwargs),
    )
    temporal_logger.configure_temporal_logging()
    processors = configured["processors"]
    # After every context step, before the renderer.
    assert processors[-2] is drop_personal_fields


@pytest.mark.unit
def test_rendered_lines_drop_personal_fields_bound_anywhere(
    settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    from saml2_auth.tests.log_capture import capture_security_logging

    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")
    with capture_security_logging() as logs:
        structlog.contextvars.bind_contextvars(
            user_id=USER_ID,
            user_email=EMAIL,
            ip=ADDRESS,
            client_ip=ADDRESS,
            remote_addr=ADDRESS,
        )
        structlog.get_logger("tfc.tests.request_log").info(
            "structlog_probe", email=EMAIL
        )
        logging.getLogger("django.request").warning("stdlib_probe")
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    for rendered in (console, file_log):
        assert EMAIL not in rendered
        assert ADDRESS not in rendered
        events = {e.get("event"): e for e in _events(rendered)}
        for name in ("structlog_probe", "stdlib_probe"):
            assert events[name]["user_id"] == USER_ID
            assert not PERSONAL_LOG_KEYS.intersection(events[name])


# -- the production request path -----------------------------------------------


@pytest.mark.django_db
def test_production_request_lines_have_user_id_but_no_personal_fields(
    user, settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.settings import settings as production

    # The production middleware and both real handlers, not the reduced
    # pytest middleware or a structlog.testing processor.
    settings.MIDDLEWARE = production.MIDDLEWARE
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")
    signed_in = Client(raise_request_exception=False)
    signed_in.force_login(user)
    anonymous = Client(raise_request_exception=False)
    headers = {
        "REMOTE_ADDR": ADDRESS,
        "HTTP_X_FORWARDED_FOR": f"{ADDRESS}, 10.0.0.2",
        "HTTP_X_REAL_IP": ADDRESS,
    }

    with capture_security_logging() as logs:
        signed_in.get("/accounts/user-info/", **headers)
        # A search term in the query, raw and percent-encoded.
        signed_in.get(f"/accounts/user-info/?search={SEARCHED}", **headers)
        signed_in.get("/accounts/user-info/", {"search": SEARCHED}, **headers)
        # Refused requests are logged too.
        anonymous.get("/accounts/user-info/", **headers)
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    for rendered in (console, file_log):
        assert user.email not in rendered
        assert ADDRESS not in rendered
        assert SEARCHED not in rendered
        assert SEARCHED_ENCODED not in rendered
        events = _events(rendered)
        assert any(e.get("event") == "request_started" for e in events)
        assert any(e.get("user_id") == str(user.id) for e in events)
        for event in events:
            assert not PERSONAL_LOG_KEYS.intersection(event), event.get("event")


# -- message text: values the backstop cannot see ------------------------------


@pytest.mark.django_db
def test_workspace_invite_user_create_failure_logs_no_email(
    auth_client,
    workspace,
    settings,
    monkeypatch,
    tmp_path,
    clean_context,
    preserve_root_logging,
):
    import accounts.views.workspace_management as workspace_management
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.constants.roles import OrganizationRoles
    from tfc.logging.config import configure_structlog

    invitee = "invitee-3c9e@example.test"

    def refuse():
        # Error text that repeats the address, as an IntegrityError would.
        raise RuntimeError(f"cannot create {invitee}")

    monkeypatch.setattr(workspace_management, "generate_password", refuse)
    monkeypatch.setattr(workspace_management, "email_helper", lambda *a, **k: None)
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")

    with capture_security_logging() as logs:
        # Same processors, uncached, so the view's module logger is not left
        # bound to this capture for later tests.
        configure_structlog(cache_logger_on_first_use=False)
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [invitee],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    assert response.status_code == 200
    for rendered in (console, file_log):
        assert invitee not in rendered
        failed = [
            e
            for e in _events(rendered)
            if e.get("event") == "workspace_user_create_failed"
        ]
        assert len(failed) == 1
        assert failed[0]["error_type"] == "RuntimeError"
        assert failed[0]["organization_id"] == str(workspace.organization_id)
        assert "exception" not in failed[0]


@pytest.mark.unit
def test_request_line_drops_the_query_on_every_path():
    from tfc.logging.middleware import CallbackRequestMiddleware

    raw = RequestFactory().get(f"/accounts/team/users/?search_query={SEARCHED}")
    encoded = RequestFactory().get("/accounts/user/list/", {"search": SEARCHED})

    assert CallbackRequestMiddleware.format_request(raw) == "GET /accounts/team/users/"
    assert CallbackRequestMiddleware.format_request(encoded) == (
        "GET /accounts/user/list/"
    )
    # Only the log line changes; the view still reads the query.
    assert raw.GET["search_query"] == SEARCHED
    assert encoded.GET["search"] == SEARCHED


def _refused(recipient):
    # smtplib puts the refused addresses into the error text.
    return smtplib.SMTPRecipientsRefused({recipient: (550, b"5.1.1 unknown user")})


@pytest.mark.unit
def test_invite_mail_refusal_logs_error_type_without_address_or_traceback(
    settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    import accounts.utils as accounts_utils
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.logging.config import configure_structlog

    invitee = "invitee-8b21@example.com"
    users = Mock()
    users.objects.filter.return_value.first.return_value = SimpleNamespace(
        is_active=True
    )

    def refuse(*args, **kwargs):
        raise _refused(invitee)

    monkeypatch.setattr(accounts_utils, "User", users)
    monkeypatch.setattr(accounts_utils, "email_helper", refuse)
    organization = SimpleNamespace(id=USER_ID, display_name="Org", name="Org")
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")

    with capture_security_logging() as logs:
        configure_structlog(cache_logger_on_first_use=False)
        accounts_utils.send_invite_email(
            invitee, organization, SimpleNamespace(name="Inviter")
        )
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    for rendered in (console, file_log):
        assert invitee not in rendered
        assert "Traceback" not in rendered
        failed = [
            e for e in _events(rendered) if e.get("event") == "invite_email_failed"
        ]
        assert len(failed) == 1
        assert failed[0]["error_type"] == "SMTPRecipientsRefused"
        assert "exception" not in failed[0]


@pytest.mark.unit
def test_alert_mail_refusal_logs_error_type_without_address_or_traceback(
    settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    from agentcc.services import email_sender
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.logging.config import configure_structlog

    recipient = "alerts-4e07@example.com"

    def refuse(config, recipients, subject, body):
        raise _refused(recipients[0])

    monkeypatch.setattr(email_sender, "_send_via_smtp", refuse)
    alert = SimpleNamespace(
        name="Spend alert",
        provider="smtp",
        recipients=[recipient],
        encrypted_config=None,
        last_triggered_at=None,
        cooldown_minutes=5,
    )
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")

    with capture_security_logging() as logs:
        # Uncached, so no later test is left with this capture's loggers.
        configure_structlog(cache_logger_on_first_use=False)
        result = email_sender.send_alert_email(
            alert, "budget.exceeded", check_cooldown=False
        )
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    assert result["success"] is False
    for rendered in (console, file_log):
        assert recipient not in rendered
        assert "Traceback" not in rendered
        failed = [
            e
            for e in _events(rendered)
            if str(e.get("event", "")).startswith("Failed to send alert email")
        ]
        assert len(failed) == 1
        assert failed[0]["event"].endswith("SMTPRecipientsRefused")
        assert "exception" not in failed[0]
