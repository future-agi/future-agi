"""Request logs carry user_id but no personal fields (email or client address).

The fields are left unbound where request context is set, and a final
processor drops them from every log line in case anything else binds them.
"""

import asyncio
import json
import logging
import smtplib
import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import structlog
from django.http import HttpResponse
from django.test import Client, RequestFactory
from django.urls import path
from django_structlog.middlewares import RequestMiddleware

from tfc.logging.processors import (
    PERSONAL_LOG_KEYS,
    drop_personal_fields,
    render_exc_info_without_messages,
)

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
    from tfc.logging.config import configure_structlog

    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")
    with capture_security_logging() as logs:
        # Same processors, uncached, so no logger is left bound to this capture.
        configure_structlog(cache_logger_on_first_use=False)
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
    from tfc.logging.config import configure_structlog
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
        # Uncached, so the middleware's module logger is not left bound to
        # this capture for later tests.
        configure_structlog(cache_logger_on_first_use=False)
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


# -- exceptions that leave a view ----------------------------------------------

FAILURE_EMAIL = "failing-9e2d@example.test"
FAILURE_TEXT = "fixture-lookup-detail-71b5"
OTHER_TEXT = "fixture-other-detail-3a8f"


class FixtureLookupError(Exception):
    """Raised by the test view below; its text names an address."""


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "message_free"),
    [
        ("temporalio", True),
        ("temporalio.activity", True),
        ("django.request", True),
        ("django_structlog.middlewares.request", True),
        ("django", False),
        ("django.server", False),
        ("django.security.csrf", False),
        ("django.request.extra", False),
        ("django_structlog.celery.receivers", False),
        ("temporalio_extra", False),
        ("tfc.tests.request_log", False),
        (None, False),
    ],
)
@pytest.mark.parametrize("source", ["record", "logger"])
def test_message_free_exception_rendering_covers_only_the_listed_loggers(
    name, message_free, source
):
    try:
        raise FixtureLookupError(FAILURE_EMAIL)
    except FixtureLookupError as exc:
        error = exc
    holder = SimpleNamespace(name=name)
    # A stdlib record (foreign_pre_chain) or a structlog event, which is handed
    # the stdlib logger it will be written to.
    event = {"event": "probe_failure", "exc_info": error}
    logger = None
    if source == "record":
        event["_record"] = holder
    else:
        logger = holder

    result = render_exc_info_without_messages(logger, "error", event)

    if message_free:
        assert "exc_info" not in result
        assert "FixtureLookupError" in result["exception"]
        assert FAILURE_EMAIL not in result["exception"]
    else:
        assert result["exc_info"] is error
        assert "exception" not in result


@pytest.mark.unit
def test_message_free_rendering_runs_before_format_exc_info_in_both_chains(tmp_path):
    from tfc.logging import config

    logging_config = config.get_logging_config(str(tmp_path))
    foreign = logging_config["formatters"]["structured"]["foreign_pre_chain"]
    for chain in (config.get_processors(), foreign):
        position = chain.index(render_exc_info_without_messages)
        assert chain[position + 1] is structlog.processors.format_exc_info


