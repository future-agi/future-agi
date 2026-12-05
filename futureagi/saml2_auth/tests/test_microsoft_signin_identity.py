"""Microsoft sign-in identifies the account by the verified (tid, oid) pair.

The real callback, HTTP client and ID token verifier run against an owned
HTTPS server that serves the token exchange, the signing keys, Graph /me and
Graph /organization. The server only returns synthetic identities and public
test signing keys.
"""

import base64
import ipaddress
import json
import logging
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.cache import cache
from django.urls import reverse
from django.utils.http import urlsafe_base64_decode
from rest_framework.test import APIClient

from accounts.models.auth_token import AuthToken
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.utils import WORK_EMAIL_REQUIRED_MESSAGE
from saml2_auth import microsoft_oauth, views
from saml2_auth.models import MicrosoftIdentityLink

CLIENT_ID = "synthetic-microsoft-client"
CODE = "synthetic-microsoft-code-marker"
ACCESS_TOKEN = "synthetic-microsoft-access-token-marker"
PROFILE = "synthetic-microsoft-profile-marker"
DIRECTORY = "3f2a8c1e-5b7d-4e9a-8c6f-1a2b3c4d5e6f"
OTHER_DIRECTORY = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
PERSONAL = microsoft_oauth.PERSONAL_ACCOUNTS_TENANT_ID
OBJECT_ID = "b5c1e7a2-9d3f-4a6b-8e2c-0f1a2b3c4d5e"
DOMAIN = "contoso.example.test"
OTHER_DOMAIN = "fabrikam.example.test"
EMAIL = f"ms-owner@{DOMAIN}"
NEW_EMAIL = f"ms-new-owner@{DOMAIN}"

GENERIC = b"Unable to process OAuth callback"
REFUSED = views.MICROSOFT_SIGNIN_REFUSED_MESSAGE.encode()


def _issuer(tid):
    return f"https://login.microsoftonline.com/{tid}/v2.0"


def _base64_number(number):
    value = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.fixture(scope="module")
def signing_keys():
    pairs = []
    for kid in ("current", "rotated"):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = key.public_key().public_numbers()
        # Shaped like Microsoft's published keys: no "alg" member.
        public = {
            "kty": "RSA",
            "use": "sig",
            "kid": kid,
            "n": _base64_number(numbers.n),
            "e": _base64_number(numbers.e),
        }
        private = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        pairs.append((private, public))
    return pairs


@pytest.fixture(autouse=True)
def no_analytics():
    """Sign-in and sign-up send product events; keep them off the network."""
    with (
        patch("saml2_auth.views.track_mixpanel_event"),
        patch("accounts.utils.process_post_registration"),
        patch("accounts.utils.track_mixpanel_event"),
        patch("accounts.utils.mixpanel_tracker"),
    ):
        yield


