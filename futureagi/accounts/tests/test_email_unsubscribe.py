"""One-click unsubscribe for notification emails (TH-9836).

Notification mail (digests, discussion, rule runs, integration errors,
monitor alerts) carries RFC 8058 ``List-Unsubscribe`` headers and a footer
link; transactional mail carries neither. A GET on the link only shows a
confirmation page, since link scanners prefetch URLs; a POST unsubscribes,
or resubscribes with ``action=resubscribe``.
"""

import time
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest
from django.core import mail
from django.test import override_settings

from model_hub.models.annotation_queues import AnnotationNotificationState
from tfc.middleware.workspace_context import set_workspace_context
from tfc.utils import email_unsubscribe as eu
from tfc.utils.email import email_helper

URL = "/accounts/notifications/email/unsubscribe/"
# The body a mail client sends with an RFC 8058 one-click unsubscribe.
ONE_CLICK = {"List-Unsubscribe": "One-Click"}


@pytest.fixture(autouse=True)
def _no_backend_url_override(monkeypatch):
    """Links follow settings.FI_API_PUBLIC_URL unless BACKEND_URL is set."""
    monkeypatch.delenv("BACKEND_URL", raising=False)


def _send(to, category=None, scope=None, template="integration_error.html"):
    mail.outbox = []
    email_helper(
        "Integration Error: Langfuse",
        template,
        {"connection_name": "c", "platform": "Langfuse", "error_message": "x"},
        to,
        notification_category=category,
        unsubscribe_scope=scope,
    )
    return list(mail.outbox)


def _link(user, category):
    return eu.Link(user.email.lower(), category, None, str(user.pk))


def _token_from(message):
    header = message.extra_headers["List-Unsubscribe"]
    return parse_qs(urlparse(header.strip("<>")).query)["token"][0]


@pytest.mark.django_db
class TestHeaders:
    @override_settings(FI_API_PUBLIC_URL="https://api.acme.test")
    def test_notification_mail_carries_one_click_headers_and_footer(self, user):
        (message,) = _send([user.email], eu.INTEGRATION_ERRORS)

        header = message.extra_headers["List-Unsubscribe"]
        assert header.startswith(f"<https://api.acme.test{URL}?token=")
        assert (
            message.extra_headers["List-Unsubscribe-Post"]
            == "List-Unsubscribe=One-Click"
        )
        html = message.alternatives[0][0]
        assert header.strip("<>") in html
        assert "Unsubscribe</a>" in html

    def test_transactional_mail_has_no_unsubscribe(self, user):
        (message,) = _send([user.email], category=None)

        assert "List-Unsubscribe" not in message.extra_headers
        assert "List-Unsubscribe-Post" not in message.extra_headers
        assert "Unsubscribe</a>" not in message.alternatives[0][0]

    def test_shared_notification_goes_out_one_message_per_recipient(self, user):
        messages = _send([user.email, "other@example.com"], eu.INTEGRATION_ERRORS)

        assert [m.to for m in messages] == [[user.email], ["other@example.com"]]
        assert _token_from(messages[0]) != _token_from(messages[1])

    def test_one_failed_recipient_does_not_stop_or_fail_the_rest(self, user):
        from tfc.utils import email as email_module

        real_send = email_module._send

        def flaky(subject, template, context, to, *args, **kwargs):
            if to == ["bounce@example.com"]:
                raise RuntimeError("mailgun 5xx")
            return real_send(subject, template, context, to, *args, **kwargs)

        with mock.patch.object(email_module, "_send", side_effect=flaky):
            messages = _send(["bounce@example.com", user.email], eu.INTEGRATION_ERRORS)

        assert [m.to for m in messages] == [[user.email]]

    def test_raises_when_no_recipient_was_reached(self, user):
        from tfc.utils import email as email_module

        with mock.patch.object(email_module, "_send", side_effect=RuntimeError("down")):
            with pytest.raises(RuntimeError):
                _send([user.email], eu.INTEGRATION_ERRORS)

    def test_digest_template_shows_one_unsubscribe_link(self, user):
        mail.outbox = []
        email_helper(
            "Your annotation queue — 2 items pending",
            "annotation_daily_digest.html",
            {
                "user_name": "Ada",
                "annotator_total": 2,
                "reviewer_total": 0,
                "annotator_buckets": [],
                "reviewer_buckets": [],
                "queues_url": "https://app.test/q",
            },
            [user.email],
            notification_category=eu.ANNOTATION_DIGEST,
        )
        html = mail.outbox[0].alternatives[0][0]
        assert html.count("Unsubscribe</a>") == 1
        assert _token_from(mail.outbox[0]) in html


