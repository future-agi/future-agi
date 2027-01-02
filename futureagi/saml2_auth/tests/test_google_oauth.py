"""Google's real callback and verifier, with an owned HTTP identity boundary.

No token decoder, HTTP client, key lookup, or identity resolution is mocked.
The server only returns synthetic identities and public test signing keys.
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
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.core.cache import cache
from django.urls import reverse
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework.test import APIClient

from accounts.models.auth_token import OAUTH_GOOGLE_ORIGIN, AuthToken
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.utils import WORK_EMAIL_REQUIRED_MESSAGE
from saml2_auth import google_oauth, views
from saml2_auth.tests.oauth_helpers import start_oauth_login

CLIENT_ID = "synthetic-google-client"
CODE = "synthetic-authorization-code-marker"
ACCESS_TOKEN = "synthetic-access-token-marker"
PROFILE = "synthetic-userinfo-marker"
EMAIL = "google-oauth@example.test"
CLAIM_MARKER = "synthetic-signed-subject-marker"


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
        public = {
            "kty": "RSA",
            "use": "sig",
            "alg": "RS256",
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


@pytest.fixture
def identity_server(signing_keys, settings, monkeypatch, tmp_path):
    state = {
        "keys": [signing_keys[0][1]],
        "requests": [],
        "status": 200,
        "profile_status": 200,
        # Raw userinfo body (bytes); None serves the default profile.
        "profile_body": None,
        "github_emails_status": 200,
        "github_emails": None,
        "jwks_status": 200,
        "provider": "google",
        "exchange_access_token": True,
        "email": EMAIL,
        # OAuth error code in the token response; off unless a test sets it.
        "token_error": None,
    }

    def signed_claims(*, claims=None, name=True, omit=()):
        payload = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "sub": CLAIM_MARKER,
            "email": EMAIL,
            "email_verified": True,
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
            "at_hash": base64.urlsafe_b64encode(
                hashlib.sha256(ACCESS_TOKEN.encode()).digest()[:16]
            )
            .rstrip(b"=")
            .decode(),
        }
        if name:
            payload["name"] = PROFILE
        payload.update(claims or {})
        for claim in omit:
            payload.pop(claim, None)
        return payload

    def issue(*, claims=None, key=0, kid=None, name=True, omit=()):
        payload = signed_claims(claims=claims, name=name, omit=omit)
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

        def send_raw(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers["Content-Type"] == "application/json":
                body = json.loads(raw)
            else:
                body = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            state["requests"].append(("POST", self.path, body))
            assert self.path in ("/token", "/access_token")
            assert body["code"] == CODE
            assert body["client_id"] == CLIENT_ID
            tokens = {"id_token": state["id_token"], "error_description": PROFILE}
            if state["exchange_access_token"]:
                tokens["access_token"] = ACCESS_TOKEN
            if state["token_error"]:
                tokens["error"] = state["token_error"]
            self.send_json(state["status"], tokens)

        def do_GET(self):
            state["requests"].append(("GET", self.path, dict(self.headers)))
            if self.path == "/certs":
                self.send_json(state["jwks_status"], {"keys": state["keys"]})
            elif (
                urlparse(self.path).path == "/userinfo"
                and state["profile_body"] is not None
            ):
                self.send_raw(state["profile_status"], state["profile_body"])
            elif urlparse(self.path).path in ("/userinfo", "/user", "/me"):
                import zlib

                self.send_json(
                    state["profile_status"],
                    {
                        "id": state.get(
                            "github_id", zlib.crc32(str(state["email"]).encode()) + 1
                        ),
                        "name": PROFILE,
                        "displayName": PROFILE,
                        "email": state["email"],
                        "mail": state["email"],
                    },
                )
            elif urlparse(self.path).path == "/user/emails":
                emails_payload = state["github_emails"]
                if emails_payload is None:
                    emails_payload = [
                        {
                            "email": state["email"],
                            "primary": True,
                            "verified": True,
                        }
                    ]
                self.send_json(state["github_emails_status"], emails_payload)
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
    settings.GOOGLE_OAUTH_JWKS_URL = f"{base}/certs"
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert_path))
    monkeypatch.setattr(views, "AUTH0_DOMAIN", f"127.0.0.1:{server.server_port}")
    monkeypatch.setattr(views, "AUTH0_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(views, "GOOGLE_USERINFO_API", f"{base}/userinfo")
    for provider in ("GITHUB", "MICROSOFT"):
        monkeypatch.setattr(views, f"{provider}_OAUTH_URL", base)
        monkeypatch.setattr(views, f"{provider}_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(views, "GITHUB_API_ENDPOINT", base)
    monkeypatch.setattr(views, "MICROSOFT_GRAPH_API", base)
    cache.clear()
    issue()
    state["issue"] = issue
    state["signed_claims"] = signed_claims
    yield state
    server.shutdown()
    server.server_close()
    thread.join()
    cache.clear()


@pytest.fixture
def google_user(db):
    org = Organization.objects.create(name="Synthetic Google OAuth")
    return User.objects.create_user(
        email=EMAIL,
        name=PROFILE,
        password="synthetic-password",
        organization=org,
    )


def _callback():
    # The sign-in starts in the same client, so its cookie and state match.
    client = APIClient()
    state = start_oauth_login(client, "google")["state"]
    response = client.get(reverse("auth0_callback"), {"code": CODE, "state": state})
    return client, response


def _assert_denied(client, response, before):
    assert response.status_code == 302
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["denied"] == ["true"]
    assert (
        urlsafe_base64_decode(query["reason"][0]) == b"Unable to process OAuth callback"
    )
    assert "sso_code" not in query
    assert "sso_token" not in query
    assert "_auth_user_id" not in client.session
    assert AuthToken.objects.count() == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "issuer", ["accounts.google.com", "https://accounts.google.com"]
)
def test_google_callback_signs_in_with_google_issuer(
    identity_server, google_user, issuer
):
    identity_server["issue"](claims={"iss": issuer})
    before = AuthToken.objects.filter(user=google_user).count()
    _, response = _callback()
    parsed = urlparse(response["Location"])
    assert "sso_code" not in parse_qs(parsed.query)
    query = parse_qs(parsed.fragment)
    assert response.status_code == 302
    assert query["sso_code"]
    assert "sso_token" not in query
    assert query["is_new_user"] == ["false"]
    assert (
        AuthToken.objects.filter(
            user=google_user, is_active=True, auth_origin=OAUTH_GOOGLE_ORIGIN
        ).count()
        == before + 1
    )
    assert [r[:2] for r in identity_server["requests"]] == [
        ("POST", "/token"),
        ("GET", "/certs"),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("invalid", ["signature", "issuer", "audience", "expired"])
def test_google_callback_refuses_invalid_identity(
    identity_server, google_user, invalid
):
    kwargs = {
        "signature": {"key": 1, "kid": "current"},
        "issuer": {"claims": {"iss": "https://other.example.test"}},
        "audience": {"claims": {"aud": "another-client"}},
        "expired": {"claims": {"exp": int(time.time()) - 60}},
    }[invalid]
    identity_server["issue"](**kwargs)
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert [r[:2] for r in identity_server["requests"]] == [
        ("POST", "/token"),
        ("GET", "/certs"),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("exchange_status", [200, 400])
def test_google_callback_keeps_secrets_out_of_logs(
    identity_server, google_user, caplog, exchange_status
):
    identity_server["issue"](name=False)
    identity_server["status"] = exchange_status
    caplog.set_level(logging.DEBUG)
    before = AuthToken.objects.count()
    client, response = _callback()
    if exchange_status == 200:
        assert (
            "sso_code=" in response["Location"]
            and "sso_token=" not in response["Location"]
        )
        request = identity_server["requests"][-1]
        assert request[1] == "/userinfo?alt=json"
        assert request[2]["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    else:
        _assert_denied(client, response, before)
    for marker in (
        CODE,
        ACCESS_TOKEN,
        identity_server["id_token"],
        PROFILE,
        CLAIM_MARKER,
    ):
        assert marker not in caplog.text


@pytest.mark.django_db
def test_google_keys_are_cached_and_refetched_on_rotation(
    identity_server, signing_keys, google_user
):
    for _ in range(2):
        _, response = _callback()
        assert (
            "sso_code=" in response["Location"]
            and "sso_token=" not in response["Location"]
        )
    assert sum(r[1] == "/certs" for r in identity_server["requests"]) == 1
    identity_server["keys"] = [signing_keys[1][1]]
    identity_server["issue"](key=1)
    _, response = _callback()
    assert (
        "sso_code=" in response["Location"] and "sso_token=" not in response["Location"]
    )
    assert sum(r[1] == "/certs" for r in identity_server["requests"]) == 2


@pytest.mark.django_db
def test_google_unknown_key_refetches_once_then_denies(identity_server, google_user):
    _, response = _callback()
    assert (
        "sso_code=" in response["Location"] and "sso_token=" not in response["Location"]
    )
    identity_server["issue"](key=1)
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert sum(r[1] == "/certs" for r in identity_server["requests"]) == 2


def test_google_production_keys_endpoint(settings):
    # Google's published endpoint, not derived from AUTH0_DOMAIN or an issuer.
    assert (
        settings.GOOGLE_OAUTH_JWKS_URL == "https://www.googleapis.com/oauth2/v3/certs"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("claim", ["exp", "aud", "iss", "sub"])
def test_google_callback_requires_identity_claims(identity_server, google_user, claim):
    identity_server["issue"](omit=(claim,))
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)


UNVERIFIED_EMAIL = {
    "false": {"claims": {"email_verified": False}},
    "false-string": {"claims": {"email_verified": "false"}},
    "missing": {"omit": ("email_verified",)},
}


@pytest.mark.django_db
@pytest.mark.parametrize("case", list(UNVERIFIED_EMAIL))
def test_google_callback_requires_verified_email_for_existing_user(
    identity_server, google_user, case
):
    identity_server["issue"](**UNVERIFIED_EMAIL[case])
    before = AuthToken.objects.count()
    users = User.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert not AuthToken.objects.filter(user=google_user).exists()
    assert User.objects.count() == users


@pytest.mark.django_db
@pytest.mark.parametrize("case", list(UNVERIFIED_EMAIL))
def test_google_callback_requires_verified_email_for_new_user(identity_server, case):
    options = UNVERIFIED_EMAIL[case]
    claims = {**options.get("claims", {}), "email": "google-new@example.test"}
    identity_server["issue"](claims=claims, omit=options.get("omit", ()))
    before = AuthToken.objects.count()
    users = User.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert User.objects.count() == users
    assert not User.objects.filter(email="google-new@example.test").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("status", [400, 503])
def test_google_key_service_failure_is_closed(identity_server, google_user, status):
    identity_server["jwks_status"] = status
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert sum(r[1] == "/certs" for r in identity_server["requests"]) == 1


@pytest.mark.django_db
def test_google_unknown_key_cold_cache_fetches_once(identity_server, google_user):
    identity_server["issue"](key=1)
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert sum(r[1] == "/certs" for r in identity_server["requests"]) == 1


@pytest.mark.django_db
def test_google_retains_access_token_hash_validation(identity_server, google_user):
    identity_server["issue"](claims={"at_hash": "wrong-access-token-hash"})
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)


@pytest.mark.django_db
# Microsoft's callback verifies its own ID token; its cases live in
# test_microsoft_signin_identity.py.
@pytest.mark.parametrize("provider", ["google", "github"])
def test_personal_email_signup_redirects_with_work_email_message(
    identity_server, monkeypatch, provider
):
    personal = "google-oauth-personal@gmail.com"
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "false")
    identity_server["email"] = personal
    identity_server["issue"](claims={"email": personal})
    callback = "auth0_callback" if provider == "google" else f"{provider}-callback"
    before, users = AuthToken.objects.count(), User.objects.count()
    client = APIClient()
    state = start_oauth_login(client, provider)["state"]
    response = client.get(reverse(callback), {"code": CODE, "state": state})
    assert response.status_code == 302
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["denied"] == ["true"]
    reason = urlsafe_base64_decode(query["reason"][0])
    assert reason == WORK_EMAIL_REQUIRED_MESSAGE.encode()
    assert query["reason_code"] == ["work_email_required"]
    assert "sso_code" not in query
    assert "sso_token" not in query
    assert AuthToken.objects.count() == before
    assert User.objects.count() == users
    assert not User.objects.filter(email=personal).exists()


@pytest.mark.django_db
def test_google_login_includes_select_account_prompt_when_requested(identity_server):
    client = APIClient()

    default_query = start_oauth_login(client, "google")
    assert "prompt" not in default_query

    chooser_query = start_oauth_login(client, "google", select_account="1")
    assert chooser_query["prompt"] == "select_account"

    github_query = start_oauth_login(client, "github", select_account="1")
    assert "prompt" not in github_query


def _assert_signed_in(response, user, before):
    assert response.status_code == 302
    parsed = urlparse(response["Location"])
    assert "sso_code" not in parse_qs(parsed.query)
    query = parse_qs(parsed.fragment)
    assert query["sso_code"]
    assert "sso_token" not in query
    assert "denied" not in query
    assert AuthToken.objects.filter(user=user, is_active=True).count() == before + 1


@pytest.mark.django_db
@pytest.mark.parametrize("access_token_returned", [True, False])
def test_google_callback_accepts_token_without_access_token_hash(
    identity_server, google_user, access_token_returned
):
    identity_server["exchange_access_token"] = access_token_returned
    identity_server["issue"](omit=("at_hash",))
    before = AuthToken.objects.filter(user=google_user).count()
    _, response = _callback()
    _assert_signed_in(response, google_user, before)


@pytest.mark.django_db
def test_google_callback_requires_access_token_for_access_token_hash(
    identity_server, google_user
):
    # The ID token carries at_hash, but the token exchange returns no access
    # token to compare it with.
    identity_server["exchange_access_token"] = False
    identity_server["issue"]()
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)


@pytest.mark.django_db
@pytest.mark.parametrize("at_hash", ["", "wrong-\u00e9", 12345, None, ["list"]])
def test_google_callback_refuses_malformed_access_token_hash(
    identity_server, google_user, at_hash
):
    identity_server["issue"](claims={"at_hash": at_hash})
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)


@pytest.mark.django_db
def test_google_callback_accepts_issued_at_within_clock_skew(
    identity_server, google_user
):
    identity_server["issue"](claims={"iat": int(time.time()) + 5})
    before = AuthToken.objects.filter(user=google_user).count()
    _, response = _callback()
    _assert_signed_in(response, google_user, before)


@pytest.mark.django_db
def test_google_callback_refuses_issued_at_beyond_clock_skew(
    identity_server, google_user
):
    identity_server["issue"](claims={"iat": int(time.time()) + 120})
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)


def _compact_token(header, payload, sign):
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode())
        for part in (header, payload)
    )
    return signing_input + "." + _b64url(sign(signing_input.encode()))


def _other_algorithm_token(private_pem, payload, algorithm):
    """Build a token by hand whose header names ``algorithm`` and kid
    "current", so no JWT library decides what may be produced."""
    private = serialization.load_pem_private_key(private_pem, password=None)
    if algorithm == "HS256":
        # HMAC keyed with the published RSA public key, as SubjectPublicKeyInfo
        # PEM.
        secret = private.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

        def sign(data):
            return hmac.new(secret, data, hashlib.sha256).digest()

    elif algorithm == "none":

        def sign(_data):
            return b""

    else:

        def sign(data):
            return private.sign(data, padding.PKCS1v15(), hashes.SHA512())

    header = {"alg": algorithm, "typ": "JWT", "kid": "current"}
    return _compact_token(header, payload, sign)


OTHER_ALGORITHMS = ["HS256", "none", "RS512"]


@pytest.mark.django_db
@pytest.mark.parametrize("algorithm", OTHER_ALGORITHMS)
def test_google_callback_refuses_other_signing_algorithms(
    identity_server, signing_keys, google_user, algorithm
):
    identity_server["id_token"] = _other_algorithm_token(
        signing_keys[0][0], identity_server["signed_claims"](), algorithm
    )
    before = AuthToken.objects.count()
    users = User.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert User.objects.count() == users


def _unit_claims():
    now = int(time.time())
    return {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": CLAIM_MARKER,
        "iat": now,
        "exp": now + 300,
    }


@pytest.mark.parametrize("algorithm", OTHER_ALGORITHMS)
def test_google_decode_accepts_only_rs256_whatever_the_header_says(
    signing_keys, algorithm
):
    # The decode step alone, without the callback's header pre-check: the
    # algorithm comes from the verifier, never from the token.
    private, public = signing_keys[0]
    token = _other_algorithm_token(private, _unit_claims(), algorithm)
    with pytest.raises(jwt.InvalidTokenError):
        google_oauth._decode_claims(token, public, CLIENT_ID)


def test_google_decode_verifies_rs256_with_the_published_key(signing_keys):
    private, public = signing_keys[0]
    claims = _unit_claims()
    token = jwt.encode(claims, private, algorithm="RS256", headers={"kid": "current"})
    assert google_oauth._decode_claims(token, public, CLIENT_ID) == claims
    with pytest.raises(jwt.InvalidTokenError):
        google_oauth._decode_claims(token, signing_keys[1][1], CLIENT_ID)


@pytest.mark.parametrize(
    "key",
    [
        {"kty": "RSA", "kid": "current"},
        {"kty": "oct", "kid": "current", "k": "c3ludGhldGlj"},
    ],
    ids=["rsa-without-modulus", "symmetric"],
)
def test_google_decode_refuses_unusable_signing_key(signing_keys, key):
    private, _ = signing_keys[0]
    token = jwt.encode(
        _unit_claims(), private, algorithm="RS256", headers={"kid": "current"}
    )
    with pytest.raises(jwt.InvalidTokenError):
        google_oauth._decode_claims(token, key, CLIENT_ID)


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["github"])
@pytest.mark.parametrize("failure", [None, "token", "profile"])
def test_other_oauth_callbacks_do_not_log_secrets(
    identity_server,
    google_user,
    caplog,
    provider,
    failure,
):
    identity_server["status"] = 400 if failure == "token" else 200
    identity_server["profile_status"] = 400 if failure == "profile" else 200
    caplog.set_level(logging.DEBUG)
    client = APIClient()
    state = start_oauth_login(client, provider)["state"]
    before = AuthToken.objects.count()
    response = client.get(
        reverse(f"{provider}-callback"), {"code": CODE, "state": state}
    )
    if failure:
        _assert_denied(client, response, before)
    else:
        assert (
            "sso_code=" in response["Location"]
            and "sso_token=" not in response["Location"]
        )
        assert AuthToken.objects.filter(user=google_user).count() == before + 1
    for marker in (
        CODE,
        ACCESS_TOKEN,
        identity_server["id_token"],
        PROFILE,
        CLAIM_MARKER,
    ):
        assert marker not in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize("valid", [True, False])
def test_google_marketplace_callback_preserves_organization(
    identity_server,
    monkeypatch,
    valid,
):
    from accounts import gcp_marketplace_utils as marketplace
    from accounts.models.gcp_marketplace import GCPMarketplaceAccount
    from accounts.models.organization_membership import OrganizationMembership

    org = Organization.objects.create(name="Synthetic Marketplace")
    account = GCPMarketplaceAccount.objects.create(
        procurement_account_id="synthetic-procurement-account",
        organization=org,
    )
    token = marketplace._mint_onboarding_token(account)
    # Only ancillary procurement and post-registration jobs are replaced. The
    # sign-in start, callback, HTTP token exchange, JWT verifier, state check
    # and signup run.
    monkeypatch.setattr(
        marketplace.gcp_procurement, "get_account", lambda _: {"approvals": []}
    )
    monkeypatch.setattr(marketplace, "process_post_registration", lambda *_: None)
    if not valid:
        identity_server["issue"](key=1, kid="current")
    client = APIClient()
    query = start_oauth_login(client, "google", onboarding_token=token)
    # The onboarding token stays on the server; only the random state travels.
    assert token not in json.dumps(query)
    before = AuthToken.objects.count()
    response = client.get(
        reverse("auth0_callback"),
        {
            "code": CODE,
            "state": query["state"],
        },
    )
    if valid:
        parsed = urlparse(response["Location"])
        assert "sso_code" not in parse_qs(parsed.query)
        query = parse_qs(parsed.fragment)
        assert query["sso_code"]
        assert "sso_token" not in query
        assert query["is_new_user"] == ["true"]
        user = User.objects.get(email=EMAIL)
        assert user.organization_id == org.id
        assert Organization.objects.count() == 1
        assert OrganizationMembership.objects.filter(
            user=user,
            organization=org,
            is_active=True,
        ).exists()
        assert AuthToken.objects.filter(user=user).count() == before + 1
        account.refresh_from_db()
        assert account.approved_at is not None
    else:
        _assert_denied(client, response, before)
        # The onboarding can still finish, so the buyer goes back to it.
        query = _onboarding_redirect(response, token)
        assert query["reason_code"] == ["oauth_callback_failed"]
        assert not User.objects.filter(email=EMAIL).exists()
        account.refresh_from_db()
        assert account.approved_at is None
        assert marketplace.read_onboarding_token(token)["organization_id"] == str(
            org.id
        )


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


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["google", "github"])
@pytest.mark.parametrize("valid", [True, False])
def test_production_callback_logging_redacts_query_and_signed_claims(
    identity_server,
    google_user,
    settings,
    monkeypatch,
    tmp_path,
    provider,
    valid,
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
    identity_server["issue"](name=True)
    identity_server["status"] = 200 if valid else 400
    callback = "auth0_callback" if provider == "google" else f"{provider}-callback"
    client = APIClient()
    # Started before the capture, so only the callback's request is logged.
    state = start_oauth_login(client, provider)["state"]
    before = AuthToken.objects.count()
    with capture_security_logging() as logs:
        response = client.get(
            reverse(callback),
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
    if valid:
        assert response.status_code == 302
        assert (
            "sso_code=" in response["Location"]
            and "sso_token=" not in response["Location"]
        )
        assert AuthToken.objects.filter(user=google_user).count() == before + 1
    else:
        _assert_denied(client, response, before)
    for rendered in (console, file_log):
        events = [json.loads(line) for line in rendered.splitlines() if line.strip()]
        requests = [e for e in events if e.get("event") == "request_started"]
        assert len(requests) == 1
        assert requests[0]["request"] == f"GET {reverse(callback)}"
        assert any(e.get("event") == "request_finished" for e in events)
        assert any(e.get("event") == "oauth_callback_received" for e in events)
        if valid and provider == "google":
            assert any(e.get("event") == "oauth_identity_decoded" for e in events)
        for marker in (
            CODE,
            ACCESS_TOKEN,
            identity_server["id_token"],
            PROFILE,
            CLAIM_MARKER,
            "synthetic-custom-token-marker",
            "synthetic-uppercase-token-marker",
            state,
        ):
            assert marker not in rendered


def test_request_logging_preserves_non_sso_queries_and_callback_input():
    from django.test import RequestFactory

    from tfc.logging.middleware import CallbackRequestMiddleware

    request = RequestFactory().get("/saml2_auth/auth/callback/", {"code": CODE})
    assert CallbackRequestMiddleware.format_request(request) == (
        "GET /saml2_auth/auth/callback/"
    )
    assert request.GET["code"] == CODE
    ordinary = RequestFactory().get("/health/", {"detail": "true"})
    assert CallbackRequestMiddleware.format_request(ordinary) == (
        "GET /health/?detail=true"
    )


class _RecordingLogger:
    """Stands in for the views logger and records level, event and fields."""

    def __init__(self):
        self.calls = []

    def _record(self, level):
        def log(event, **fields):
            self.calls.append((level, event, fields))

        return log

    def __getattr__(self, level):
        return self._record(level)


@pytest.fixture
def view_log(monkeypatch):
    recorder = _RecordingLogger()
    monkeypatch.setattr(views, "logger", recorder)
    return recorder


def _logged(view_log, level):
    return [(event, fields) for lvl, event, fields in view_log.calls if lvl == level]


def _denial_message(response):
    assert response.status_code == 302
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["denied"] == ["true"]
    assert "sso_code" not in query
    assert "sso_token" not in query
    return urlsafe_base64_decode(query["reason"][0]).decode()


def _reason_code(response):
    return parse_qs(urlparse(response["Location"]).query).get("reason_code")


def _denied(provider, reason):
    return [("oauth_callback_denied", {"provider": provider, "reason": reason})]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "query,reason,message",
    [
        (
            {"error": "access_denied"},
            "authorization_cancelled",
            views.OAUTH_CANCELLED_MESSAGE,
        ),
        ({}, "code_missing", views.OAUTH_FAILED_MESSAGE),
    ],
    ids=["cancelled", "no-code"],
)
def test_google_callback_without_code_is_a_denial_not_an_error(
    identity_server, view_log, query, reason, message
):
    # Google returns error=access_denied without a code when the user cancels
    # the consent screen. That is the user's choice, not a server fault.
    before = AuthToken.objects.count()
    response = APIClient().get(reverse("auth0_callback"), query)
    assert _denial_message(response) == message
    assert _reason_code(response) == [reason]
    assert _logged(view_log, "error") == []
    assert _logged(view_log, "warning") == _denied("auth0", reason)
    assert AuthToken.objects.count() == before
    assert identity_server["requests"] == []
    assert "synthetic-error-marker" not in repr(view_log.calls)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error,logged_code",
    [("server_error", "server_error"), ("synthetic-error-marker", "other")],
    ids=["rfc-code", "unknown-code"],
)
def test_google_callback_authorize_error_stays_an_error(
    identity_server, view_log, error, logged_code
):
    # An authorize error other than a cancelled consent is a provider or
    # configuration fault, so it must still reach the error tracker.
    before = AuthToken.objects.count()
    response = APIClient().get(reverse("auth0_callback"), {"error": error})
    assert _denial_message(response) == views.OAUTH_FAILED_MESSAGE
    assert _reason_code(response) == ["oauth_callback_failed"]
    assert _logged(view_log, "warning") == []
    assert _logged(view_log, "error") == [
        ("oauth_authorize_failed", {"provider": "auth0", "error_code": logged_code})
    ]
    assert AuthToken.objects.count() == before
    assert identity_server["requests"] == []
    assert "synthetic-error-marker" not in repr(view_log.calls)


@pytest.mark.django_db
def test_google_callback_reused_code_is_a_denial_not_an_error(
    identity_server, google_user, view_log
):
    # A reloaded or repeated callback presents a code Google already spent.
    identity_server["status"] = 400
    identity_server["token_error"] = "invalid_grant"
    before = AuthToken.objects.count()
    client, response = _callback()
    assert _denial_message(response) == views.OAUTH_CODE_REJECTED_MESSAGE
    assert _reason_code(response) == ["code_rejected"]
    assert "_auth_user_id" not in client.session
    assert AuthToken.objects.count() == before
    assert _logged(view_log, "error") == []
    assert _logged(view_log, "warning") == _denied("auth0", "code_rejected")
    assert PROFILE not in repr(view_log.calls)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status,token_error",
    [(400, None), (400, "invalid_client"), (401, "invalid_grant"), (503, None)],
)
def test_google_token_exchange_faults_stay_errors_titled_by_stage(
    identity_server, google_user, view_log, status, token_error
):
    identity_server["status"] = status
    identity_server["token_error"] = token_error
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert _logged(view_log, "warning") == []
    assert _logged(view_log, "error") == [
        (
            "oauth_token_exchange_failed",
            {"provider": "auth0", "status_code": status},
        )
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("callback", ["auth0_callback", "github-callback"])
def test_inactive_account_is_a_denial_not_an_error(
    identity_server, google_user, view_log, callback
):
    User.objects.filter(pk=google_user.pk).update(is_active=False)
    before = AuthToken.objects.count()
    # The sign-in starts in the same client, so its cookie and state match.
    client = APIClient()
    sign_in = "google" if callback == "auth0_callback" else "github"
    state = start_oauth_login(client, sign_in)["state"]
    response = client.get(reverse(callback), {"code": CODE, "state": state})
    assert _denial_message(response) == views.OAUTH_ACCOUNT_INACTIVE_MESSAGE
    assert _reason_code(response) == ["account_inactive"]
    assert AuthToken.objects.count() == before
    provider = "auth0" if callback == "auth0_callback" else "github"
    assert _logged(view_log, "error") == []
    assert _logged(view_log, "warning") == _denied(provider, "account_inactive")
    assert EMAIL not in repr(view_log.calls)


@pytest.mark.django_db
def test_marketplace_state_for_existing_account_is_a_denial_not_an_error(
    identity_server, google_user, view_log
):
    from accounts import gcp_marketplace_utils as marketplace
    from accounts.models.gcp_marketplace import GCPMarketplaceAccount

    org = Organization.objects.create(name="Synthetic Marketplace")
    account = GCPMarketplaceAccount.objects.create(
        procurement_account_id="synthetic-procurement-account",
        organization=org,
    )
    token = marketplace._mint_onboarding_token(account)
    client = APIClient()
    # The onboarding token is kept with the sign-in on the server.
    state = start_oauth_login(client, "google", onboarding_token=token)["state"]
    before = AuthToken.objects.count()
    response = client.get(reverse("auth0_callback"), {"code": CODE, "state": state})
    assert _denial_message(response) == views.OAUTH_ACCOUNT_EXISTS_MESSAGE
    assert _reason_code(response) == ["account_exists"]
    # Still refused, and back on the sign-up page with the onboarding.
    _onboarding_redirect(response, token)
    assert AuthToken.objects.count() == before
    assert _logged(view_log, "error") == []
    assert _logged(view_log, "warning") == _denied("auth0", "account_exists")
    assert token not in repr(view_log.calls)
    # The existing account did not take over the subscription.
    account.refresh_from_db()
    assert account.approved_at is None


CALLBACK_ROUTES = {"google": "auth0_callback", "github": "github-callback"}
# The provider name the callbacks log.
LOGGED_PROVIDERS = {"google": "auth0", "github": "github"}


@pytest.fixture
def marketplace_onboarding(identity_server, db):
    """A Marketplace organization with no members and a live onboarding token.

    Made after identity_server, which clears the cache the token lives in.
    """
    from accounts import gcp_marketplace_utils as marketplace
    from accounts.models.gcp_marketplace import GCPMarketplaceAccount

    org = Organization.objects.create(name="Synthetic Marketplace")
    account = GCPMarketplaceAccount.objects.create(
        procurement_account_id="synthetic-procurement-account",
        organization=org,
    )
    return marketplace._mint_onboarding_token(account), account


def _onboarding_redirect(response, token):
    """The query of a refusal sent back to the Marketplace sign-up page."""
    assert response.status_code == 302
    location = response["Location"]
    assert location.startswith(views.marketplace_signup_next_url + "?")
    query = parse_qs(urlparse(location).query)
    assert query["onboarding_gcp_token"] == [token]
    assert query["denied"] == ["true"]
    assert "sso_code" not in query
    assert "sso_token" not in query
    return query


def _login_page_refusal(response, token):
    """A refusal on the login page that does not carry the onboarding token."""
    assert response.status_code == 302
    assert response["Location"].startswith(views.default_error_next_url)
    assert token not in response["Location"]


def _unreadable_onboarding(_token):
    raise RuntimeError("synthetic-store-fault")


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["google", "github"])
@pytest.mark.parametrize(
    "inactive,reason,message",
    [
        (False, "account_exists", views.OAUTH_ACCOUNT_EXISTS_MESSAGE),
        (True, "account_inactive", views.OAUTH_ACCOUNT_INACTIVE_MESSAGE),
    ],
    ids=["account-exists", "account-inactive"],
)
def test_refused_marketplace_sign_up_returns_to_its_onboarding(
    identity_server,
    google_user,
    view_log,
    marketplace_onboarding,
    provider,
    inactive,
    reason,
    message,
):
    token, account = marketplace_onboarding
    if inactive:
        User.objects.filter(pk=google_user.pk).update(is_active=False)
    client = APIClient()
    state = start_oauth_login(client, provider, onboarding_token=token)["state"]
    before = AuthToken.objects.count()
    response = client.get(
        reverse(CALLBACK_ROUTES[provider]), {"code": CODE, "state": state}
    )
    query = _onboarding_redirect(response, token)
    # The refusal is the same; only the page it lands on differs.
    assert urlsafe_base64_decode(query["reason"][0]).decode() == message
    assert query["reason_code"] == [reason]
    assert "_auth_user_id" not in client.session
    assert AuthToken.objects.count() == before
    assert _logged(view_log, "error") == []
    assert _logged(view_log, "warning") == _denied(LOGGED_PROVIDERS[provider], reason)
    assert token not in repr(view_log.calls)
    account.refresh_from_db()
    assert account.approved_at is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,reason,message",
    [
        ("google", "authorization_cancelled", views.OAUTH_CANCELLED_MESSAGE),
        ("github", "oauth_callback_failed", views.OAUTH_FAILED_MESSAGE),
    ],
)
def test_cancelled_marketplace_sign_up_returns_to_its_onboarding(
    identity_server, view_log, marketplace_onboarding, provider, reason, message
):
    token, _ = marketplace_onboarding
    client = APIClient()
    state = start_oauth_login(client, provider, onboarding_token=token)["state"]
    before = AuthToken.objects.count()
    # A cancel comes back with the state and no code.
    response = client.get(
        reverse(CALLBACK_ROUTES[provider]), {"error": "access_denied", "state": state}
    )
    query = _onboarding_redirect(response, token)
    assert urlsafe_base64_decode(query["reason"][0]).decode() == message
    assert query["reason_code"] == [reason]
    assert AuthToken.objects.count() == before
    assert identity_server["requests"] == []
    assert token not in repr(view_log.calls)
    if provider == "google":
        assert _logged(view_log, "error") == []
        assert _logged(view_log, "warning") == _denied("auth0", reason)
    # The cancel used the state up: the same callback again carries no token.
    again = client.get(
        reverse(CALLBACK_ROUTES[provider]), {"error": "access_denied", "state": state}
    )
    _login_page_refusal(again, token)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error,reason,message",
    [
        ("access_denied", "authorization_cancelled", views.OAUTH_CANCELLED_MESSAGE),
        (
            "interaction_required",
            "authorization_incomplete",
            views.OAUTH_INCOMPLETE_MESSAGE,
        ),
    ],
)
def test_authorize_error_with_a_code_returns_marketplace_sign_up_to_onboarding(
    identity_server, view_log, marketplace_onboarding, error, reason, message
):
    token, _ = marketplace_onboarding
    client = APIClient()
    state = start_oauth_login(client, "google", onboarding_token=token)["state"]
    before = AuthToken.objects.count()
    # An authorize error ends the sign-in even when a code came with it.
    response = client.get(
        reverse(CALLBACK_ROUTES["google"]),
        {"error": error, "code": "unused-code", "state": state},
    )
    query = _onboarding_redirect(response, token)
    assert urlsafe_base64_decode(query["reason"][0]).decode() == message
    assert query["reason_code"] == [reason]
    assert AuthToken.objects.count() == before
    # No code was exchanged.
    assert identity_server["requests"] == []
    assert token not in repr(view_log.calls)
    assert _logged(view_log, "error") == []
    assert _logged(view_log, "warning") == _denied("auth0", reason)
    # The state was used once: the same callback again carries no token.
    again = client.get(
        reverse(CALLBACK_ROUTES["google"]),
        {"error": error, "code": "unused-code", "state": state},
    )
    _login_page_refusal(again, token)
    assert identity_server["requests"] == []


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["google", "github"])
@pytest.mark.parametrize("case", ["other-browser", "forged", "missing"])
def test_cancel_returns_no_onboarding_token_to_a_browser_that_did_not_start_it(
    identity_server, view_log, marketplace_onboarding, provider, case
):
    token, _ = marketplace_onboarding
    started = APIClient()
    state = start_oauth_login(started, provider, onboarding_token=token)["state"]
    client, presented = started, state
    if case == "other-browser":
        # Another browser, with a sign-in of its own, presents this state.
        client = APIClient()
        start_oauth_login(client, provider)
    elif case == "forged":
        presented = "synthetic-forged-state-value-not-issued-here"
    else:
        presented = None
    params = {"error": "access_denied"}
    if presented is not None:
        params["state"] = presented
    response = client.get(reverse(CALLBACK_ROUTES[provider]), params)
    _login_page_refusal(response, token)
    assert token not in repr(view_log.calls)
    if provider == "google":
        # The refusal and its log line are the plain cancel.
        assert _denial_message(response) == views.OAUTH_CANCELLED_MESSAGE
        assert _reason_code(response) == ["authorization_cancelled"]
        assert _logged(view_log, "error") == []
        cancelled = _denied("auth0", "authorization_cancelled")
        assert _logged(view_log, "warning") == cancelled
    else:
        # GitHub's refusal without a code is the plain failure, with no reason code.
        assert _denial_message(response) == views.OAUTH_FAILED_MESSAGE
        assert _reason_code(response) is None
    # None of these used the state up for the browser that started it.
    _onboarding_redirect(
        started.get(
            reverse(CALLBACK_ROUTES[provider]),
            {"error": "access_denied", "state": state},
        ),
        token,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["google", "github"])
def test_marketplace_state_from_another_browser_returns_no_onboarding_token(
    identity_server, marketplace_onboarding, provider
):
    token, _ = marketplace_onboarding
    started = APIClient()
    state = start_oauth_login(started, provider, onboarding_token=token)["state"]
    other = APIClient()
    start_oauth_login(other, provider)
    response = other.get(
        reverse(CALLBACK_ROUTES[provider]), {"code": CODE, "state": state}
    )
    _login_page_refusal(response, token)
    assert _denial_message(response) == views.OAUTH_FAILED_MESSAGE
    # Refused before the code is exchanged.
    assert identity_server["requests"] == []


@pytest.mark.django_db
@pytest.mark.parametrize("closed", ["expired", "has-member", "unreadable"])
def test_marketplace_sign_up_that_cannot_finish_points_to_the_marketplace_link(
    identity_server, google_user, view_log, marketplace_onboarding, monkeypatch, closed
):
    from accounts import gcp_marketplace_utils as marketplace

    token, account = marketplace_onboarding
    client = APIClient()
    state = start_oauth_login(client, "google", onboarding_token=token)["state"]
    if closed == "expired":
        marketplace.discard_onboarding_token(token)
    elif closed == "has-member":
        # Someone already finished the sign-up for this subscription.
        User.objects.create_user(
            email="marketplace-owner@example.test",
            name="Synthetic Owner",
            password="synthetic-password",
            organization=account.organization,
        )
    else:
        monkeypatch.setattr(
            views, "marketplace_onboarding_open", _unreadable_onboarding
        )
    before = AuthToken.objects.count()
    response = client.get(reverse("auth0_callback"), {"code": CODE, "state": state})
    _login_page_refusal(response, token)
    assert _denial_message(response) == views.OAUTH_MARKETPLACE_SIGNUP_EXPIRED_MESSAGE
    assert _reason_code(response) == [views.OAUTH_MARKETPLACE_SIGNUP_EXPIRED]
    assert AuthToken.objects.count() == before
    # The refusal is still logged under its own reason.
    assert _logged(view_log, "warning") == _denied("auth0", "account_exists")
    check_failed = (
        "oauth_marketplace_onboarding_check_failed",
        {"error_class": "RuntimeError"},
    )
    assert _logged(view_log, "error") == (
        [check_failed] if closed == "unreadable" else []
    )
    assert token not in repr(view_log.calls)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,message,reason_code",
    [
        ("google", views.OAUTH_CANCELLED_MESSAGE, "authorization_cancelled"),
        # GitHub's refusal carries no reason code.
        ("github", views.OAUTH_FAILED_MESSAGE, None),
    ],
)
def test_cancel_without_onboarding_keeps_the_login_page_redirect(
    identity_server, provider, message, reason_code
):
    client = APIClient()
    state = start_oauth_login(client, provider)["state"]
    response = client.get(
        reverse(CALLBACK_ROUTES[provider]), {"error": "access_denied", "state": state}
    )
    encoded = urlsafe_base64_encode(message.encode())
    expected = f"{views.default_error_next_url}&reason={encoded}"
    if reason_code:
        expected += f"&reason_code={reason_code}"
    assert response.status_code == 302
    assert response["Location"] == expected


@pytest.mark.django_db
@pytest.mark.parametrize("case", list(UNVERIFIED_EMAIL))
def test_google_unverified_email_is_a_denial_not_an_error(
    identity_server, google_user, view_log, case
):
    identity_server["issue"](**UNVERIFIED_EMAIL[case])
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert _reason_code(response) == ["email_unverified"]
    assert _logged(view_log, "error") == []
    assert _logged(view_log, "warning") == _denied("auth0", "email_unverified")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "invalid,error_class",
    [("audience", "InvalidAudienceError"), ("expired", "ExpiredSignatureError")],
)
def test_google_identity_faults_stay_errors_titled_by_stage(
    identity_server, google_user, view_log, invalid, error_class
):
    claims = {
        "audience": {"aud": "another-client"},
        "expired": {"exp": int(time.time()) - 60},
    }[invalid]
    identity_server["issue"](claims=claims)
    before = AuthToken.objects.count()
    client, response = _callback()
    _assert_denied(client, response, before)
    assert _logged(view_log, "warning") == []
    assert _logged(view_log, "error") == [
        (
            "oauth_identity_rejected",
            {"provider": "auth0", "error_class": error_class},
        )
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("status", [401, 503])
def test_google_profile_fault_is_a_warning_and_does_not_block_sign_in(
    identity_server, google_user, view_log, status
):
    # The identity is verified before the name lookup; a missing display name
    # must not turn a valid sign-in into a failure.
    identity_server["issue"](name=False)
    identity_server["profile_status"] = status
    before = AuthToken.objects.filter(user=google_user).count()
    _, response = _callback()
    _assert_signed_in(response, google_user, before)
    assert _logged(view_log, "error") == []
    assert _logged(view_log, "warning") == [
        (
            "oauth_profile_exchange_failed",
            {"provider": "google", "status_code": status},
        )
    ]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "profile_status,profile_body,expected_name",
    [
        (401, None, "google-new"),
        (503, None, "google-new"),
        (200, b"not json", "google-new"),
        (200, b'{"email": "google-new@example.test"}', "google-new"),
        (200, b'{"name": "   "}', "google-new"),
        (200, b'{"name": "Synthetic Profile Name"}', "Synthetic Profile Name"),
    ],
    ids=["401", "503", "bad-body", "no-name", "blank-name", "name"],
)
def test_google_sign_up_without_name_claim_uses_a_fallback_name(
    identity_server, monkeypatch, profile_status, profile_body, expected_name
):
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
    new_email = "google-new@example.test"
    identity_server["email"] = new_email
    identity_server["profile_status"] = profile_status
    identity_server["profile_body"] = profile_body
    identity_server["issue"](claims={"email": new_email}, name=False)
    users = User.objects.count()
    _, response = _callback()
    user = User.objects.get(email=new_email)
    _assert_signed_in(response, user, 0)
    assert User.objects.count() == users + 1
    assert user.name == expected_name


@pytest.mark.django_db
def test_google_profile_lookup_is_skipped_without_access_token(
    identity_server, google_user, view_log
):
    identity_server["exchange_access_token"] = False
    identity_server["issue"](name=False, omit=("at_hash",))
    before = AuthToken.objects.filter(user=google_user).count()
    _, response = _callback()
    _assert_signed_in(response, google_user, before)
    assert not any(r[1].startswith("/userinfo") for r in identity_server["requests"])
    assert _logged(view_log, "warning") == [
        ("oauth_profile_exchange_failed", {"provider": "google", "reason": "no_token"})
    ]


@pytest.mark.django_db
def test_google_token_response_without_id_token_is_logged(
    identity_server, google_user, view_log
):
    # Used to redirect with no log line at all.
    identity_server["id_token"] = None
    before = AuthToken.objects.count()
    _, response = _callback()
    assert _denial_message(response) == views.OAUTH_FAILED_MESSAGE
    assert _reason_code(response) == ["oauth_callback_failed"]
    assert AuthToken.objects.count() == before
    assert _logged(view_log, "error") == [
        ("oauth_id_token_missing", {"provider": "auth0"})
    ]


@pytest.mark.parametrize(
    "event",
    [
        "oauth_callback_failed",
        "oauth_token_exchange_failed",
        "oauth_identity_rejected",
        "oauth_profile_exchange_failed",
        "oauth_id_token_missing",
        "oauth_authorize_failed",
        "oauth_marketplace_onboarding_check_failed",
    ],
)
def test_callback_error_events_keep_their_error_tracker_title(event):
    # Without this every callback error was titled "Structured log", which
    # hid which stage failed.
    from tfc.logging import sentry

    record = logging.LogRecord(
        "saml2_auth.views",
        logging.ERROR,
        __file__,
        1,
        {"event": event, "provider": "auth0", "error_class": "ValueError"},
        (),
        None,
    )
    title = sentry._record_title({"logger": "saml2_auth.views"}, record, False)
    assert title == event


@pytest.mark.django_db
@pytest.mark.parametrize(
    "emails_status,emails_payload",
    [
        (
            200,
            [{"email": "google-user@example.com", "primary": True, "verified": False}],
        ),
        (
            200,
            [{"email": "google-user@example.com", "primary": False, "verified": True}],
        ),
        (
            200,
            [{"email": "google-user@example.com", "primary": True, "verified": "true"}],
        ),
        (200, []),
        (500, {"message": "server error"}),
    ],
)
def test_github_callback_requires_verified_primary_email_from_emails_endpoint(
    identity_server,
    google_user,
    emails_status,
    emails_payload,
):
    identity_server["email"] = google_user.email
    identity_server["github_emails_status"] = emails_status
    identity_server["github_emails"] = emails_payload
    client = APIClient()
    state = start_oauth_login(client, "github")["state"]
    before = AuthToken.objects.count()
    response = client.get(reverse("github-callback"), {"code": CODE, "state": state})
    _assert_denied(client, response, before)


@pytest.mark.django_db
def test_github_callback_prefers_verified_primary_email_over_profile_email(
    identity_server,
    google_user,
):
    identity_server["email"] = "public-profile@example.com"
    identity_server["github_emails"] = [
        {"email": "public-profile@example.com", "primary": False, "verified": False},
        {"email": google_user.email, "primary": True, "verified": True},
    ]
    client = APIClient()
    state = start_oauth_login(client, "github")["state"]
    before = AuthToken.objects.count()
    response = client.get(reverse("github-callback"), {"code": CODE, "state": state})
    assert (
        "sso_code=" in response["Location"] and "sso_token=" not in response["Location"]
    )
    assert AuthToken.objects.filter(user=google_user).count() == before + 1
