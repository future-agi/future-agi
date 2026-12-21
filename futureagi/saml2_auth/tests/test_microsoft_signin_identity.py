"""Microsoft sign-in identifies the account by the verified (tid, oid) pair.

The real callback, HTTP client and ID token verifier run against an owned
HTTPS server that serves the token exchange, the signing keys, Graph /me and
Graph /organization. The server only returns synthetic identities and public
test signing keys.
"""

import base64
import hashlib
import hmac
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
from saml2_auth import microsoft_oauth, oauth_state, views
from saml2_auth.models import MicrosoftIdentityLink
from saml2_auth.tests.oauth_helpers import start_oauth_login

CLIENT_ID = "synthetic-microsoft-client"
# Every sign-in in these tests sends this nonce, so tokens can be issued
# before the sign-in starts. test_oauth_callback_state.py uses real ones.
NONCE = "synthetic-microsoft-nonce-marker"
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
SIGN_IN_NAME = f"ms-sign-in@{DOMAIN}"

GENERIC = b"Unable to process OAuth callback"
REFUSED = (
    b"This Microsoft account can't be used to sign in here. "
    b"Sign in another way, or ask your administrator."
)


def _issuer(tid):
    return f"https://login.microsoftonline.com/{tid}/v2.0"


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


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
            "nonce": NONCE,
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
    monkeypatch.setattr(oauth_state, "new_nonce", lambda: NONCE)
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
    # The sign-in starts in the same client, so its cookie and state match.
    client = APIClient()
    query = start_oauth_login(client, "microsoft")
    assert query["nonce"] == NONCE
    response = client.get(
        reverse("microsoft-callback"), {"code": CODE, "state": query["state"]}
    )
    return client, response


def _paths(state):
    return [r[:2] for r in state["requests"]]


def _assert_refused(client, response, before, reason):
    assert response.status_code == 302
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["denied"] == ["true"]
    assert urlsafe_base64_decode(query["reason"][0]) == reason
    assert "sso_code" not in query
    assert "sso_token" not in query
    assert "_auth_user_id" not in client.session
    assert AuthToken.objects.count() == before