@pytest.mark.django_db
class TestOneClick:
    def test_get_shows_confirmation_and_changes_nothing(self, api_client, user):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))

        response = api_client.get(URL, {"token": token})

        assert response.status_code == 200
        assert b"Unsubscribe?" in response.content
        assert b"integration error emails" in response.content
        assert eu.is_subscribed(_link(user, eu.INTEGRATION_ERRORS))

    def test_rfc8058_post_unsubscribes_only_that_category(self, api_client, user):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))

        response = api_client.post(
            f"{URL}?token={token}",
            "List-Unsubscribe=One-Click",
            content_type="application/x-www-form-urlencoded",
        )

        assert response.status_code == 200
        assert b"Unsubscribed" in response.content
        assert b"Resubscribe" in response.content
        assert not eu.is_subscribed(_link(user, eu.INTEGRATION_ERRORS))
        assert eu.is_subscribed(_link(user, eu.ANNOTATION_DISCUSSION))

    def test_opted_out_address_gets_other_categories_and_transactional(self, user):
        eu.set_subscribed(_link(user, eu.INTEGRATION_ERRORS), False)

        assert _send([user.email], eu.INTEGRATION_ERRORS) == []
        assert len(_send([user.email], eu.ANNOTATION_DISCUSSION)) == 1
        assert len(_send([user.email], category=None)) == 1

    def test_resubscribe_restores_the_category(self, api_client, user):
        eu.set_subscribed(_link(user, eu.INTEGRATION_ERRORS), False)
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))

        response = api_client.post(
            f"{URL}?token={token}", {"action": "resubscribe"}, format="multipart"
        )

        assert response.status_code == 200
        assert b"Resubscribed" in response.content
        assert len(_send([user.email], eu.INTEGRATION_ERRORS)) == 1

    def test_user_config_keeps_its_other_keys(self, user):
        user.config = {"currentOrganizationId": "org-1"}
        user.save(update_fields=["config"])

        eu.set_subscribed(_link(user, eu.AUTOMATION_RULE_RUNS), False)

        user.refresh_from_db()
        assert user.config == {
            "currentOrganizationId": "org-1",
            eu.USER_CONFIG_KEY: [eu.AUTOMATION_RULE_RUNS],
        }

    def test_digest_category_uses_the_digest_flag(self, api_client, user):
        token = eu.make_token(*_link(user, eu.ANNOTATION_DIGEST))

        api_client.post(f"{URL}?token={token}", ONE_CLICK, format="multipart")

        state = AnnotationNotificationState.objects.get(user=user)
        assert state.digest_enabled is False

    @pytest.mark.parametrize(
        "token",
        ["", "garbage", "eyJlIjoiYUBiLmMiLCJjIjoibW9uaXRvcl9hbGVydHMifQ:bad"],
        ids=["empty", "garbage", "forged"],
    )
    def test_invalid_token_changes_nothing(self, api_client, user, token):
        assert b"Link invalid" in api_client.get(URL, {"token": token}).content
        response = api_client.post(
            f"{URL}?token={token}", ONE_CLICK, format="multipart"
        )
        assert response.status_code == 400
        assert eu.is_subscribed(_link(user, eu.INTEGRATION_ERRORS))

    def test_unknown_action_is_rejected(self, api_client, user):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))

        response = api_client.post(
            f"{URL}?token={token}", {"action": "delete"}, format="multipart"
        )

        assert response.status_code == 400
        assert eu.is_subscribed(_link(user, eu.INTEGRATION_ERRORS))

    def test_token_cannot_be_retargeted(self, user):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))
        tampered = token.replace(token[2], "A" if token[2] != "A" else "B", 1)

        assert eu.read_token(tampered) is None

    @pytest.mark.parametrize("days, works", [(29, True), (31, False)])
    def test_link_works_for_30_days(self, api_client, user, days, works):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))
        later = time.time() + days * 86400

        with mock.patch("django.core.signing.time.time", return_value=later):
            response = api_client.post(
                f"{URL}?token={token}", ONE_CLICK, format="multipart"
            )
            page = api_client.get(URL, {"token": token}).content

        assert eu.is_subscribed(_link(user, eu.INTEGRATION_ERRORS)) is not works
        assert response.status_code == (200 if works else 400)
        assert (b"older than 30 days" in page) is not works


