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


@pytest.mark.parametrize(
    "meanwhile", [{"is_active": False}, {"events": ["error.occurred"]}, {}]
)
def test_a_budget_whose_email_failed_is_named_later(auth_client, alert, meanwhile):
    """Also when the alert did not ask for budgets for a moment, just then."""
    alert_dispatcher._record([alert.id], [_budget("Anna")])

    def refused(*args, **kwargs):
        AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(**meanwhile)
        return {"success": False, "error": email_sender.PROVIDER_REFUSED}

    with patch.object(email_sender, "deliver_email", side_effect=refused):
        alert_dispatcher.dispatch_pending(org_id=str(alert.organization_id))
    alert.refresh_from_db()
    state = alert.dispatch_state
    assert state["sending"] == {} and bool(state["pending"]) is not bool(meanwhile)
    saved = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {"is_active": True, "events": ["budget.exceeded"]},
        format="json",
    )
    assert saved.status_code == 200, saved.content
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    assert _named(_run(alert, 6), ["Anna"]) == ["Anna"]
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    assert _run(alert, 12) == []  # and once


class Stopped(BaseException):
    """The program ends in the middle: nothing catches it."""


def _stopped_in_the_middle(alert):
    with (
        patch.object(email_sender, "deliver_email", side_effect=Stopped),
        pytest.raises(Stopped),
    ):
        alert_dispatcher.dispatch_pending(org_id=str(alert.organization_id))
    alert.refresh_from_db()


@pytest.mark.parametrize("cooldown, soon, late", [(5, 4, 6), (0, 9, 11)])
def test_a_budget_of_an_email_that_was_cut_off_is_named(alert, cooldown, soon, late):
    """After the cooldown, and without one after the longest time that a send takes."""
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
        cooldown_minutes=cooldown
    )
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    _stopped_in_the_middle(alert)
    assert alert.dispatch_state["budget_keys"] == {}
    assert alert_dispatcher._record([alert.id], [_budget("Anna")]) == []
    assert _run(alert, soon) == []
    assert _named(_run(alert, late), ["Anna"]) == ["Anna"]
    assert _run(alert, late + 60) == []


def test_a_budget_of_a_send_that_takes_very_long_is_told_once(alert):
    """It waits again after the cooldown, and then the first send does end."""
    alert_dispatcher._record([alert.id], [_budget("Anna"), _budget("Ben", 1)])
    claimed = alert_dispatcher._claim(alert.id, timezone.now())
    now = timezone.now()
    first_alert, first, _, _ = claimed
    first_alert.refresh_from_db()
    began = first_alert.last_triggered_at
    later = now + timedelta(minutes=6)
    refused = {"success": False, "error": email_sender.PROVIDER_REFUSED}
    with patch.object(email_sender, "deliver_email", return_value=refused):
        alert_dispatcher._send_one(alert.id, later)
    alert.refresh_from_db()
    assert set(alert.dispatch_state["pending"]["budget.exceeded"]["budgets"]) == {
        "user:Anna",
        "user:Ben",
    }
    alert_dispatcher._finish(first_alert, first, began, {"success": True})
    assert _run(alert, 60) == []
    assert set(alert.dispatch_state["budget_keys"]) == {"user:Anna", "user:Ben"}


def test_a_budget_that_was_told_late_leaves_the_others_waiting(alert):
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    now = timezone.now()
    first_alert, first, _, _ = alert_dispatcher._claim(alert.id, now)
    refused = {"success": False, "error": email_sender.PROVIDER_REFUSED}
    alert_dispatcher._record([alert.id], [_budget("Ben", 1)])
    assert _named(_run(alert, 6, answer=refused), ["Anna", "Ben"]) == ["Anna", "Ben"]
    alert_dispatcher._finish(first_alert, first, now, {"success": True})
    assert _named(_run(alert, 60), ["Anna", "Ben"]) == ["Ben"]