def _assert_signed_in(response, user, before, *, new_user="false"):
    assert response.status_code == 302
    parsed = urlparse(response["Location"])
    assert "sso_code" not in parse_qs(parsed.query)
    query = parse_qs(parsed.fragment)
    assert query["sso_code"]
    assert "sso_token" not in query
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
    # Another directory sets this user's address as its own account's email
    # and sign-in name, without xms_edov and without owning the domain.
    identity_server["domains"] = [OTHER_DOMAIN]
    identity_server["issue"](
        tid=OTHER_DIRECTORY,
        claims={"email": address, "preferred_username": address},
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
def test_proven_address_on_accounts_differing_only_by_case_is_refused(
    identity_server, existing_user
):
    # The directory proves the address, but two live accounts hold it in
    # different cases, so neither is picked, linked or signed in.
    User.objects.create_user(
        email=f"MS-Owner@{DOMAIN}",
        name="Synthetic Owner Case",
        password="synthetic-password",
        organization=existing_user.organization,
    )
    before, users = AuthToken.objects.count(), User.objects.count()
    links = MicrosoftIdentityLink.objects.count()
    client, response = _callback()
    _assert_refused(
        client, response, before, views.OAUTH_ACCOUNT_AMBIGUOUS_MESSAGE.encode()
    )
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["reason_code"] == ["account_ambiguous"]
    assert User.objects.count() == users
    assert MicrosoftIdentityLink.objects.count() == links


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


GRAPH_READS = [
    ("POST", "/token"),
    ("GET", "/keys"),
    ("GET", "/me"),
    ("GET", "/organization"),
]


@pytest.mark.django_db
@pytest.mark.parametrize("verified", [True, False])
def test_sign_in_name_unlike_mail_finds_the_existing_account(
    identity_server, existing_user, verified
):
    # A work account with no email claim whose sign-in name is not the mail on
    # its existing account: Graph mail finds the account, and must be proven.
    identity_server["domains"] = [DOMAIN] if verified else []
    identity_server["profile"] = {
        "displayName": PROFILE,
        "mail": EMAIL,
        "userPrincipalName": SIGN_IN_NAME,
    }
    identity_server["issue"](
        claims={"preferred_username": SIGN_IN_NAME}, omit=("email",)
    )
    before = AuthToken.objects.filter(user=existing_user).count()
    total, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    if verified:
        _assert_signed_in(response, existing_user, before)
        assert _linked_user() == existing_user
        assert MicrosoftIdentityLink.objects.count() == 1
    else:
        _assert_refused(client, response, total, REFUSED)
        assert not MicrosoftIdentityLink.objects.exists()
    assert User.objects.count() == users
    assert not User.objects.filter(email__iexact=SIGN_IN_NAME).exists()
    # The sign-in name is proven first, then Graph /me supplies the mail; the
    # directory's domains are read once.
    assert _paths(identity_server) == [
        ("POST", "/token"),
        ("GET", "/keys"),
        ("GET", "/organization"),
        ("GET", "/me"),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("verified", [True, False])
def test_graph_mail_is_used_when_the_token_has_no_address(
    identity_server, existing_user, verified
):
    identity_server["domains"] = [DOMAIN] if verified else [OTHER_DOMAIN]
    identity_server["issue"](omit=("email", "preferred_username"))
    before = AuthToken.objects.filter(user=existing_user).count()
    total, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    if verified:
        _assert_signed_in(response, existing_user, before)
        assert _linked_user() == existing_user
    else:
        _assert_refused(client, response, total, REFUSED)
        assert not AuthToken.objects.filter(user=existing_user).exists()
        assert not MicrosoftIdentityLink.objects.exists()
    assert User.objects.count() == users
    assert _paths(identity_server) == GRAPH_READS


MEMBER_EMAIL = f"ms-member@{OTHER_DOMAIN}"


@pytest.mark.django_db
@pytest.mark.parametrize("account", ["present", "absent"])
def test_unproven_address_account_does_not_change_the_outcome(
    identity_server, request, monkeypatch, account
):
    # Another directory: no email claim, a sign-in name on its own verified
    # domain, and Graph mail on a domain it has not verified. Whether that mail
    # has an account must not change the reads or the outcome.
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
    existing = (
        request.getfixturevalue("existing_user") if account == "present" else None
    )
    identity_server["domains"] = [OTHER_DOMAIN]
    identity_server["profile"] = {"displayName": PROFILE, "mail": EMAIL}
    identity_server["issue"](
        tid=OTHER_DIRECTORY,
        claims={"preferred_username": MEMBER_EMAIL},
        omit=("email",),
    )
    users = User.objects.count()
    _, response = _callback()
    user = User.objects.get(email=MEMBER_EMAIL)
    _assert_signed_in(response, user, 0, new_user="true")
    assert User.objects.count() == users + 1
    assert _linked_user(OTHER_DIRECTORY) == user
    assert MicrosoftIdentityLink.objects.count() == 1
    if existing is not None:
        assert not AuthToken.objects.filter(user=existing).exists()
        assert not MicrosoftIdentityLink.objects.filter(user=existing).exists()
    assert _paths(identity_server) == [
        ("POST", "/token"),
        ("GET", "/keys"),
        ("GET", "/organization"),
        ("GET", "/me"),
    ]


@pytest.mark.django_db
def test_unproven_graph_mail_account_does_not_block_proven_sign_up(
    identity_server, existing_user, monkeypatch
):
    # The token's email is proven by xms_edov and has no account. Graph mail
    # names an existing account on a domain this directory has not verified.
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
    identity_server["domains"] = []
    identity_server["profile"] = {"displayName": PROFILE, "mail": EMAIL}
    identity_server["issue"](
        tid=OTHER_DIRECTORY,
        claims={
            "email": MEMBER_EMAIL,
            "preferred_username": MEMBER_EMAIL,
            "xms_edov": True,
        },
    )
    _, response = _callback()
    user = User.objects.get(email=MEMBER_EMAIL)
    _assert_signed_in(response, user, 0, new_user="true")
    assert _linked_user(OTHER_DIRECTORY) == user
    assert MicrosoftIdentityLink.objects.count() == 1
    assert not AuthToken.objects.filter(user=existing_user).exists()
    assert _paths(identity_server) == GRAPH_READS


@pytest.mark.django_db
def test_proven_candidate_account_is_linked_not_the_unproven_one(
    identity_server, existing_user
):
    # The email claim names one account on a domain this directory has not
    # verified; the sign-in name names another on its verified domain.
    member = User.objects.create_user(
        email=MEMBER_EMAIL,
        name="Synthetic Member",
        password="synthetic-password",
        organization=existing_user.organization,
    )
    identity_server["domains"] = [OTHER_DOMAIN]
    identity_server["issue"](
        tid=OTHER_DIRECTORY,
        claims={"email": EMAIL, "preferred_username": MEMBER_EMAIL},
    )
    before = AuthToken.objects.filter(user=member).count()
    _, response = _callback()
    _assert_signed_in(response, member, before)
    assert _linked_user(OTHER_DIRECTORY) == member
    assert MicrosoftIdentityLink.objects.count() == 1
    assert not AuthToken.objects.filter(user=existing_user).exists()
    assert _paths(identity_server) == [
        ("POST", "/token"),
        ("GET", "/keys"),
        ("GET", "/organization"),
    ]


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
def test_no_address_from_token_or_graph_is_refused(identity_server):
    identity_server["issue"](omit=("email", "preferred_username"))
    identity_server["profile"] = {"displayName": PROFILE}
    before, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert User.objects.count() == users
    assert not MicrosoftIdentityLink.objects.exists()
    assert _paths(identity_server) == [
        ("POST", "/token"),
        ("GET", "/keys"),
        ("GET", "/me"),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("stored", [EMAIL, EMAIL.upper()])
def test_inactive_existing_user_without_link_is_refused(
    identity_server, existing_user, stored
):
    # The domain is proven, but the account is inactive: it is neither signed
    # in nor shadowed by a new account, whatever the stored case.
    existing_user.email = stored
    existing_user.is_active = False
    existing_user.save(update_fields=["email", "is_active"])
    before, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert User.objects.count() == users
    assert not MicrosoftIdentityLink.objects.exists()


@pytest.mark.django_db
def test_inactive_account_on_any_proven_address_refuses_sign_up(
    identity_server, existing_user
):
    # Two proven addresses: the sign-in name has no account, and Graph mail
    # belongs to an inactive account. The sign-in is refused; no new account is
    # made beside the inactive one and nothing is linked.
    existing_user.is_active = False
    existing_user.save(update_fields=["is_active"])
    identity_server["domains"] = [DOMAIN]
    identity_server["profile"] = {
        "displayName": PROFILE,
        "mail": EMAIL,
        "userPrincipalName": SIGN_IN_NAME,
    }
    identity_server["issue"](
        claims={"preferred_username": SIGN_IN_NAME}, omit=("email",)
    )
    before, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert User.objects.count() == users
    assert not User.objects.filter(email__iexact=SIGN_IN_NAME).exists()
    assert not MicrosoftIdentityLink.objects.exists()


@pytest.mark.django_db
def test_link_to_another_user_is_refused(identity_server, existing_user, monkeypatch):
    other = User.objects.create_user(
        email=f"ms-other@{DOMAIN}",
        name="Synthetic Other",
        password="synthetic-password",
        organization=existing_user.organization,
    )
    proven = views._microsoft_domain_proven

    def proven_then_linked_elsewhere(*args):
        result = proven(*args)
        # A concurrent sign-in links this (tid, oid) to another user after the
        # link lookup found none.
        MicrosoftIdentityLink.objects.create(
            user=other, tenant_id=DIRECTORY, object_id=OBJECT_ID
        )
        return result

    monkeypatch.setattr(views, "_microsoft_domain_proven", proven_then_linked_elsewhere)
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert _linked_user() == other
    assert MicrosoftIdentityLink.objects.count() == 1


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
def test_personal_account_other_address_does_not_claim_existing_account(
    identity_server, existing_user, monkeypatch
):
    # The email claim names an existing account but is not the sign-in
    # address, so it is unproven and never matched; the sign-in address is.
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
    sign_in = "someone@outlook.example.test"
    identity_server["issue"](tid=PERSONAL, claims={"preferred_username": sign_in})
    _, response = _callback()
    user = User.objects.get(email=sign_in)
    _assert_signed_in(response, user, 0, new_user="true")
    assert _linked_user(PERSONAL) == user
    assert not AuthToken.objects.filter(user=existing_user).exists()
    assert not MicrosoftIdentityLink.objects.filter(user=existing_user).exists()


@pytest.mark.django_db
def test_new_account_with_unproven_domain_is_refused(identity_server):
    address = f"ms-new@{OTHER_DOMAIN}"
    identity_server["domains"] = [DOMAIN]
    # Every candidate, Graph mail included, is on the unverified domain.
    identity_server["profile"] = {"displayName": PROFILE, "mail": address}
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
    assert parse_qs(urlparse(response["Location"]).query)["reason_code"] == [
        "work_email_required"
    ]
    assert User.objects.count() == users
    assert not User.objects.filter(email=personal).exists()
    assert not MicrosoftIdentityLink.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "failure", ["status-403", "status-500", "malformed", "domain-absent"]
)
def test_directory_domain_read_failure_is_not_proof(
    identity_server, existing_user, failure
):
    # A failed read proves nothing but may be transient, so it gets the generic
    # error. Only a read that lacks the domain gets the refusal.
    if failure == "malformed":
        identity_server["organization_body"] = {"value": "not-a-list"}
    elif failure == "domain-absent":
        identity_server["domains"] = [OTHER_DOMAIN]
    else:
        identity_server["organization_status"] = int(failure.split("-")[1])
    before = AuthToken.objects.count()
    client, response = _callback()
    reason = REFUSED if failure == "domain-absent" else GENERIC
    _assert_refused(client, response, before, reason)
    assert not AuthToken.objects.filter(user=existing_user).exists()
    assert not MicrosoftIdentityLink.objects.exists()


INVALID_TOKENS = {
    "signature": {"key": 1, "kid": "current"},
    "audience": {"claims": {"aud": "another-client"}},
    "issuer": {"claims": {"iss": "https://login.example.test/common/v2.0"}},
    "issuer-other-directory": {"claims": {"iss": _issuer(OTHER_DIRECTORY)}},
    "issuer-v1": {"claims": {"iss": f"https://sts.windows.net/{DIRECTORY}/"}},
    "expired": {"claims": {"exp": int(time.time()) - 60}},
    # Pins the verifier's required exp claim.
    "missing-exp": {"omit": ("exp",)},
    "missing-tid": {"omit": ("tid",)},
    "missing-oid": {"omit": ("oid",)},
    "malformed-tid": {"claims": {"tid": "common", "iss": _issuer("common")}},
    # Pins the nonce check: the token must carry this sign-in's nonce.
    "wrong-nonce": {"claims": {"nonce": "synthetic-other-nonce"}},
    "missing-nonce": {"omit": ("nonce",)},
    "non-string-nonce": {"claims": {"nonce": 12345}},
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
def test_id_token_not_yet_valid_is_refused(identity_server, existing_user):
    # Pins the nbf check: beyond the clock-skew leeway, a future nbf fails.
    identity_server["issue"](claims={"nbf": int(time.time()) + 120})
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert not MicrosoftIdentityLink.objects.exists()
    assert _paths(identity_server) == [("POST", "/token"), ("GET", "/keys")]


def _other_algorithm_token(public, payload, algorithm):
    """Build a token by hand whose header names ``algorithm`` and kid
    "current", so no JWT library decides what may be produced."""
    if algorithm == "HS256":
        # HMAC keyed with the published key's modulus bytes.
        modulus = public["n"]
        secret = base64.urlsafe_b64decode(modulus + "=" * (-len(modulus) % 4))

        def sign(data):
            return hmac.new(secret, data, hashlib.sha256).digest()

    else:

        def sign(_data):
            return b""

    header = {"alg": algorithm, "typ": "JWT", "kid": "current"}
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode())
        for part in (header, payload)
    )
    return signing_input + "." + _b64url(sign(signing_input.encode()))


OTHER_ALGORITHMS = ["none", "HS256"]


@pytest.mark.django_db
@pytest.mark.parametrize("algorithm", OTHER_ALGORITHMS)
def test_other_signing_algorithms_are_refused(
    identity_server, signing_keys, existing_user, algorithm
):
    # Pins the verifier's header check: only RS256 gets as far as a key fetch.
    payload = jwt.decode(
        identity_server["id_token"], options={"verify_signature": False}
    )
    identity_server["id_token"] = _other_algorithm_token(
        signing_keys[0][1], payload, algorithm
    )
    before, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert User.objects.count() == users
    assert not MicrosoftIdentityLink.objects.exists()
    # The header is refused before any signing key is fetched.
    assert _paths(identity_server) == [("POST", "/token")]


@pytest.mark.parametrize("algorithm", OTHER_ALGORITHMS)
def test_decode_accepts_only_rs256_whatever_the_header_says(signing_keys, algorithm):
    # Pins _decode_claims' RS256-only algorithms and RS256 key, past the header.
    now = int(time.time())
    payload = {
        "iss": _issuer(DIRECTORY),
        "aud": CLIENT_ID,
        "sub": "synthetic-pairwise-subject",
        "tid": DIRECTORY,
        "oid": OBJECT_ID,
        "iat": now,
        "exp": now + 300,
    }
    public = signing_keys[0][1]
    token = _other_algorithm_token(public, payload, algorithm)
    with pytest.raises(jwt.InvalidTokenError):
        microsoft_oauth._decode_claims(token, public, CLIENT_ID)


@pytest.mark.django_db
def test_rotated_signing_key_refreshes_cached_keys_once(
    identity_server, signing_keys, existing_user
):
    # Pins the one refetch on an unknown kid when the cached keys are warm.
    _, response = _callback()
    assert (
        "sso_code=" in response["Location"] and "sso_token=" not in response["Location"]
    )
    identity_server["keys"] = [signing_keys[0][1], signing_keys[1][1]]
    identity_server["issue"](key=1, kid="rotated")
    identity_server["requests"].clear()
    before = AuthToken.objects.filter(user=existing_user).count()
    _, response = _callback()
    _assert_signed_in(response, existing_user, before)
    assert _paths(identity_server) == [("POST", "/token"), ("GET", "/keys")]


@pytest.mark.django_db
def test_signing_keys_are_cached_between_sign_ins(identity_server, existing_user):
    # Pins the signing-key cache: a known kid needs no second key fetch.
    _, response = _callback()
    assert (
        "sso_code=" in response["Location"] and "sso_token=" not in response["Location"]
    )
    identity_server["issue"]()
    identity_server["requests"].clear()
    before = AuthToken.objects.filter(user=existing_user).count()
    _, response = _callback()
    _assert_signed_in(response, existing_user, before)
    assert _paths(identity_server) == [("POST", "/token")]


@pytest.mark.django_db
@pytest.mark.parametrize("cache_state", ["warm", "cold"])
def test_unknown_signing_key_is_refused_after_one_key_fetch(
    identity_server, existing_user, cache_state
):
    # Pins one /keys fetch for a kid that stays unknown: a warm cache refetches
    # once, and a cold cache fetches once and does not fetch again.
    if cache_state == "warm":
        microsoft_oauth.verify_microsoft_id_token(
            identity_server["id_token"], CLIENT_ID, expected_nonce=NONCE
        )
    else:
        cache.clear()
    identity_server["issue"](kid="unknown")
    identity_server["requests"].clear()
    before, users = AuthToken.objects.count(), User.objects.count()
    client, response = _callback()
    _assert_refused(client, response, before, GENERIC)
    assert User.objects.count() == users
    assert not MicrosoftIdentityLink.objects.exists()
    assert _paths(identity_server) == [("POST", "/token"), ("GET", "/keys")]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "outcome", ["signed-in", "refused", "token-failure", "profile-failure"]
)
def test_callback_keeps_tokens_and_ids_out_of_logs(
    identity_server, existing_user, caplog, outcome
):
    if outcome == "refused":
        identity_server["domains"] = []
    elif outcome == "token-failure":
        identity_server["token_status"] = 400
    elif outcome == "profile-failure":
        # The token has no address, so Graph /me is needed.
        identity_server["issue"](omit=("email", "preferred_username"))
        identity_server["profile_status"] = 500
    caplog.set_level(logging.DEBUG)
    before = AuthToken.objects.count()
    client, response = _callback()
    if outcome == "signed-in":
        assert (
            "sso_code=" in response["Location"]
            and "sso_token=" not in response["Location"]
        )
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