@pytest.mark.django_db
class TestMonitorAlerts:
    def test_unsubscribe_removes_address_from_that_monitor(self, api_client, monitor):
        token = eu.make_token("lead@example.com", eu.MONITOR_ALERTS, str(monitor.id))

        response = api_client.post(
            f"{URL}?token={token}", ONE_CLICK, format="multipart"
        )

        assert response.status_code == 200
        monitor.refresh_from_db()
        assert monitor.notification_emails == ["oncall@example.com"]
        # Getting alerts back is the monitor editors' call, not the link's.
        assert b"Resubscribe" not in response.content
        assert b"anyone who can edit this monitor" in response.content

    def test_resubscribe_never_re_adds_a_monitor_recipient(self, api_client, monitor):
        token = eu.make_token("lead@example.com", eu.MONITOR_ALERTS, str(monitor.id))
        api_client.post(f"{URL}?token={token}", ONE_CLICK, format="multipart")

        response = api_client.post(
            f"{URL}?token={token}", {"action": "resubscribe"}, format="multipart"
        )

        assert b"Can't resubscribe" in response.content
        monitor.refresh_from_db()
        assert monitor.notification_emails == ["oncall@example.com"]

    def test_old_link_cannot_put_a_removed_address_back(self, api_client, monitor):
        # The owner removed lead@ in the UI; lead@ still has an old alert email.
        monitor.notification_emails = ["oncall@example.com"]
        monitor.save(update_fields=["notification_emails"])
        token = eu.make_token("lead@example.com", eu.MONITOR_ALERTS, str(monitor.id))

        page = api_client.get(URL, {"token": token})
        response = api_client.post(
            f"{URL}?token={token}", {"action": "resubscribe"}, format="multipart"
        )

        assert b"Resubscribe" not in page.content
        assert b"Can't resubscribe" in response.content
        assert b"adds lead@example.com back" in response.content
        monitor.refresh_from_db()
        assert monitor.notification_emails == ["oncall@example.com"]

    def test_alert_email_carries_a_monitor_scoped_link(self, monitor):
        from tracer.utils.monitor import _send_alert_email

        mail.outbox = []
        _send_alert_email(monitor, "3 errors", "critical")

        assert [m.to for m in mail.outbox] == [
            ["oncall@example.com"],
            ["Lead@Example.com"],
        ]
        link = eu.read_token(_token_from(mail.outbox[0]))
        assert (link.email, link.category, link.scope) == (
            "oncall@example.com",
            eu.MONITOR_ALERTS,
            str(monitor.id),
        )

    def test_monitor_token_without_scope_is_rejected(self):
        assert eu.read_token(eu.make_token("a@b.c", eu.MONITOR_ALERTS)) is None

    def test_deleted_monitor_has_nothing_to_change(self, api_client, monitor):
        token = eu.make_token("oncall@example.com", eu.MONITOR_ALERTS, str(monitor.id))
        monitor.deleted = True
        monitor.save(update_fields=["deleted"])

        response = api_client.post(
            f"{URL}?token={token}", ONE_CLICK, format="multipart"
        )

        assert b"Monitor deleted" in response.content


@pytest.mark.django_db
def test_legacy_digest_link_shows_confirmation_instead_of_acting(api_client, user):
    from model_hub.utils.annotation_digest import _unsubscribe_token

    response = api_client.get(
        "/accounts/notifications/unsubscribe/",
        {"token": _unsubscribe_token(user.id)},
    )

    assert response.status_code == 200
    assert b"Unsubscribe?" in response.content
    assert URL.encode() in response.content
    state, _ = AnnotationNotificationState.objects.get_or_create(user=user)
    assert state.digest_enabled is True