def test_a_failure_after_an_unconfirmed_email_is_what_the_alert_says(alert):
    alert_dispatcher._record([alert.id], [_error()])
    _run(alert, answer={"success": True, "unconfirmed": True})
    assert alert.dispatch_state["unconfirmed"] is True
    alert_dispatcher._record([alert.id], [_error()])
    _run(alert, 6, answer={"success": False, "error": email_sender.PROVIDER_REFUSED})
    assert alert.dispatch_state["unconfirmed"] is False
    assert alert.last_error == email_sender.PROVIDER_REFUSED


def test_corrected_settings_are_tried_at_once(auth_client, alert):
    alert_dispatcher._record([alert.id], [_error()])
    _run(alert, answer={"success": False, "error": email_sender.PROVIDER_REFUSED})
    assert _save(auth_client, alert, name="the same settings").status_code == 200
    assert _run(alert) == []
    config = {"api_key": "a-new-made-up-key"}
    assert _save(auth_client, alert, provider_config=config).status_code == 200
    assert len(_run(alert)) == 1


def test_a_budget_that_a_later_email_told_does_not_wait_again(alert):
    """The first send takes longer than the cooldown and fails after the second one."""
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    now = timezone.now()
    first_alert, first, previous, failures = alert_dispatcher._claim(alert.id, now)
    assert _named(_run(alert, 6), ["Anna"]) == ["Anna"]
    refused = {"success": False, "error": email_sender.PROVIDER_REFUSED}
    alert_dispatcher._release(first_alert, first, previous, failures + 1, now, refused)
    assert _run(alert, 60) == []


def test_a_cut_off_email_of_an_alert_that_was_switched_off_is_over(auth_client, alert):
    """Its budgets do not wait, and they are not told either."""
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    _stopped_in_the_middle(alert)
    for active in (False, True):
        assert _save(auth_client, alert, is_active=active).status_code == 200
    assert _run(alert, 6) == []
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    assert _named(_run(alert, 6), ["Anna"]) == ["Anna"]


def test_a_budget_counts_as_told_when_its_email_was_confirmed(alert):
    """A server that has the email can still refuse it, so the next refusal names it."""
    alert_dispatcher._record([alert.id], [_budget("Anna"), _error()])
    unconfirmed = {"success": True, "unconfirmed": True}
    assert _named(_run(alert, answer=unconfirmed), ["Anna"]) == ["Anna"]
    assert alert.dispatch_state["unconfirmed"] is True and not alert.last_error
    assert _run(alert, 6) == []  # nothing is sent again by itself
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    assert _named(_run(alert, 12), ["Anna"]) == ["Anna"]
    assert alert.dispatch_state["unconfirmed"] is False
    alert_dispatcher._record([alert.id], [_budget("Anna")])
    assert _run(alert, 18) == []


def test_an_email_says_of_each_budget_when_and_which_request(alert):
    budget = _budget("Anna")
    budget["at"] = "2026-12-26T14:54:48.685130+00:00"
    budget["context"] |= {
        "request_id": "req-7",
        "model": "a-model",
        "provider": "a-provider",
        "api_key_name": "app <key>",
        "status_code": 429,
    }
    alert_dispatcher._record([alert.id], [budget])
    (body,) = _run(alert)
    assert (
        "The budget of Anna is used up.<br>26 Dec, 14:54 UTC<br>Key: app &lt;key&gt;"
        "<br>Request: req-7<br>Model: a-model, a-provider</td>"
    ) in body
    assert "14:54:48" not in body


@pytest.mark.parametrize("provider, who", [("sendgrid", "email provider")])
def test_a_test_email_that_is_not_confirmed_is_not_called_sent(
    auth_client, alert, provider, who
):
    alert_dispatcher._record([alert.id], [_error()])
    _run(alert, answer={"success": False, "error": email_sender.PROVIDER_UNREACHABLE})
    with patch.object(email_sender.requests, "post", side_effect=requests.ReadTimeout):
        answer = auth_client.post(f"{ALERTS_URL}{alert.id}/test/", {}, format="json")
    assert answer.status_code == 200 and answer.json()["result"] == {
        "message": f"The {who} took the test email and has not confirmed it yet. "
        "Check the inbox.",
        "unconfirmed": True,
    }
    shown = auth_client.get(f"{ALERTS_URL}{alert.id}/").json()["result"]
    assert shown["delivery_unconfirmed"] is True
    alert.refresh_from_db()
    assert alert.last_error and alert.dispatch_state["retry"]  # it proved nothing
    with patch.object(email_sender, "deliver_email", return_value={"success": True}):
        auth_client.post(f"{ALERTS_URL}{alert.id}/test/", {}, format="json")
    shown = auth_client.get(f"{ALERTS_URL}{alert.id}/").json()["result"]
    assert shown["delivery_unconfirmed"] is False and not shown["last_error"]