@pytest.fixture
def identity_server(signing_keys, settings, monkeypatch, tmp_path):
    state = {
        "keys": [signing_keys[0][1]],
        "requests": [],
        "token_status": 200,
        "include_id_token": True,
        "profile_status": 200,
        "profile": {"displayName": PROFILE, "mail": EMAIL},
        "organization_status": 200,
        "organization_body": None,
        "domains": [DOMAIN],
    }

    def issue(*, tid=DIRECTORY, claims=None, omit=(), key=0, kid=None):
        now = int(time.time())
        payload = {
            "iss": _issuer(tid),
            "aud": CLIENT_ID,
            "sub": "synthetic-pairwise-subject",
            "tid": tid,
            "oid": OBJECT_ID,
            "email": EMAIL,
            "preferred_username": EMAIL,
            "name": PROFILE,
            "ver": "2.0",
            "iat": now,
            "nbf": now,
            "exp": now + 300,
        }
        payload.update(claims or {})
        for claim in omit:
            payload.pop(claim, None)
        state["id_token"] = jwt.encode(
            payload,
            signing_keys[key][0],
            algorithm="RS256",
            headers={"kid": kid or signing_keys[key][1]["kid"]},
        )
        return state["id_token"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            # Avoid test-server access logs, which are not application logs.
            pass

        def send_json(self, status, data):
            encoded = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            body = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            state["requests"].append(("POST", self.path, dict(self.headers)))
            assert self.path == "/token"
            assert body["code"] == CODE
            assert body["client_id"] == CLIENT_ID
            tokens = {"access_token": ACCESS_TOKEN, "token_type": "Bearer"}
            if state["include_id_token"]:
                tokens["id_token"] = state["id_token"]
            self.send_json(state["token_status"], tokens)

        def do_GET(self):
            path = urlparse(self.path).path
            state["requests"].append(("GET", path, dict(self.headers)))
            if path == "/keys":
                self.send_json(200, {"keys": state["keys"]})
            elif path == "/me":
                self.send_json(state["profile_status"], state["profile"])
            elif path == "/organization":
                assert "verifiedDomains" in self.path
                body = state["organization_body"]
                if body is None:
                    body = {
                        "value": [
                            {"verifiedDomains": [{"name": d} for d in state["domains"]]}
                        ]
                    }
                self.send_json(state["organization_status"], body)
            else:
                self.send_json(404, {})

    tls_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(tls_key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "tls.pem", tmp_path / "tls-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        tls_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"https://127.0.0.1:{server.server_port}"
    settings.MICROSOFT_OAUTH_JWKS_URL = f"{base}/keys"
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert_path))
    monkeypatch.setattr(views, "MICROSOFT_OAUTH_URL", base)
    monkeypatch.setattr(views, "MICROSOFT_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(views, "MICROSOFT_GRAPH_API", base)
    cache.clear()
    issue()
    state["issue"] = issue
    yield state
    server.shutdown()
    server.server_close()
    thread.join()
    cache.clear()


@pytest.fixture
def existing_user(db):
    org = Organization.objects.create(name="Synthetic Microsoft OAuth")
    return User.objects.create_user(
        email=EMAIL,
        name="Synthetic Owner",
        password="synthetic-password",
        organization=org,
    )


def _callback():
    client = APIClient()
    response = client.get(reverse("microsoft-callback"), {"code": CODE})
    return client, response


def _paths(state):
    return [r[:2] for r in state["requests"]]


def _assert_refused(client, response, before, reason):
    assert response.status_code == 302
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["denied"] == ["true"]
    assert urlsafe_base64_decode(query["reason"][0]) == reason
    assert "sso_token" not in query
    assert "_auth_user_id" not in client.session
    assert AuthToken.objects.count() == before


def _assert_signed_in(response, user, before, *, new_user="false"):
    assert response.status_code == 302
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["sso_token"]
    assert query["is_new_user"] == [new_user]
    assert "denied" not in query
    assert AuthToken.objects.filter(user=user, is_active=True).count() == before + 1


def _linked_user(tid=DIRECTORY):
    return MicrosoftIdentityLink.objects.get(tenant_id=tid, object_id=OBJECT_ID).user


@pytest.mark.django_db
@pytest.mark.parametrize("address", [EMAIL, EMAIL.upper()])
def test_other_directory_cannot_claim_an_existing_account_by_email(
    identity_server, existing_user, caplog, address
):
    # Another directory sets this user's address as its own account's email,
    # without xms_edov and without owning the domain.
    identity_server["domains"] = [OTHER_DOMAIN]
    identity_server["issue"](
        tid=OTHER_DIRECTORY,
        claims={"email": address, "preferred_username": f"someone@{OTHER_DOMAIN}"},
    )
    caplog.set_level(logging.DEBUG)
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, REFUSED)
    assert not AuthToken.objects.filter(user=existing_user).exists()
    assert not MicrosoftIdentityLink.objects.exists()
    assert ("GET", "/organization") in _paths(identity_server)
    organization_read = [
        r for r in identity_server["requests"] if r[1] == "/organization"
    ][0]
    assert organization_read[2]["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    for marker in (
        EMAIL,
        EMAIL.upper(),
        CODE,
        ACCESS_TOKEN,
        identity_server["id_token"],
        OTHER_DIRECTORY,
        OBJECT_ID,
    ):
        assert marker not in caplog.text


@pytest.mark.django_db
def test_verified_directory_domain_links_and_signs_in_existing_account(
    identity_server, existing_user
):
    before = AuthToken.objects.filter(user=existing_user).count()
    _, response = _callback()
    _assert_signed_in(response, existing_user, before)
    assert _linked_user() == existing_user
    assert MicrosoftIdentityLink.objects.count() == 1
    # The ID token carries the email and name, so Graph /me is not needed.
    assert _paths(identity_server) == [
        ("POST", "/token"),
        ("GET", "/keys"),
        ("GET", "/organization"),
    ]