@pytest.mark.django_db
class TestReviewRound2Storage:
    """Rick round 2: opt-outs survive config rewrites and links bind to the
    account they were sent to."""

    @staticmethod
    def _sign_in(api_client, user):
        """A real access-token session whose user object the auth cache holds,
        as it does for every signed-in browser tab."""
        from datetime import timedelta

        from django.utils import timezone

        from accounts.authentication import generate_encrypted_message
        from accounts.models.auth_token import AuthToken, AuthTokenType

        row = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now() - timedelta(minutes=1),
        )
        token = generate_encrypted_message({"user_id": str(user.pk), "id": str(row.pk)})
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        assert api_client.get("/accounts/organizations/current/").status_code == 200
        return api_client

    @staticmethod
    def _switch_org(session, user):
        response = session.post(
            "/accounts/organizations/",
            {"organization_id": str(user.organization_id)},
            format="json",
        )
        assert response.status_code == 200, response.content

    def test_org_switch_in_a_signed_in_session_keeps_the_opt_out(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        session = self._sign_in(api_client, user)
        with django_capture_on_commit_callbacks(execute=True):
            eu.set_subscribed(_link(user, eu.INTEGRATION_ERRORS), False)

        self._switch_org(session, user)

        assert not eu.is_subscribed(_link(user, eu.INTEGRATION_ERRORS))
        # Clearing the cached session doesn't sign the person out.
        assert session.get("/accounts/organizations/current/").status_code == 200

    def test_org_switch_in_a_signed_in_session_keeps_a_resubscribe(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        eu.set_subscribed(_link(user, eu.INTEGRATION_ERRORS), False)
        session = self._sign_in(api_client, user)
        with django_capture_on_commit_callbacks(execute=True):
            eu.set_subscribed(_link(user, eu.INTEGRATION_ERRORS), True)

        self._switch_org(session, user)

        assert eu.is_subscribed(_link(user, eu.INTEGRATION_ERRORS))

    def test_link_acts_on_the_account_it_was_sent_to(self, api_client, user):
        from accounts.models.user import User

        twin = User.objects.create_user(
            email=user.email.upper(), password="x", name="Twin"
        )
        token = eu.make_token(*_link(twin, eu.INTEGRATION_ERRORS))

        api_client.post(f"{URL}?token={token}", ONE_CLICK, format="multipart")

        twin.refresh_from_db()
        user.refresh_from_db()
        assert eu.INTEGRATION_ERRORS in twin.config[eu.USER_CONFIG_KEY]
        assert eu.USER_CONFIG_KEY not in (user.config or {})

    def test_sent_link_carries_the_account_id(self, user):
        (message,) = _send([user.email], eu.INTEGRATION_ERRORS)

        assert eu.read_token(_token_from(message)).user_id == str(user.pk)

    def test_get_on_a_deleted_monitor_has_nothing_to_change(self, api_client, monitor):
        token = eu.make_token("oncall@example.com", eu.MONITOR_ALERTS, str(monitor.id))
        monitor.deleted = True
        monitor.save(update_fields=["deleted"])

        page = api_client.get(URL, {"token": token})

        assert b"Monitor deleted" in page.content
        assert b"<form" not in page.content


@pytest.mark.django_db
class TestReviewRound2MailHelper:
    """Review round 2, checkpoint 2: the notification path of email_helper."""

    def test_preference_reads_do_not_grow_with_recipients(self, user):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        counts = []
        for n in (1, 10, 100):
            recipients = [user.email] + [f"r{i}@example.com" for i in range(n - 1)]
            with CaptureQueriesContext(connection) as queries:
                assert len(_send(recipients, eu.INTEGRATION_ERRORS)) == n
            counts.append(len(queries))

        # 1 recipient is an exact account match; more add one case-insensitive read.
        assert counts[0] <= counts[1] == counts[2] <= 2

    def test_lookup_failure_sends_to_nobody(self, user):
        with mock.patch.object(eu, "_users_for_emails", side_effect=RuntimeError):
            with pytest.raises(RuntimeError):
                _send([user.email, "other@example.com"], eu.INTEGRATION_ERRORS)

        assert mail.outbox == []

    def test_mixed_preferences_send_only_to_subscribed(self, user):
        eu.set_subscribed(_link(user, eu.INTEGRATION_ERRORS), False)

        messages = _send([user.email, "other@example.com"], eu.INTEGRATION_ERRORS)

        assert [m.to for m in messages] == [["other@example.com"]]

    def test_one_message_per_address_whatever_its_case(self, user):
        messages = _send(
            [user.email, user.email.upper(), "Other@Example.com", "other@example.com"],
            eu.INTEGRATION_ERRORS,
        )

        assert [m.to for m in messages] == [[user.email], ["Other@Example.com"]]

    def test_returns_how_many_recipients_were_reached(self, user):
        eu.set_subscribed(_link(user, eu.INTEGRATION_ERRORS), False)
        mail.outbox = []

        reached = email_helper(
            "Integration Error: Langfuse",
            "integration_error.html",
            {"connection_name": "c", "platform": "Langfuse", "error_message": "x"},
            [user.email, "a@example.com", "b@example.com"],
            notification_category=eu.INTEGRATION_ERRORS,
        )

        assert reached == 2

    def test_plain_text_part_carries_the_link(self, user):
        (message,) = _send([user.email], eu.INTEGRATION_ERRORS)

        assert _token_from(message) in message.body

    @override_settings(FI_API_PUBLIC_URL="http://localhost:8000")
    def test_one_click_header_only_over_https(self, user):
        (message,) = _send([user.email], eu.INTEGRATION_ERRORS)

        assert "List-Unsubscribe" in message.extra_headers
        assert "List-Unsubscribe-Post" not in message.extra_headers

    @pytest.mark.parametrize(
        "category, scope",
        [("newsletter", None), (eu.MONITOR_ALERTS, None), (eu.INTEGRATION_ERRORS, "x")],
        ids=["unknown-category", "monitor-without-id", "scope-on-account-category"],
    )
    def test_rejects_an_unsupported_category_or_scope(self, user, category, scope):
        with pytest.raises(ValueError):
            _send([user.email], category, scope)

        assert mail.outbox == []


@pytest.mark.django_db
class TestReviewRound2Page:
    """Review round 2, checkpoint 3: the public page and its contract."""

    @override_settings(FI_API_PUBLIC_URL="https://host.test/api")
    def test_form_posts_to_the_same_public_address_as_the_link(self, api_client, user):
        (message,) = _send([user.email], eu.INTEGRATION_ERRORS)
        link = message.extra_headers["List-Unsubscribe"].strip("<>")

        page = api_client.get(URL, {"token": _token_from(message)}).content.decode()

        assert link.startswith(f"https://host.test/api{URL}?token=")
        assert f"action='{link}'" in page

    def test_post_without_a_button_or_one_click_marker_changes_nothing(
        self, api_client, user
    ):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))

        response = api_client.post(f"{URL}?token={token}", {}, format="multipart")

        assert response.status_code == 400
        assert eu.is_subscribed(_link(user, eu.INTEGRATION_ERRORS))

    def test_page_answers_a_browser_that_accepts_only_html(self, api_client, user):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))

        response = api_client.get(URL, {"token": token}, HTTP_ACCEPT="text/html")

        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/html")

    def test_page_fits_a_phone_and_follows_light_or_dark(self, api_client, user):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))

        page = api_client.get(URL, {"token": token}).content

        assert b"name='viewport'" in page
        assert b"prefers-color-scheme" in page

    def test_monitor_page_names_the_monitor(self, api_client, monitor):
        token = eu.make_token("oncall@example.com", eu.MONITOR_ALERTS, str(monitor.id))

        page = api_client.get(URL, {"token": token}).content.decode()

        assert f"“{monitor.name}”" in page

    def test_digest_page_names_both_tracks(self, api_client, user):
        token = eu.make_token(*_link(user, eu.ANNOTATION_DIGEST))

        page = api_client.get(URL, {"token": token}).content

        assert b"daily and realtime" in page

    def test_contract_declares_the_token_html_and_no_auth(self):
        import json
        from pathlib import Path

        spec = json.loads(
            (
                Path(__file__).resolve().parents[3]
                / "api_contracts/openapi/swagger.json"
            ).read_text()
        )
        for path in (
            URL,
            "/accounts/notifications/unsubscribe/",
            "/accounts/notifications/snooze/",
        ):
            for method, operation in spec["paths"][path].items():
                if method == "parameters":
                    continue
                params = {p["name"]: p for p in operation.get("parameters", [])}
                assert params["token"]["in"] == "query", (path, method)
                assert operation["security"] == [], (path, method)
                assert "text/html" in operation["produces"], (path, method)


