"""SMTP alerts and the certificate of the mail server, against a mail server in this
process that offers STARTTLS."""

import ipaddress
import socket
import ssl
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.utils import timezone

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.services import alert_dispatcher, email_sender
from agentcc.services.email_sender import SMTP_CERTIFICATE_UNVERIFIED
from integrations.services.credentials import CredentialManager

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

ALERTS_URL = "/agentcc/email-alerts/"
HOST = "mail.example.com"
LOGIN = {"username": "alerts", "password": "a-made-up-password"}


def _certificate(folder, name=HOST, ends=timedelta(days=30)):
    """A certificate that signs itself, as a file with its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    who = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = timezone.now()
    cert = (
        x509.CertificateBuilder()
        .subject_name(who)
        .issuer_name(who)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=60))
        .not_valid_after(now + ends)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(name),
                    x509.IPAddress(ipaddress.ip_address("192.0.2.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = folder / "mail.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    return str(path)


class MailServer(threading.Thread):
    """Takes one mail for each connection and keeps what it was told. ``pause``: seconds
    after a connection in which it refuses the next one."""

    pause, last = 0, 0.0

    def __init__(self, certificate):
        super().__init__(daemon=True)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(certificate)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.told, self.mails, self.connections = [], 0, 0

    def run(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            early, self.last = (
                time.monotonic() < self.last + self.pause,
                time.monotonic(),
            )
            if early:
                conn.sendall(b"421 too many connections\r\n")
                conn.close()
                continue
            try:
                self.talk(conn)
            except OSError:  # the client left, also in the middle of the greeting
                conn.close()

    def talk(self, conn):
        lines, tls = conn.makefile("rb"), False
        conn.sendall(b"220 mail\r\n")
        while line := lines.readline():
            word = line.split()[0].upper()
            self.told.append(line.decode())
            if word == b"EHLO":
                more = b"" if tls else b"250-STARTTLS\r\n"
                conn.sendall(b"250-mail\r\n" + more + b"250 AUTH PLAIN\r\n")
            elif word == b"STARTTLS":
                conn.sendall(b"220 go\r\n")
                conn = self.context.wrap_socket(conn, server_side=True)
                lines, tls = conn.makefile("rb"), True
            elif word == b"AUTH":
                conn.sendall(b"235 ok\r\n")
            elif word == b"DATA":
                conn.sendall(b"354 go\r\n")
                while lines.readline() not in (b".\r\n", b""):
                    pass
                self.mails += 1
                conn.sendall(b"250 ok\r\n")
            elif word == b"QUIT":
                conn.sendall(b"221 bye\r\n")
                conn.close()
                return
            else:
                conn.sendall(b"250 ok\r\n")

    def got_login(self):
        return any(line.startswith("AUTH") for line in self.told)


@pytest.fixture(autouse=True)
def _env(settings, monkeypatch):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", lambda *a, **kw: None)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setattr(
        "agentcc.serializers.email_alert.ensure_public_smtp_host_port",
        lambda *a, **kw: None,
    )


@pytest.fixture
def mail_server(tmp_path):
    started = []

    def start(**certificate):
        path = _certificate(tmp_path, **certificate)
        server = MailServer(path)
        server.start()
        target = patch.object(
            email_sender,
            "resolve_public_smtp_target",
            side_effect=lambda host, port, **_: (host, server.port, ["127.0.0.1"]),
        )
        target.start()
        started.append((server, target))
        return server, path

    yield start
    for server, target in started:
        target.stop()
        server.listener.close()


def _payload(name="mail", **config):
    return {
        "name": name,
        "recipients": ["ops@example.com"],
        "events": ["error.occurred"],
        "provider": "smtp",
        "provider_config": {
            "host": HOST,
            "port": 587,
            "from_email": "alerts@example.com",
            **LOGIN,
            **config,
        },
    }


def _saved_before(organization, **config):
    """An alert as a version before the check saved it."""
    alert = _payload(**config)
    return AgentccEmailAlert.no_workspace_objects.create(
        organization=organization,
        encrypted_config=CredentialManager.encrypt(alert.pop("provider_config")),
        **alert,
    )


def _create(auth_client, **config):
    response = auth_client.post(ALERTS_URL, _payload(**config), format="json")
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _test(auth_client, alert_id):
    return auth_client.post(f"{ALERTS_URL}{alert_id}/test/", {}, format="json")


def _shown(auth_client, alert_id):
    return auth_client.get(f"{ALERTS_URL}{alert_id}/").json()["result"]


@pytest.mark.parametrize(
    "certificate",
    [{}, {"name": "somebody-else.example.net"}, {"ends": -timedelta(days=1)}],
    ids=["an unknown authority", "another host", "one that has ended"],
)
def test_a_new_alert_sends_nothing_without_a_verified_certificate(
    auth_client, mail_server, monkeypatch, certificate
):
    server, path = mail_server(**certificate)
    if certificate:  # the authority alone does not do
        monkeypatch.setenv("SSL_CERT_FILE", path)
    alert = _create(auth_client, verify_certificate=False)  # a caller cannot say so
    assert "verify_certificate" not in alert["provider_config"]
    response = _test(auth_client, alert["id"])
    assert response.status_code == 400
    assert SMTP_CERTIFICATE_UNVERIFIED in response.content.decode()
    assert server.mails == 0 and not server.got_login()
    assert _shown(auth_client, alert["id"])["certificate_unverified"] is False


def test_a_verified_certificate_and_a_relay_without_tls_work(
    auth_client, mail_server, monkeypatch
):
    server, path = mail_server()
    monkeypatch.setenv("SSL_CERT_FILE", path)
    alert = _create(auth_client)
    assert _test(auth_client, alert["id"]).status_code == 200
    assert server.mails == 1 and server.got_login()
    monkeypatch.delenv("SSL_CERT_FILE")
    plain = _create(auth_client, name="plain", use_tls=False, username="", password="")
    assert _test(auth_client, plain["id"]).status_code == 200
    assert server.mails == 2


def _raise(organization, alert):
    alert_dispatcher._record(
        [alert.id],
        [{"event": "error.occurred", "at": timezone.now().isoformat(), "context": {}}],
    )
    alert_dispatcher.dispatch_pending(org_id=str(organization.id))


def test_an_alert_from_before_goes_on_until_its_connection_changes(
    auth_client, organization, mail_server, monkeypatch
):
    server, path = mail_server()
    alert = _saved_before(organization)
    _raise(organization, alert)
    assert server.mails == 1
    shown = _shown(auth_client, alert.id)
    assert shown["certificate_unverified"] is True and not shown["last_error"]

    for active in (False, True):
        auth_client.patch(
            f"{ALERTS_URL}{alert.id}/", {"is_active": active}, format="json"
        )
    assert _shown(auth_client, alert.id)["certificate_unverified"] is True
    assert _test(auth_client, alert.id).status_code == 200 and server.mails == 2

    # A certificate that can be verified ends the notice.
    monkeypatch.setenv("SSL_CERT_FILE", path)
    assert _test(auth_client, alert.id).status_code == 200 and server.mails == 3
    assert _shown(auth_client, alert.id)["certificate_unverified"] is False

    # And once the connection is another one it is needed.
    monkeypatch.delenv("SSL_CERT_FILE")
    assert _test(auth_client, alert.id).status_code == 200
    saved = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {"provider_config": {"username": "somebody", "password": "another-made-up"}},
        format="json",
    )
    assert saved.json()["result"]["certificate_unverified"] is False
    assert _test(auth_client, alert.id).status_code == 400 and server.mails == 4


@pytest.mark.parametrize(
    "change",
    [
        {"cooldown_minutes": 0},
        {"recipients": ["ops@example.com", "more@example.com"]},
        {"provider_config": {"from_email": "new@example.com"}},
        {"provider_config": {"password": LOGIN["password"], "host": HOST.upper()}},
    ],
    ids=["the cooldown", "a recipient", "the sender", "the same login"],
)
def test_another_edit_on_the_page_does_not_stop_an_old_alert(
    auth_client, organization, mail_server, change
):
    server, _ = mail_server()
    alert = _saved_before(organization)
    _raise(organization, alert)
    assert server.mails == 1

    # The page sends the mail settings with every save, without the saved password.
    page = _payload(use_tls=True)
    del page["provider_config"]["password"]
    config = page["provider_config"] | change.get("provider_config", {})
    saved = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        page | {"cooldown_minutes": 0} | change | {"provider_config": config},
        format="json",
    )
    assert saved.status_code == 200, saved.content
    assert saved.json()["result"]["certificate_unverified"] is True
    _raise(organization, alert)
    assert server.mails == 2


@pytest.mark.parametrize(
    "change",
    [
        {"port": 2525, "password": LOGIN["password"]},
        {"host": "other.example.com", "password": LOGIN["password"]},
        {"username": "somebody"},
        {"password": "another-made-up"},
    ],
    ids=["the port", "the host", "the user name", "the password"],
)
def test_a_changed_connection_needs_a_verified_certificate(
    auth_client, organization, mail_server, change
):
    server, _ = mail_server()
    alert = _saved_before(organization)
    saved = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/", {"provider_config": change}, format="json"
    )
    assert saved.status_code == 200, saved.content
    assert _test(auth_client, alert.id).status_code == 400 and server.mails == 0


def test_a_verified_email_ends_the_notice_of_a_checked_alert(
    auth_client, mail_server, monkeypatch
):
    server, path = mail_server()
    monkeypatch.setenv("SSL_CERT_FILE", path)
    alert = _create(auth_client)
    AgentccEmailAlert.no_workspace_objects.filter(id=alert["id"]).update(
        dispatch_state={"certificate_unverified": True}
    )
    assert _shown(auth_client, alert["id"])["certificate_unverified"] is True
    assert _test(auth_client, alert["id"]).status_code == 200 and server.mails == 1
    assert _shown(auth_client, alert["id"])["certificate_unverified"] is False


def test_an_alert_without_tls_has_no_notice_of_a_certificate(auth_client, organization):
    alert = _saved_before(organization)
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
        dispatch_state={"certificate_unverified": True}
    )
    page = {"provider_config": {"host": HOST, "use_tls": False}}
    saved = auth_client.patch(f"{ALERTS_URL}{alert.id}/", page, format="json")
    assert saved.json()["result"]["certificate_unverified"] is False


def test_a_later_edit_does_not_end_the_check(auth_client, mail_server):
    server, _ = mail_server()
    alert = _create(auth_client)
    page = _payload(from_email="new@example.com")
    del page["provider_config"]["password"]
    saved = auth_client.patch(f"{ALERTS_URL}{alert['id']}/", page, format="json")
    assert saved.status_code == 200, saved.content
    assert _test(auth_client, alert["id"]).status_code == 400 and server.mails == 0


def test_starting_with_tls_needs_a_verified_certificate(
    auth_client, organization, mail_server
):
    server, _ = mail_server()
    alert = _saved_before(organization, use_tls=False)
    auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {"provider_config": {"use_tls": True}},
        format="json",
    )
    assert _test(auth_client, alert.id).status_code == 400 and server.mails == 0


def test_a_known_certificate_takes_one_connection_for_each_mail(
    auth_client, organization, mail_server
):
    """Some mail servers refuse a second connection within a short time."""
    server, _ = mail_server()
    alert = _saved_before(organization)
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
        cooldown_minutes=0
    )
    _raise(organization, alert)
    assert (server.mails, server.connections) == (1, 2)  # and one look, without a mail
    _raise(organization, alert)
    assert (server.mails, server.connections) == (2, 3)
    assert _test(auth_client, alert.id).status_code == 200  # and a test looks again
    assert (server.mails, server.connections) == (3, 5)


@pytest.mark.parametrize("page", ["now", "of an earlier version"])
@pytest.mark.parametrize(
    "saved",
    [{"use_tls": False}, {"username": ""}, {"password": "****"}],
    ids=["TLS off", "a password without a user name", "the stars as the password"],
)
def test_an_edit_of_the_cooldown_stops_no_alert(
    auth_client, organization, mail_server, saved, page
):
    """The page sends what was changed. One of an earlier version, which can be open while
    the server is updated, sends the whole connection and always use_tls true."""
    server, _ = mail_server()
    alert = _saved_before(organization, **saved)
    _raise(organization, alert)
    assert server.mails == 1
    body = {"cooldown_minutes": 0}
    if page != "now":
        body |= _payload(use_tls=True)
        if saved.get("username") == "":
            body["provider_config"] |= {"username": "", "password": ""}
        else:
            del body["provider_config"]["password"]
    changed = auth_client.patch(f"{ALERTS_URL}{alert.id}/", body, format="json")
    assert changed.status_code == 200, changed.content
    _raise(organization, alert)
    assert server.mails == 2


def test_a_server_that_takes_one_connection_at_a_time_gets_each_mail(
    auth_client, organization, mail_server
):
    server, _ = mail_server()
    server.pause = 0.6
    alert = _saved_before(organization)
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
        cooldown_minutes=0
    )
    for mails in (1, 2):
        _raise(organization, alert)
        assert server.mails == mails
        time.sleep(0.7)
    # Nobody could look at the certificate yet, so nothing is said of it.
    assert _shown(auth_client, alert.id)["certificate_unverified"] is False
    assert _test(auth_client, alert.id).status_code == 200 and server.mails == 3


def test_a_certificate_that_ends_costs_one_try(
    auth_client, organization, mail_server, monkeypatch
):
    """It could be verified the last time, so the mail goes with the check. That finds out,
    and the connection after it is refused: the next one needs no second."""
    server, path = mail_server()
    alert = _saved_before(organization)
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
        cooldown_minutes=0
    )
    monkeypatch.setenv("SSL_CERT_FILE", path)
    _raise(organization, alert)
    _raise(organization, alert)
    assert (server.mails, server.connections) == (2, 3)
    monkeypatch.delenv("SSL_CERT_FILE")
    server.pause = 0.6
    time.sleep(0.7)
    _raise(organization, alert)
    shown = _shown(auth_client, alert.id)
    assert server.mails == 2
    assert shown["certificate_unverified"] is True and shown["last_error"]
    time.sleep(0.7)
    alert_dispatcher.dispatch_pending(org_id=str(organization.id))
    assert server.mails == 3 and not _shown(auth_client, alert.id)["last_error"]


def _config(alert):
    alert.refresh_from_db()
    return CredentialManager.decrypt(bytes(alert.encrypted_config))


@pytest.mark.parametrize("password", ["****", "", None])
def test_a_password_that_is_none_keeps_the_saved_one(
    auth_client, organization, mail_server, password
):
    """What a read shows in its place, sent back, and an empty one with a user name."""
    server, _ = mail_server()
    alert = _saved_before(organization)
    config = {"username": LOGIN["username"], "password": password, "port": 587}
    changed = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {"provider_config": {k: v for k, v in config.items() if v is not None}},
        format="json",
    )
    assert changed.status_code == 200, changed.content
    assert _config(alert)["password"] == LOGIN["password"]
    _raise(organization, alert)
    assert server.mails == 1
    # Nor does it take the saved one to another server.
    moved = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {
            "provider_config": {"host": "other.example.com"}
            | ({} if password is None else {"password": password})
        },
        format="json",
    )
    assert moved.status_code == 400 and "password again" in moved.content.decode()


def test_a_password_without_a_user_name_does_not_hold_an_edit_back(
    auth_client, organization
):
    alert = _saved_before(organization, username="")
    changed = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {"provider_config": {"host": "other.example.com"}},
        format="json",
    )
    assert changed.status_code == 200, changed.content
    config = _config(alert)
    assert "password" not in config and config["verify_certificate"] is True
    alone = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {"provider_config": {"password": "another-made-up"}},
        format="json",
    )
    assert alone.status_code == 400


def test_a_sendgrid_key_as_stars_is_no_new_one(auth_client):
    created = auth_client.post(
        ALERTS_URL,
        _payload()
        | {
            "provider": "sendgrid",
            "provider_config": {"api_key": "a-made-up-key", "from_email": "a@b.io"},
        },
        format="json",
    )
    alert = AgentccEmailAlert.no_workspace_objects.get(
        id=created.json()["result"]["id"]
    )
    changed = auth_client.patch(
        f"{ALERTS_URL}{alert.id}/",
        {"provider_config": {"api_key": "****", "from_email": "c@d.io"}},
        format="json",
    )
    assert changed.status_code == 200, changed.content
    assert _config(alert) == {"api_key": "a-made-up-key", "from_email": "c@d.io"}