@pytest.mark.django_db
def test_verified_domain_match_ignores_case(identity_server, existing_user):
    identity_server["domains"] = [DOMAIN.upper()]
    identity_server["issue"](claims={"email": EMAIL.upper()})
    before = AuthToken.objects.filter(user=existing_user).count()
    _, response = _callback()
    _assert_signed_in(response, existing_user, before)
    assert _linked_user() == existing_user


@pytest.mark.django_db
def test_email_domain_owner_claim_links_and_signs_in(identity_server, existing_user):
    identity_server["domains"] = []
    identity_server["issue"](tid=OTHER_DIRECTORY, claims={"xms_edov": True})
    before = AuthToken.objects.filter(user=existing_user).count()
    _, response = _callback()
    _assert_signed_in(response, existing_user, before)
    assert _linked_user(OTHER_DIRECTORY) == existing_user
    assert ("GET", "/organization") not in _paths(identity_server)


@pytest.mark.django_db
def test_email_domain_owner_claim_does_not_vouch_for_other_addresses(
    identity_server, existing_user
):
    # xms_edov speaks for the email claim only, not preferred_username.
    identity_server["domains"] = []
    identity_server["issue"](
        tid=OTHER_DIRECTORY, claims={"xms_edov": True}, omit=("email",)
    )
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, REFUSED)
    assert not MicrosoftIdentityLink.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("email", ["changed", "absent"])
def test_existing_link_signs_in_whatever_the_email(
    identity_server, existing_user, email
):
    MicrosoftIdentityLink.objects.create(
        user=existing_user, tenant_id=DIRECTORY, object_id=OBJECT_ID
    )
    if email == "changed":
        identity_server["issue"](
            claims={
                "email": f"renamed@{OTHER_DOMAIN}",
                "preferred_username": f"renamed@{OTHER_DOMAIN}",
            }
        )
    else:
        identity_server["issue"](omit=("email", "preferred_username"))
    # Neither Graph read is needed, so their failure must not matter.
    identity_server["profile_status"] = 500
    identity_server["organization_status"] = 500
    before = AuthToken.objects.filter(user=existing_user).count()
    _, response = _callback()
    _assert_signed_in(response, existing_user, before)
    assert _paths(identity_server) == [("POST", "/token"), ("GET", "/keys")]
    assert MicrosoftIdentityLink.objects.count() == 1


@pytest.mark.django_db
def test_existing_link_to_inactive_user_is_refused(identity_server, existing_user):
    MicrosoftIdentityLink.objects.create(
        user=existing_user, tenant_id=DIRECTORY, object_id=OBJECT_ID
    )
    existing_user.is_active = False
    existing_user.save(update_fields=["is_active"])
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)


@pytest.mark.django_db
def test_personal_account_sign_in_address_links_and_signs_in(
    identity_server, existing_user
):
    identity_server["domains"] = []
    identity_server["issue"](tid=PERSONAL)
    before = AuthToken.objects.filter(user=existing_user).count()
    _, response = _callback()
    _assert_signed_in(response, existing_user, before)
    assert _linked_user(PERSONAL) == existing_user
    # Personal accounts have no directory domains to read.
    assert ("GET", "/organization") not in _paths(identity_server)


@pytest.mark.django_db
def test_personal_account_other_address_is_refused(identity_server, existing_user):
    identity_server["issue"](
        tid=PERSONAL, claims={"preferred_username": "someone@outlook.example.test"}
    )
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, REFUSED)
    assert not MicrosoftIdentityLink.objects.exists()


@pytest.mark.django_db
def test_new_account_with_unproven_domain_is_refused(identity_server):
    address = f"ms-new@{OTHER_DOMAIN}"
    identity_server["domains"] = [DOMAIN]
    identity_server["issue"](
        tid=OTHER_DIRECTORY,
        claims={"email": address, "preferred_username": address},
    )
    before, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, REFUSED)
    assert User.objects.count() == users
    assert not User.objects.filter(email__iexact=address).exists()
    assert not MicrosoftIdentityLink.objects.exists()