def test_link_token_is_kept_out_of_traces_and_request_logs(rf):
    from tfc.logging.middleware import CallbackRequestMiddleware
    from tfc.telemetry.middleware import OTelContextMiddleware

    request = rf.get(URL, {"token": "signed-tok-123"})
    span = mock.Mock()
    OTelContextMiddleware(lambda r: None)._capture_request(span, request)
    recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}

    assert "signed-tok-123" not in recorded["http.url"]
    assert "signed-tok-123" not in recorded.get("http.query_params", "")
    assert "signed-tok-123" not in CallbackRequestMiddleware.format_request(request)


@pytest.mark.django_db
def test_monitor_alert_footer_says_why_the_address_gets_it(monitor):
    (message, _) = _send(
        ["oncall@example.com", "x@example.com"], eu.MONITOR_ALERTS, str(monitor.id)
    )
    html = message.alternatives[0][0]

    assert "this address is on this monitor" in html
    assert "because you have an account" not in html


@pytest.mark.django_db
def test_monitor_alert_rereads_recipients_before_sending(monitor):
    """Review round 2, checkpoint 4: an address unsubscribed after the
    monitor was loaded gets no alert."""
    from tracer.models.monitor import UserAlertMonitor
    from tracer.utils.monitor import _send_alert_email

    loaded = UserAlertMonitor.objects.get(pk=monitor.pk)
    eu.set_subscribed(
        eu.Link("lead@example.com", eu.MONITOR_ALERTS, str(monitor.id)), False
    )
    mail.outbox = []

    _send_alert_email(loaded, "Errors above threshold", "critical")

    assert [m.to for m in mail.outbox] == [["oncall@example.com"]]