def _during_the_save(monkeypatch, happens):
    """``happens`` while the name of the mail server is looked up, before the write."""
    monkeypatch.setattr(
        "agentcc.serializers.email_alert.ensure_public_smtp_host_port",
        lambda *args, **kwargs: happens(),
    )


@pytest.fixture
def smtp_alert(alert):
    alert.provider = "smtp"
    alert.encrypted_config = CredentialManager.encrypt(
        {
            "host": "mail.example.com",
            "username": "alerts",
            "password": "a-made-up-password",
            "from_email": "alerts@example.com",
        }
    )
    alert.save()
    return alert


def _save(auth_client, alert, **changes):
    return auth_client.patch(f"{ALERTS_URL}{alert.id}/", changes, format="json")


SENDER = {"from_email": "new@example.com"}


def test_a_save_keeps_the_event_that_comes_meanwhile(
    auth_client, smtp_alert, monkeypatch
):
    _during_the_save(
        monkeypatch, lambda: alert_dispatcher._record([smtp_alert.id], [_error()])
    )
    assert _save(auth_client, smtp_alert, provider_config=SENDER).status_code == 200
    assert len(_run(smtp_alert)) == 1


def test_a_save_does_not_bring_back_what_was_sent_meanwhile(
    auth_client, smtp_alert, monkeypatch
):
    alert_dispatcher._record([smtp_alert.id], [_budget("Anna"), _error()])
    sent = []
    _during_the_save(monkeypatch, lambda: sent.extend(_run(smtp_alert)))
    assert _save(auth_client, smtp_alert, provider_config=SENDER).status_code == 200
    assert len(sent) == 1 and _run(smtp_alert, 6) == []
    assert smtp_alert.last_triggered_at is not None


def test_a_save_writes_its_own_fields_only(auth_client, smtp_alert, monkeypatch):
    """Somebody else renames the alert and moves it to another server meanwhile."""
    config = CredentialManager.decrypt(bytes(smtp_alert.encrypted_config))
    moved = config | {"host": "other.example.com", "password": "another-made-up"}

    def somebody_else():
        AgentccEmailAlert.no_workspace_objects.filter(id=smtp_alert.id).update(
            name="renamed", encrypted_config=CredentialManager.encrypt(moved)
        )

    _during_the_save(monkeypatch, somebody_else)
    saved = _save(auth_client, smtp_alert, cooldown_minutes=9, provider_config=SENDER)
    assert saved.status_code == 200, saved.content
    smtp_alert.refresh_from_db()
    assert (smtp_alert.name, smtp_alert.cooldown_minutes) == ("renamed", 9)
    now = CredentialManager.decrypt(bytes(smtp_alert.encrypted_config))
    assert (now["host"], now["password"], now["from_email"]) == (
        "other.example.com",
        "another-made-up",
        "new@example.com",
    )
    # The password that the other one saved goes to no server that it is not for.
    back = _save(auth_client, smtp_alert, provider_config={"host": "mail.example.com"})
    assert back.status_code == 400 and "password again" in back.content.decode()


