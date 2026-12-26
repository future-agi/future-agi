"""What an alert keeps for its next email, what that email says, and what ends the wait."""

import socket
import threading
from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from cryptography.fernet import Fernet
from django.utils import timezone

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.services import alert_dispatcher, email_sender
from integrations.services.credentials import CredentialManager

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

ALERTS_URL = "/agentcc/email-alerts/"
SECRET = "a-made-up-text-of-the-provider"


@pytest.fixture(autouse=True)
def _env(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture
def alert(organization):
    return AgentccEmailAlert.no_workspace_objects.create(
        organization=organization,
        name="mail",
        recipients=["ops@example.com"],
        events=["error.occurred", "budget.exceeded"],
        provider="sendgrid",
        cooldown_minutes=5,
        encrypted_config=CredentialManager.encrypt(
            {"api_key": "a-made-up-key", "from_email": "alerts@example.com"}
        ),
    )


def _budget(name, second=0):
    at = timezone.now() + timedelta(seconds=second)
    return {
        "event": "budget.exceeded",
        "at": at.isoformat(),
        "context": {"error_message": f"The budget of {name} is used up."},
        "budget_key": f"user:{name}",
        "budget_key_expires": at + timedelta(days=20),
    }


def _error():
    return {"event": "error.occurred", "at": timezone.now().isoformat(), "context": {}}


def _run(alert, minutes=0, answer=None):
    """The bodies of the emails of one run, ``minutes`` from now."""
    with patch.object(
        email_sender, "deliver_email", return_value=answer or {"success": True}
    ) as deliver:
        alert_dispatcher.dispatch_pending(
            org_id=str(alert.organization_id),
            now=timezone.now() + timedelta(minutes=minutes),
        )
    alert.refresh_from_db()
    return [call.args[3] for call in deliver.call_args_list]


def _named(bodies, names):
    return [name for name in names if any(f"of {name} is" in body for body in bodies)]


def test_an_email_names_each_budget_that_was_used_up_in_the_cooldown(alert):
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    assert _named(_run(alert), ["Anna"]) == ["Anna"]
    alert_dispatcher._record(
        [alert.id], [_budget("Ben", 1), _budget("Carl", 2), _budget("Ben", 3)]
    )
    bodies = _run(alert, 6)
    assert len(bodies) == 1 and _named(bodies, ["Anna", "Ben", "Carl"]) == [
        "Ben",
        "Carl",
    ]
    # Each is told once for its period.
    assert (
        alert_dispatcher._record(
            [alert.id], [_budget("Anna"), _budget("Ben"), _budget("Carl")]
        )
        == []
    )
    assert _run(alert, 12) == []


def test_an_email_names_ten_budgets_and_the_next_one_the_rest(alert):
    names = [f"P{number:02}" for number in range(12)]
    alert_dispatcher._record([alert.id], [_budget(n, i) for i, n in enumerate(names)])
    first = _run(alert)
    assert _named(first, names) == names[:10] and "and 2 more" in first[0]
    assert set(alert.dispatch_state["budget_keys"]) == {f"user:{n}" for n in names[:10]}
    second = _run(alert, 6)
    assert _named(second, names) == names[10:] and "more" not in second[0]
    assert _run(alert, 12) == []


def test_a_budget_is_told_only_by_an_email_that_went_out(alert):
    alert_dispatcher._record([alert.id], [_budget("Anna"), _error()])
    refused = {"success": False, "error": email_sender.PROVIDER_REFUSED}
    assert _named(_run(alert, answer=refused), ["Anna"]) == ["Anna"]
    assert alert.dispatch_state["budget_keys"] == {}
    alert_dispatcher._record([alert.id], [_budget("Anna"), _budget("Ben", 1)])
    bodies = _run(alert, 6)
    assert len(bodies) == 1 and _named(bodies, ["Anna", "Ben"]) == ["Anna", "Ben"]


def test_budgets_without_a_place_come_with_their_next_refusal(alert, monkeypatch):
    monkeypatch.setattr(alert_dispatcher, "MAX_WAITING_BUDGETS", 2)
    names = ["Anna", "Ben", "Carl"]
    alert_dispatcher._record([alert.id], [_budget(n, i) for i, n in enumerate(names)])
    assert _named(_run(alert), names) == ["Anna", "Ben"]
    alert_dispatcher._record([alert.id], [_budget("Carl")])
    assert _named(_run(alert, 6), names) == ["Carl"]


def test_what_an_alert_no_longer_asks_for_is_not_sent(auth_client, alert):
    alert_dispatcher._record([alert.id], [_error(), _budget("Anna")])
    saved = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/", {"events": ["budget.exceeded"]}, format="json"
    )
    assert saved.status_code == 200, saved.content
    bodies = _run(alert)
    assert len(bodies) == 1 and "error.occurred" not in bodies[0]