@pytest.mark.django_db
def test_unsubscribing_from_one_monitor_leaves_others_alone(
    api_client, monitor, organization, workspace
):
    """Review round 2: the link is scoped to one monitor; the same address on
    another monitor (here in another project) keeps getting its alerts."""
    from tracer.models.monitor import UserAlertMonitor

    other = UserAlertMonitor.objects.create(
        organization=organization,
        workspace=workspace,
        project=monitor.project,
        name="Latency",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.1,
        alert_frequency=60,
        notification_emails=["oncall@example.com"],
    )
    token = eu.make_token("oncall@example.com", eu.MONITOR_ALERTS, str(monitor.id))

    api_client.post(f"{URL}?token={token}", ONE_CLICK, format="multipart")

    monitor.refresh_from_db()
    other.refresh_from_db()
    assert "oncall@example.com" not in monitor.notification_emails
    assert other.notification_emails == ["oncall@example.com"]


@pytest.mark.django_db
def test_a_dropped_mail_connection_is_reopened_for_the_next_recipient(user):
    """Review round 2: an SMTP server that drops the session fails every later
    send on it, so one failure must not silently skip the other recipients."""
    from smtplib import SMTPServerDisconnected

    from django.core.mail.backends.locmem import EmailBackend

    from tfc.utils import email as email_module

    real_send = email_module._send

    def drops_after_first(subject, template, context, to, *args, connection, **kw):
        if getattr(connection, "dead", False):
            raise SMTPServerDisconnected("please run connect() first")
        if to == ["first@example.com"]:
            connection.dead = True
            raise SMTPServerDisconnected("server closed the connection")
        return real_send(
            subject, template, context, to, *args, connection=connection, **kw
        )

    def close(self):
        self.dead = False

    with (
        mock.patch.object(email_module, "_send", side_effect=drops_after_first),
        mock.patch.object(EmailBackend, "close", close),
    ):
        messages = _send(
            ["first@example.com", user.email, "third@example.com"],
            eu.INTEGRATION_ERRORS,
        )

    assert [m.to for m in messages] == [[user.email], ["third@example.com"]]


@pytest.mark.django_db
def test_link_for_a_deleted_account_says_so(api_client, user):
    token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))
    # The fixture user is the deletion target, not the membership audit actor.
    set_workspace_context(user=None)
    user.delete()

    page = api_client.get(URL, {"token": token}).content
    response = api_client.post(f"{URL}?token={token}", ONE_CLICK, format="multipart")

    assert b"Account deleted" in page
    assert b"Account deleted" in response.content