def test_the_password_of_a_save_meanwhile_stays_with_its_server(
    auth_client, smtp_alert, monkeypatch
):
    config = CredentialManager.decrypt(bytes(smtp_alert.encrypted_config))
    moved = config | {"host": "other.example.com", "password": "another-made-up"}
    _during_the_save(
        monkeypatch,
        lambda: AgentccEmailAlert.no_workspace_objects.filter(id=smtp_alert.id).update(
            encrypted_config=CredentialManager.encrypt(moved)
        ),
    )
    page = {"host": "mail.example.com", "username": "alerts"} | SENDER
    saved = _save(auth_client, smtp_alert, provider_config=page)
    assert saved.status_code == 400 and "password again" in saved.content.decode()
    smtp_alert.refresh_from_db()
    now = CredentialManager.decrypt(bytes(smtp_alert.encrypted_config))
    assert now == moved


def test_a_user_name_needs_the_password_that_is_saved_now(
    auth_client, smtp_alert, monkeypatch
):
    """Somebody else takes the login out meanwhile."""
    config = CredentialManager.decrypt(bytes(smtp_alert.encrypted_config))
    without = config | {"username": "", "password": ""}
    _during_the_save(
        monkeypatch,
        lambda: AgentccEmailAlert.no_workspace_objects.filter(id=smtp_alert.id).update(
            encrypted_config=CredentialManager.encrypt(without)
        ),
    )
    saved = _save(auth_client, smtp_alert, provider_config={"username": "somebody"})
    assert saved.status_code == 400 and "or neither" in saved.content.decode()


def test_another_provider_starts_without_the_notes_of_the_old_one(
    auth_client, smtp_alert
):
    AgentccEmailAlert.no_workspace_objects.filter(id=smtp_alert.id).update(
        dispatch_state={"unconfirmed": True, "certificate_unverified": True}
    )
    config = {"api_key": "a-made-up-key", "from_email": "a@example.com"}
    saved = _save(auth_client, smtp_alert, provider="resend", provider_config=config)
    shown = saved.json()["result"]
    assert (shown["delivery_unconfirmed"], shown["certificate_unverified"]) == (
        False,
        False,
    )
    assert shown["provider_config"] == {
        "api_key": "****",
        "from_email": "a@example.com",
    }


def test_an_alert_that_was_deleted_meanwhile_is_not_saved(
    auth_client, smtp_alert, monkeypatch
):
    _during_the_save(
        monkeypatch,
        lambda: AgentccEmailAlert.no_workspace_objects.filter(id=smtp_alert.id).update(
            deleted=True
        ),
    )
    saved = _save(auth_client, smtp_alert, provider_config=SENDER)
    assert saved.status_code == 400 and "not found" in saved.content.decode()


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
    alert.refresh_from_db()
    assert alert.dispatch_state["unconfirmed"] is True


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
    assert result.get("unconfirmed", False) is sent


def _stored(alert):
    alert.refresh_from_db()
    return alert.provider, CredentialManager.decrypt(bytes(alert.encrypted_config))


SHOWN = {"provider": "smtp", "host": "Mail.example.com ", "port": None}
TYPED = {"password": "typed-for-the-first-one"}


@pytest.mark.parametrize("meanwhile", [False, True])
@pytest.mark.parametrize(
    "moved", [{"host": "other.example.com"}, {"port": 2525}], ids=["host", "port"]
)
def test_a_typed_password_goes_to_no_server_that_the_form_did_not_show(
    auth_client, smtp_alert, monkeypatch, moved, meanwhile
):
    """Somebody else moves the alert while the form is open, or while it is saved."""
    _, config = _stored(smtp_alert)
    theirs = config | {"password": "theirs"} | moved

    def somebody_else():
        AgentccEmailAlert.no_workspace_objects.filter(id=smtp_alert.id).update(
            encrypted_config=CredentialManager.encrypt(theirs)
        )

    if meanwhile:
        _during_the_save(monkeypatch, somebody_else)
    else:
        somebody_else()
        _during_the_save(monkeypatch, lambda: None)
    saved = _save(
        auth_client,
        smtp_alert,
        name="renamed",
        provider_config=TYPED,
        shown_connection=SHOWN,
    )
    assert saved.status_code == 400
    assert "enter the password for the server it shows" in saved.content.decode()
    assert "typed-for" not in saved.content.decode()
    assert _stored(smtp_alert) == ("smtp", theirs) and smtp_alert.name == "mail"