def test_what_waited_before_an_alert_was_switched_off_is_not_sent(auth_client, alert):
    alert_dispatcher._record([alert.id], [_error()])
    for active in (False, True):
        saved = auth_client.patch(
            f"{ALERTS_URL}{alert.id}/", {"is_active": active}, format="json"
        )
        assert saved.status_code == 200, saved.content
    assert _run(alert) == []


def test_an_alert_switched_off_during_a_failed_send_gets_nothing_back(alert):
    alert_dispatcher._record([alert.id], [_error()])

    def switched_off(*args, **kwargs):
        AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
            is_active=False
        )
        return {"success": False, "error": email_sender.SEND_FAILED}

    with patch.object(email_sender, "deliver_email", side_effect=switched_off):
        alert_dispatcher.dispatch_pending(org_id=str(alert.organization_id))
    alert.refresh_from_db()
    assert alert.dispatch_state["pending"] == {}


@pytest.mark.parametrize("works", [True, False])
def test_a_test_email_that_works_ends_the_wait(auth_client, alert, works):
    alert_dispatcher._record([alert.id], [_error()])
    _run(alert, answer={"success": False, "error": email_sender.PROVIDER_UNREACHABLE})
    assert alert.last_error and _run(alert) == []
    answer = (
        {"success": True}
        if works
        else {"success": False, "error": email_sender.PROVIDER_REFUSED}
    )
    with patch.object(email_sender, "deliver_email", return_value=answer):
        auth_client.post(f"{ALERTS_URL}{alert.id}/test/", {}, format="json")
    alert.refresh_from_db()
    assert bool(alert.last_error) is not works
    assert len(_run(alert)) == (1 if works else 0)


def test_the_providers_answer_is_not_in_the_log(alert, caplog, capsys):
    alert_dispatcher._record([alert.id], [_error()])
    answer = requests.Response()
    answer.status_code, answer._content = 401, SECRET.encode()
    with patch.object(email_sender.requests, "post", return_value=answer):
        alert_dispatcher.dispatch_pending(org_id=str(alert.organization_id))
    alert.refresh_from_db()
    assert alert.last_error == "SendGrid error (HTTP 401)."
    logged = caplog.text + "".join(capsys.readouterr())
    assert "HTTP 401" in logged and SECRET not in logged


@pytest.mark.parametrize("provider", ["sendgrid", "resend"])
def test_a_provider_that_is_slow_to_answer_gets_the_email_once(alert, provider):
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(provider=provider)
    alert_dispatcher._record([alert.id], [_error()])
    for error, sent in ((requests.ConnectTimeout, 0), (requests.ReadTimeout, 1)):
        with patch.object(email_sender.requests, "post", side_effect=error):
            totals = alert_dispatcher.dispatch_pending(
                org_id=str(alert.organization_id),
                now=timezone.now() + timedelta(minutes=10 * sent),
            )
        assert totals == {"sent": sent, "failed": 1 - sent}


class SlowServer(threading.Thread):
    """A mail server that says nothing more after the command ``silent_after``."""

    def __init__(self, silent_after):
        super().__init__(daemon=True)
        self.silent_after, self.mails = silent_after, 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.done = threading.Event()

    def run(self):
        conn, _ = self.listener.accept()
        lines = conn.makefile("rb")
        conn.sendall(b"220 mail\r\n")
        while line := lines.readline():
            word = line.split()[0].upper().decode()
            if word == "DATA" and self.silent_after != "DATA":
                conn.sendall(b"354 go\r\n")
                while lines.readline() not in (b".\r\n", b""):
                    pass
                self.mails += 1
                word = "THE MAIL"
            if word == self.silent_after:
                self.done.wait(10)
                return
            conn.sendall(b"250 ok\r\n")


@pytest.mark.parametrize(
    "silent_after, sent", [("THE MAIL", True), ("DATA", False), ("RCPT", False)]
)
def test_a_mail_server_that_has_the_whole_mail_gets_it_once(
    monkeypatch, silent_after, sent
):
    monkeypatch.setattr(email_sender, "PROVIDER_TIMEOUT", 0.5)
    server = SlowServer(silent_after)
    server.start()
    config = {"host": "mail.example.com", "from_email": "a@example.com"}
    with patch.object(
        email_sender,
        "resolve_public_smtp_target",
        return_value=(
            "mail.example.com",
            server.listener.getsockname()[1],
            ["127.0.0.1"],
        ),
    ):
        result = email_sender._send_via_smtp(
            config | {"use_tls": False}, ["ops@example.com"], "subject", "body"
        )
    server.done.set()
    server.listener.close()
    assert result["success"] is sent and server.mails == int(sent)