@pytest.mark.django_db
def test_new_account_with_proven_domain_signs_up_and_links(
    identity_server, monkeypatch
):
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
    identity_server["issue"](
        claims={"email": NEW_EMAIL.upper(), "preferred_username": NEW_EMAIL}
    )
    users = User.objects.count()
    _, response = _callback()
    user = User.objects.get(email=NEW_EMAIL)
    _assert_signed_in(response, user, 0, new_user="true")
    assert User.objects.count() == users + 1
    assert user.name == PROFILE
    assert _linked_user() == user


@pytest.mark.django_db
def test_personal_account_signup_keeps_work_email_rule(identity_server, monkeypatch):
    personal = "ms-personal@gmail.com"
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "false")
    identity_server["issue"](
        tid=PERSONAL, claims={"email": personal, "preferred_username": personal}
    )
    before, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, WORK_EMAIL_REQUIRED_MESSAGE.encode())
    assert User.objects.count() == users
    assert not User.objects.filter(email=personal).exists()
    assert not MicrosoftIdentityLink.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["status-403", "status-500", "malformed"])
def test_directory_domain_read_failure_is_not_proof(
    identity_server, existing_user, failure
):
    if failure == "malformed":
        identity_server["organization_body"] = {"value": "not-a-list"}
    else:
        identity_server["organization_status"] = int(failure.split("-")[1])
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, REFUSED)
    assert not AuthToken.objects.filter(user=existing_user).exists()
    assert not MicrosoftIdentityLink.objects.exists()


INVALID_TOKENS = {
    "signature": {"key": 1, "kid": "current"},
    "audience": {"claims": {"aud": "another-client"}},
    "issuer": {"claims": {"iss": "https://login.example.test/common/v2.0"}},
    "issuer-other-directory": {"claims": {"iss": _issuer(OTHER_DIRECTORY)}},
    "issuer-v1": {"claims": {"iss": f"https://sts.windows.net/{DIRECTORY}/"}},
    "expired": {"claims": {"exp": int(time.time()) - 60}},
    "missing-tid": {"omit": ("tid",)},
    "missing-oid": {"omit": ("oid",)},
    "malformed-tid": {"claims": {"tid": "common", "iss": _issuer("common")}},
}


@pytest.mark.django_db
@pytest.mark.parametrize("invalid", list(INVALID_TOKENS))
def test_invalid_id_token_is_refused(identity_server, existing_user, invalid):
    identity_server["issue"](**INVALID_TOKENS[invalid])
    before, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert User.objects.count() == users
    assert not MicrosoftIdentityLink.objects.exists()
    # Nothing about the account is read before the token verifies.
    assert _paths(identity_server) == [("POST", "/token"), ("GET", "/keys")]


@pytest.mark.django_db
def test_missing_id_token_is_refused(identity_server, existing_user):
    identity_server["include_id_token"] = False
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert not MicrosoftIdentityLink.objects.exists()
    assert _paths(identity_server) == [("POST", "/token")]


@pytest.mark.django_db
@pytest.mark.parametrize("outcome", ["signed-in", "refused", "token-failure"])
def test_callback_keeps_tokens_and_ids_out_of_logs(
    identity_server, existing_user, caplog, outcome
):
    if outcome == "refused":
        identity_server["domains"] = []
    elif outcome == "token-failure":
        identity_server["token_status"] = 400
    caplog.set_level(logging.DEBUG)
    before = AuthToken.objects.count()
    client, response = _callback()
    if outcome == "signed-in":
        assert "sso_token=" in response["Location"]
    else:
        reason = REFUSED if outcome == "refused" else GENERIC
        _assert_refused(client, response, before, reason)
    for marker in (
        CODE,
        ACCESS_TOKEN,
        identity_server["id_token"],
        PROFILE,
        EMAIL,
        DIRECTORY,
        OBJECT_ID,
    ):
        assert marker not in caplog.text


def test_microsoft_production_keys_endpoint(settings):
    # Microsoft's published multi-directory keys, never taken from a token.
    assert settings.MICROSOFT_OAUTH_JWKS_URL == (
        "https://login.microsoftonline.com/common/discovery/v2.0/keys"
    )


@pytest.mark.parametrize("id_token", [None, ""])
def test_verifier_refuses_a_missing_token(id_token):
    with pytest.raises(jwt.InvalidTokenError):
        microsoft_oauth.verify_microsoft_id_token(id_token, CLIENT_ID)