@pytest.mark.django_db
def test_failed_request_lines_render_class_names_without_error_text(
    settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.logging.config import configure_structlog
    from tfc.settings import settings as production

    served = []

    def failing_view(request):
        served.append(request.path)
        try:
            raise LookupError(f"no row for {FAILURE_EMAIL} {FAILURE_TEXT}")
        except LookupError as exc:
            raise FixtureLookupError(
                f"cannot load {FAILURE_EMAIL} {FAILURE_TEXT}"
            ) from exc

    # A test-only urlconf on a path the production middleware is known to
    # pass through, with a plain Django view so the error leaves the view.
    urls = types.ModuleType("request_failure_fixture_urls")
    urls.urlpatterns = [path("accounts/user-info/", failing_view)]
    monkeypatch.setitem(sys.modules, urls.__name__, urls)
    settings.ROOT_URLCONF = urls.__name__
    # The production middleware and both real handlers.
    settings.MIDDLEWARE = production.MIDDLEWARE
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")
    client = Client(raise_request_exception=False)

    with capture_security_logging() as logs:
        # Uncached, so no logger is left bound to this capture.
        configure_structlog(cache_logger_on_first_use=False)
        response = client.get("/accounts/user-info/")
        # Any other logger keeps the standard rendering, with the error text,
        # in both the stdlib and the structlog chain.
        try:
            raise ValueError(OTHER_TEXT)
        except ValueError:
            logging.getLogger("tfc.tests.request_log").warning(
                "other_stdlib_failure", exc_info=True
            )
            structlog.get_logger("tfc.tests.request_log").warning(
                "other_structlog_failure", exc_info=True
            )
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    assert served == ["/accounts/user-info/"]
    assert response.status_code == 500
    for rendered in (console, file_log):
        assert FAILURE_EMAIL not in rendered
        assert FAILURE_TEXT not in rendered
        events = _events(rendered)
        by_logger = {
            "django_structlog.middlewares.request": [
                e for e in events if e.get("event") == "request_failed"
            ],
            "django.request": [
                e
                for e in events
                if e.get("event") == "Internal Server Error: /accounts/user-info/"
            ],
        }
        for logger_name, lines in by_logger.items():
            assert len(lines) == 1, logger_name
            assert lines[0]["logger"] == logger_name
            exception = lines[0]["exception"]
            assert exception.startswith("Traceback (most recent call last):")
            assert "failing_view" in exception
            # The chained cause by class name, then the raised error.
            assert "\nLookupError\n" in exception
            assert exception.endswith("FixtureLookupError")
        others = {
            e.get("event"): e
            for e in events
            if e.get("event") in ("other_stdlib_failure", "other_structlog_failure")
        }
        assert set(others) == {"other_stdlib_failure", "other_structlog_failure"}
        for line in others.values():
            assert OTHER_TEXT in line["exception"]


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


@pytest.mark.django_db
def test_workspace_invite_outer_failure_logs_error_fields_but_no_email(
    auth_client,
    workspace,
    settings,
    monkeypatch,
    tmp_path,
    clean_context,
    preserve_root_logging,
):
    import accounts.views.workspace_management as workspace_management
    from accounts.models.user import User
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.constants.roles import OrganizationRoles
    from tfc.logging.config import configure_structlog

    first = "invitee-5d71@example.test"
    second = "invitee-a0c4@example.test"
    # An inactive account with the first address in no organization: the view
    # goes on to create it, and the unique address makes the database raise a
    # real IntegrityError whose detail names the address. The broken
    # transaction then fails the second address's first query, outside the
    # per-user handler.
    User.objects.create_user(
        email=first, name="Earlier Invitee", is_active=False, organization=None
    )
    monkeypatch.setattr(workspace_management, "email_helper", lambda *a, **k: None)
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")

    with capture_security_logging() as logs:
        configure_structlog(cache_logger_on_first_use=False)
        response = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [first, second],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    assert response.status_code == 400
    for rendered in (console, file_log):
        assert first not in rendered
        assert second not in rendered
        # Neither error's text: the database's or the refused query's.
        assert "duplicate key" not in rendered
        assert "current transaction" not in rendered
        events = _events(rendered)
        inner = [e for e in events if e.get("event") == "workspace_user_create_failed"]
        assert len(inner) == 1
        assert inner[0]["error_type"] == "IntegrityError"
        assert "exception" not in inner[0]
        outer = [
            e
            for e in events
            if e.get("event") == "Error in inviting users to workspace"
        ]
        assert len(outer) == 1
        assert outer[0]["error_type"] == "TransactionManagementError"
        assert outer[0]["source_module"]
        assert outer[0]["source_function"]
        assert isinstance(outer[0]["source_line"], int)
        assert "exception" not in outer[0]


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


@pytest.mark.unit
def test_alert_activity_logs_a_reason_code_when_the_provider_refuses(
    monkeypatch, caplog
):
    import agentcc.models
    from agentcc.services import email_sender

    recipient = "alerts-0b9e@example.com"
    alert = SimpleNamespace(
        name="Spend alert",
        provider="sendgrid",
        recipients=[recipient],
        encrypted_config=b"sealed",
        last_triggered_at=None,
        cooldown_minutes=5,
    )
    alerts = Mock()
    alerts.no_workspace_objects.filter.return_value.first.return_value = alert
    monkeypatch.setattr(agentcc.models, "AgentccEmailAlert", alerts)
    monkeypatch.setattr(
        email_sender,
        "CredentialManager",
        SimpleNamespace(decrypt=lambda data: {"api_key": "synthetic-key"}),
    )
    # The provider replies without raising; its body can repeat a recipient.
    reply = Mock(status_code=401, text=f"key revoked for {recipient}")
    monkeypatch.setattr(
        email_sender, "requests", SimpleNamespace(post=lambda *a, **k: reply)
    )

    with caplog.at_level(logging.WARNING, logger=email_sender.__name__):
        email_sender.send_alert_email_activity._original_func(
            "alert-1", "budget.exceeded", {"request_id": "r-1"}
        )

    lines = [r.getMessage() for r in caplog.records if r.name == email_sender.__name__]
    assert lines == [
        "Alert email alert-1 for budget.exceeded not sent: "
        "reason=provider_http_error status_code=401"
    ]
    assert recipient not in caplog.text


@pytest.mark.unit
def test_discussion_mail_refusal_logs_error_type_without_address_or_traceback(
    settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    from model_hub.views import annotation_queues
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.logging.config import configure_structlog

    recipient = "reviewer-61d3@example.com"

    def refuse(*args, **kwargs):
        # What email_helper re-raises when no recipient was reached.
        raise _refused(recipient)

    monkeypatch.setattr(annotation_queues, "email_helper", refuse)
    item = SimpleNamespace(
        id=USER_ID,
        queue_id=USER_ID,
        queue=SimpleNamespace(name="Queue"),
        source_type="trace",
    )
    comment = SimpleNamespace(
        id=USER_ID,
        reviewer=SimpleNamespace(name="Reviewer"),
        action="comment",
        label_id=None,
        label=None,
        target_annotator_id=None,
        target_annotator=None,
        comment="Looks right",
    )
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")

    with capture_security_logging() as logs:
        configure_structlog(cache_logger_on_first_use=False)
        annotation_queues._send_annotation_discussion_email(
            item=item, comment=comment, thread=None, recipient_emails=[recipient]
        )
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    for rendered in (console, file_log):
        assert recipient not in rendered
        assert "Traceback" not in rendered
        failed = [
            e
            for e in _events(rendered)
            if e.get("event") == "annotation_discussion_email_failed"
        ]
        assert len(failed) == 1
        assert failed[0]["error_type"] == "SMTPRecipientsRefused"
        assert "exception" not in failed[0]


@pytest.mark.django_db
def test_password_reset_mail_refusal_gets_the_usual_reply_and_logs_no_address(
    user, settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    import accounts.views.signup as signup
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.logging.config import configure_structlog
    from tfc.settings import settings as production

    def refuse(*args, **kwargs):
        # The real mail error: the refused address is in its text.
        raise _refused(user.email)

    monkeypatch.setattr(signup, "email_helper", refuse)
    monkeypatch.setattr(signup, "is_oss", lambda: False)
    monkeypatch.setattr(signup, "track_mixpanel_event", lambda *a, **k: None)
    # The production middleware and both real handlers, so an exception that
    # left the view would be logged as request_failed with its traceback.
    settings.MIDDLEWARE = production.MIDDLEWARE
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")
    client = Client(raise_request_exception=False)
    unknown = "nobody-5a2c@example.test"

    with capture_security_logging() as logs:
        configure_structlog(cache_logger_on_first_use=False)
        refused = client.post(
            "/accounts/password-reset-initiate/",
            {"email": user.email},
            content_type="application/json",
        )
        usual = client.post(
            "/accounts/password-reset-initiate/",
            {"email": unknown},
            content_type="application/json",
        )
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()

    # Same status and body as for an address with no account. The body names
    # the address the caller sent, as every reply of this endpoint does, and
    # nothing about the mail error.
    assert refused.status_code == usual.status_code == 200
    body = refused.content.decode()
    usual_body = usual.content.decode()
    assert usual_body.replace(unknown, "<sent>") == body.replace(
        user.email.lower(), "<sent>"
    )
    for error_text in ("SMTPRecipientsRefused", "5.1.1", "unknown user", "Traceback"):
        assert error_text not in body

    for rendered in (console, file_log):
        assert user.email not in rendered
        assert user.email.lower() not in rendered
        assert "Traceback" not in rendered
        assert "5.1.1" not in rendered
        events = _events(rendered)
        assert not [e for e in events if e.get("event") == "request_failed"]
        failed = [e for e in events if e.get("event") == "password_reset_email_failed"]
        assert len(failed) == 1
        assert failed[0]["error_type"] == "SMTPRecipientsRefused"
        assert failed[0]["user_id"] == str(user.id)
        assert "exception" not in failed[0]


def _run_failing_activity(name, recipient):
    from temporalio.testing import ActivityEnvironment

    from tfc.temporal.drop_in.decorator import _create_real_activity

    def send(address):
        raise _refused(address)

    registered = _create_real_activity(name, send)
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        asyncio.run(ActivityEnvironment().run(registered, {"args": [recipient]}))


@pytest.mark.unit
def test_failed_activity_line_has_name_and_error_type_but_no_error_text(
    settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.logging.config import configure_structlog

    recipient = "new-user-2f6b@example.com"
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")

    with capture_security_logging() as logs:
        configure_structlog(cache_logger_on_first_use=False)
        # Through the activity decorator's wrapper and the configured
        # temporalio handler, not a test processor.
        _run_failing_activity("fixture_signup_mail", recipient)
        console = logs.rendered

    assert recipient not in console
    assert "5.1.1" not in console
    assert "unknown user" not in console
    assert "Traceback" not in console
    failed = [
        e
        for e in _events(console)
        if str(e.get("event", "")).startswith("Activity 'fixture_signup_mail' FAIL")
    ]
    assert len(failed) == 1
    assert failed[0]["event"].startswith(
        "Activity 'fixture_signup_mail' FAILED (SMTPRecipientsRefused)"
    )
    assert failed[0]["logger"] == "temporalio.activity"
    assert "exception" not in failed[0]


@pytest.mark.unit
def test_temporal_sdk_failure_line_renders_frames_without_error_text(
    settings, monkeypatch, tmp_path, clean_context, preserve_root_logging
):
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.logging.config import configure_structlog

    recipient = "new-user-8d40@example.com"
    other_text = "fixture-detail-4c1a"
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")

    with capture_security_logging() as logs:
        configure_structlog(cache_logger_on_first_use=False)
        # The SDK logs a failed activity this way ("Completing activity as
        # failed", exc_info=True).
        try:
            try:
                raise _refused(recipient)
            except smtplib.SMTPRecipientsRefused as exc:
                raise RuntimeError(f"wrapped {recipient}") from exc
        except RuntimeError:
            logging.getLogger("temporalio.activity").warning(
                "Completing activity as failed", exc_info=True
            )
        # Any other logger keeps the standard rendering, with the error text.
        try:
            raise ValueError(other_text)
        except ValueError:
            logging.getLogger("tfc.tests.request_log").warning(
                "other_failure", exc_info=True
            )
        console = logs.rendered

    assert recipient not in console
    assert "5.1.1" not in console
    events = {e.get("event"): e for e in _events(console)}
    exception = events["Completing activity as failed"]["exception"]
    this_test = "test_temporal_sdk_failure_line_renders_frames_without_error_text"
    assert exception.startswith("Traceback (most recent call last):")
    assert this_test in exception
    assert "smtplib.SMTPRecipientsRefused" in exception
    assert exception.endswith("RuntimeError")
    assert other_text in events["other_failure"]["exception"]