@pytest.mark.django_db
def test_recipient_reload_failure_stays_inside_the_alert_email(monitor):
    """review-factory F2: a database error while re-reading the recipients
    must not escape and retry the whole monitor task."""
    from django.db import OperationalError

    from tracer.models.monitor import UserAlertMonitor
    from tracer.utils.monitor import _send_alert_email

    mail.outbox = []
    with mock.patch.object(
        UserAlertMonitor, "refresh_from_db", side_effect=OperationalError("blip")
    ):
        _send_alert_email(monitor, "Errors above threshold", "critical")

    assert mail.outbox == []


@pytest.mark.django_db
class TestMergeGateReview:
    """Merge-gate review at 051307efe5."""

    @override_settings(
        FI_API_PUBLIC_URL="/api", FRONTEND_BASE_URL="https://app.acme.test"
    )
    def test_single_origin_install_emails_an_absolute_link(self, user):
        # The documented route-split install publishes the API as VITE_HOST_API=/api.
        (message,) = _send([user.email], eu.INTEGRATION_ERRORS)
        link = message.extra_headers["List-Unsubscribe"].strip("<>")

        assert link.startswith(f"https://app.acme.test/api{URL}?token=")
        assert (
            message.extra_headers["List-Unsubscribe-Post"]
            == "List-Unsubscribe=One-Click"
        )
        assert link in message.alternatives[0][0]

    @override_settings(FI_API_PUBLIC_URL="/api", FRONTEND_BASE_URL="")
    def test_relative_api_url_without_a_public_origin_falls_back_to_base_url(
        self, user
    ):
        with override_settings(BASE_URL="http://localhost:8000"):
            assert eu.public_api_url() == "http://localhost:8000/api"

    def test_browser_post_keeps_the_token_out_of_trace_headers(self, rf):
        from tfc.telemetry.middleware import OTelContextMiddleware

        page = f"https://app.acme.test{URL}?token=signed-tok-123"
        request = rf.post(
            f"{URL}?token=signed-tok-123", {"action": "unsubscribe"}, HTTP_REFERER=page
        )
        span = mock.Mock()
        OTelContextMiddleware(lambda r: None)._capture_request(span, request)
        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}

        assert "signed-tok-123" not in recorded["http.request.headers"]
        assert f"https://app.acme.test{URL}" in recorded["http.request.headers"]

    def test_emailed_link_pages_send_no_referrer(self, api_client, user):
        token = eu.make_token(*_link(user, eu.INTEGRATION_ERRORS))

        page = api_client.get(URL, {"token": token})
        done = api_client.post(f"{URL}?token={token}", ONE_CLICK, format="multipart")
        invalid = api_client.get(URL, {"token": "garbage"})

        for response in (page, done, invalid):
            assert response["Referrer-Policy"] == "no-referrer"

    @pytest.mark.parametrize(
        "path, body, written",
        [
            (
                "/accounts/organizations/switch/",
                lambda u, w: {"organization_id": str(u.organization_id)},
                lambda u, w: ("currentOrganizationId", str(u.organization_id)),
            ),
            (
                "/accounts/organizations/",
                lambda u, w: {"organization_id": str(u.organization_id)},
                lambda u, w: ("currentOrganizationId", str(u.organization_id)),
            ),
            (
                "/accounts/workspace/switch/",
                lambda u, w: {"new_workspace_id": str(w.id)},
                lambda u, w: ("currentWorkspaceId", str(w.id)),
            ),
        ],
        ids=["org-switch", "org-select", "workspace-switch"],
    )
    def test_switch_that_read_the_user_before_an_unsubscribe_keeps_it(
        self, auth_client, user, workspace, path, body, written
    ):
        # auth_client holds the user object as the request loaded it, before
        # the unsubscribe below commits: an in-flight switch.
        eu.set_subscribed(_link(user, eu.INTEGRATION_ERRORS), False)
        assert eu.USER_CONFIG_KEY not in (user.config or {})

        response = auth_client.post(path, body(user, workspace), format="json")

        assert response.status_code == 200, response.content
        stored = type(user).objects.get(pk=user.pk).config
        assert stored[eu.USER_CONFIG_KEY] == [eu.INTEGRATION_ERRORS]
        key, value = written(user, workspace)
        assert stored[key] == value  # the switch's own change still lands