@pytest.fixture
def preserve_root_logging():
    # The shared capture helper restores named loggers. These DEBUG cases also
    # restore pytest's root handlers, so later tests and shutdown never write to
    # a production handler whose captured output stream has already closed.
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


LOGGED_EVENT = {
    "signed-in": "oauth_identity_linked",
    "refused": "oauth_signin_refused",
    "profile-failure": "oauth_profile_exchange_failed",
}


@pytest.mark.django_db
@pytest.mark.parametrize("outcome", list(LOGGED_EVENT))
def test_production_callback_logging_redacts_query_and_signed_claims(
    identity_server,
    existing_user,
    settings,
    monkeypatch,
    tmp_path,
    outcome,
    preserve_root_logging,
):
    from saml2_auth.tests.log_capture import capture_security_logging
    from tfc.settings import settings as production

    # Execute the production middleware and both real structured handlers, not
    # the reduced pytest middleware or a structlog.testing processor.
    settings.MIDDLEWARE = production.MIDDLEWARE
    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    if outcome == "refused":
        identity_server["domains"] = []
    elif outcome == "profile-failure":
        # The token has no address, so Graph /me is needed.
        identity_server["issue"](omit=("email", "preferred_username"))
        identity_server["profile_status"] = 500
    callback = reverse("microsoft-callback")
    client = APIClient()
    # Started before the capture, so only the callback's request is logged.
    state = start_oauth_login(client, "microsoft")["state"]
    before = AuthToken.objects.count()
    with capture_security_logging() as logs:
        response = client.get(
            callback,
            {
                "code": CODE,
                "state": state,
                "id_token": identity_server["id_token"],
                "access_token": ACCESS_TOKEN,
                "customToken": "synthetic-custom-token-marker",
                "TOKEN_value": "synthetic-uppercase-token-marker",
            },
        )
        console = logs.rendered
        file_log = (tmp_path / "logs" / "wsgi.log").read_text()
    if outcome == "signed-in":
        assert response.status_code == 302
        assert (
            "sso_code=" in response["Location"]
            and "sso_token=" not in response["Location"]
        )
        assert AuthToken.objects.filter(user=existing_user).count() == before + 1
    else:
        reason = REFUSED if outcome == "refused" else GENERIC
        _assert_refused(client, response, before, reason)
    for rendered in (console, file_log):
        events = [json.loads(line) for line in rendered.splitlines() if line.strip()]
        started = [e for e in events if e.get("event") == "request_started"]
        assert len(started) == 1
        assert started[0]["request"] == f"GET {callback}"
        assert any(e.get("event") == "request_finished" for e in events)
        assert any(e.get("event") == "oauth_callback_received" for e in events)
        assert any(e.get("event") == "oauth_identity_decoded" for e in events)
        assert any(e.get("event") == LOGGED_EVENT[outcome] for e in events)
        if outcome == "profile-failure":
            assert any(
                e.get("event") == "oauth_callback_failed"
                and e.get("error_class") == "MicrosoftGraphUnavailable"
                for e in events
            )
        for marker in (
            CODE,
            ACCESS_TOKEN,
            identity_server["id_token"],
            PROFILE,
            EMAIL,
            DIRECTORY,
            OBJECT_ID,
            "synthetic-custom-token-marker",
            "synthetic-uppercase-token-marker",
            state,
            NONCE,
        ):
            assert marker not in rendered


def test_microsoft_production_keys_endpoint(settings):
    # Microsoft's published multi-directory keys, never taken from a token.
    assert settings.MICROSOFT_OAUTH_JWKS_URL == (
        "https://login.microsoftonline.com/common/discovery/v2.0/keys"
    )


@pytest.mark.parametrize("id_token", [None, ""])
def test_verifier_refuses_a_missing_token(id_token):
    with pytest.raises(jwt.InvalidTokenError):
        microsoft_oauth.verify_microsoft_id_token(
            id_token, CLIENT_ID, expected_nonce=NONCE
        )