def test_a_typed_password_is_saved_for_the_server_that_the_form_showed(
    auth_client, smtp_alert, monkeypatch
):
    _during_the_save(monkeypatch, lambda: None)
    saved = _save(
        auth_client, smtp_alert, provider_config=TYPED, shown_connection=SHOWN
    )
    assert saved.status_code == 200, saved.content
    assert "shown_connection" not in saved.json()["result"]
    assert _stored(smtp_alert)[1]["password"] == TYPED["password"]
    # A request that says nothing of a server, as a script sends it, works as before.
    again = _save(auth_client, smtp_alert, provider_config={"password": "a-third"})
    assert again.status_code == 200
    assert _stored(smtp_alert)[1]["password"] == "a-third"
    # And without a secret there is nothing to keep from anybody.
    other = {"provider": "smtp", "host": "elsewhere.example.com", "port": 1}
    named = _save(auth_client, smtp_alert, name="renamed", shown_connection=other)
    assert named.status_code == 200, named.content


@pytest.mark.parametrize("whole", [False, True])
def test_a_typed_key_goes_to_no_provider_that_the_form_did_not_show(
    auth_client, alert, whole
):
    """``whole``: the person chose a provider too, so the request has all settings."""
    theirs = {"api_key": "theirs", "from_email": "b@example.com"}
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
        provider="resend", encrypted_config=CredentialManager.encrypt(theirs)
    )
    config = {"api_key": "typed-for-sendgrid"}
    more = {"provider": "sendgrid"} if whole else {}
    if whole:
        config["from_email"] = "a@example.com"
    shown = {"provider": "sendgrid", "host": None, "port": None}
    saved = _save(
        auth_client, alert, provider_config=config, shown_connection=shown, **more
    )
    assert saved.status_code == 400
    assert "enter the API key for the provider it shows" in saved.content.decode()
    assert _stored(alert) == ("resend", theirs)


def test_a_new_alert_takes_no_notice_of_what_a_form_showed(auth_client, monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", lambda *a, **kw: None)
    created = auth_client.post(
        ALERTS_URL,
        {
            "name": "new",
            "recipients": ["ops@example.com"],
            "events": ["error.occurred"],
            "provider": "sendgrid",
            "provider_config": {"api_key": "a-made-up-key", "from_email": "a@b.io"},
            "shown_connection": {"provider": "smtp"},
        },
        format="json",
    )
    assert created.status_code == 200, created.content


UNVERIFIED = {"certificate_unverified": True}


@pytest.mark.parametrize("how", ["an event", "a failure", "a test"])
def test_an_old_send_says_nothing_of_the_new_mail_server(smtp_alert, how):
    """Somebody saves another server while an email to the old one is on its way."""
    alert_dispatcher._record([smtp_alert.id], [_error()])
    new = {"host": "new.example.com", "from_email": "a@example.com"}

    def on_its_way(*args, **kwargs):
        AgentccEmailAlert.no_workspace_objects.filter(id=smtp_alert.id).update(
            encrypted_config=CredentialManager.encrypt(new)
        )
        if how == "a failure":
            return UNVERIFIED | {
                "success": False,
                "error": email_sender.SMTP_CONNECT_FAILED,
            }
        return UNVERIFIED | {"success": True}

    with patch.object(email_sender, "deliver_email", side_effect=on_its_way):
        if how == "a test":
            email_sender.send_test_email(smtp_alert)
        else:
            alert_dispatcher.dispatch_pending(org_id=str(smtp_alert.organization_id))
    smtp_alert.refresh_from_db()
    assert not smtp_alert.dispatch_state.get("certificate_unverified")
    if how == "a failure":  # the new server is tried at once
        assert len(_run(smtp_alert)) == 1


def test_a_failed_send_with_the_same_settings_waits(smtp_alert):
    alert_dispatcher._record([smtp_alert.id], [_error()])
    refused = {"success": False, "error": email_sender.SMTP_CONNECT_FAILED}
    assert len(_run(smtp_alert, answer=refused)) == 1
    assert _run(smtp_alert) == []
