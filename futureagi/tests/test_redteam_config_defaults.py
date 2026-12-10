"""Regression tests for Wave 2 config-defaults security findings (#1, #3, #4, #5, #6, #7).

All tests in this module are pure unit / static / subprocess tests and run
without a Postgres or ClickHouse server (`pytest -m "not django_db"`).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from asgiref.sync import async_to_sync
from cryptography.fernet import Fernet
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.middleware.csrf import get_token
from django.test import RequestFactory, override_settings
from rest_framework.test import APIRequestFactory
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
FERNET_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()

PUBLISHED_SECRET_KEY = "local-dev-only-not-for-production-replace-me"
DEFAULT_SECRET_KEY = "django-insecure-<default-SECRET_KEY-replace-in-production>"
PUBLISHED_PEPPER = "local-dev-only-api-secret-pepper-replace-me"
PUBLISHED_MEDIA_SECRET = "local-dev-only-collector-media-secret-replace-me"
PUBLISHED_CATALOG_READER = "oss-observed-reader-local-only"
PUBLISHED_CATALOG_WRITER = "oss-observed-writer-local-only"


def _load_prod_settings(expr: str, **env_overrides):
    """Import tfc.settings.settings in a clean interpreter and print `expr`."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "ENV_TYPE",
            "SECRET_KEY",
            "FI_API_SECRET_PEPPER",
            "FI_COLLECTOR_MEDIA_SECRET",
            "INTEGRATION_ENCRYPTION_KEY",
            "PROPERTY_CATALOG_CH_PASSWORD",
            "PROPERTY_CATALOG_API_PASSWORD",
            "PROPERTY_CATALOG_CONSUMER_PASSWORD",
            "FI_OBSERVED_CATALOG_CH_PASSWORD",
            "DJANGO_CACHE_BACKEND",
            "REDIS_CACHE_URL",
        )
    }
    env["DJANGO_SETTINGS_MODULE"] = "tfc.settings.settings"
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.update(env_overrides)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            f"import importlib; s = importlib.import_module('tfc.settings.settings'); print({expr})",
        ],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


_VALID_PROD_ENV = {
    "ENV_TYPE": "production",
    "SECRET_KEY": "r" * 48,
    "FI_API_SECRET_PEPPER": "p" * 48,
    "FI_COLLECTOR_MEDIA_SECRET": "m" * 48,
    "INTEGRATION_ENCRYPTION_KEY": FERNET_KEY,
}


# ---------------------------------------------------------------------------
# Finding #1, #3, #4, #5 — Compose files & ClickHouse XML hardening
# ---------------------------------------------------------------------------


class TestComposeAndClickHouseHardening:
    def test_base_compose_files_default_env_type_to_production_and_remove_published_secrets(
        self,
    ):
        forbidden_defaults = (
            "SECRET_KEY:-local-dev-only",
            "FI_API_SECRET_PEPPER:-local-dev-only",
            "FI_COLLECTOR_MEDIA_SECRET:-local-dev-only",
            "REDIS_PASSWORD:-local-dev-only",
            "PG_PASSWORD:-futureagi",
            "MINIO_ROOT_PASSWORD:-futureagi",
            "CH_PASSWORD:-}",
            "PROPERTY_CATALOG_API_PASSWORD:-oss-observed-reader-local-only",
            "PROPERTY_CATALOG_CONSUMER_PASSWORD:-oss-observed-writer-local-only",
            "ENV_TYPE:-local",
        )
        for rel in ("docker-compose.yml", "docker-compose.distributed.yml"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            assert "ENV_TYPE: ${ENV_TYPE:-production}" in text, rel
            for bad in forbidden_defaults:
                assert bad not in text, f"{rel} still contains insecure default {bad!r}"
            for var in (
                "SECRET_KEY",
                "FI_API_SECRET_PEPPER",
                "FI_COLLECTOR_MEDIA_SECRET",
                "PG_PASSWORD",
                "MINIO_ROOT_PASSWORD",
                "REDIS_PASSWORD",
                "CH_PASSWORD",
                "PROPERTY_CATALOG_API_PASSWORD",
                "PROPERTY_CATALOG_CONSUMER_PASSWORD",
            ):
                assert re.search(rf"\$\{{{var}:\?", text), (
                    f"{rel} must require {var} via ${{VAR:?...}}"
                )

    def test_distributed_and_production_redis_require_authentication(self):
        dist = (REPO_ROOT / "docker-compose.distributed.yml").read_text(encoding="utf-8")
        prod = (REPO_ROOT / "deploy/docker-compose.production.yml").read_text(
            encoding="utf-8"
        )
        assert "--requirepass" in dist
        assert "FI_AUTH_REDIS_PASSWORD: ${REDIS_PASSWORD:?" in dist
        assert "redis://redis:6379/" not in dist
        assert "redis://:${REDIS_PASSWORD:?" in dist
        assert "REDIS_PASSWORD: ${REDIS_PASSWORD:?must be set for production}" in prod
        assert "--requirepass" in prod
        assert "FI_AUTH_REDIS_PASSWORD: ${REDIS_PASSWORD:?must be set for production}" in prod

    def test_clickhouse_auth_and_network_allowlist_and_prod_ch_password(self):
        import xml.etree.ElementTree as ET

        xml = (REPO_ROOT / "deploy/clickhouse/users.d/zz-default-password.xml").read_text(
            encoding="utf-8"
        )
        root = ET.fromstring(xml)
        pwd = root.find("./users/default/password")
        assert pwd is not None
        assert pwd.attrib.get("from_env") == "CLICKHOUSE_PASSWORD"

        networks = root.find("./users/default/networks")
        assert networks is not None
        assert networks.attrib.get("replace") == "replace"
        ips = [el.text.strip() for el in networks.findall("ip") if el.text]
        assert "127.0.0.1" in ips
        assert "::1" in ips
        assert "::/0" not in ips
        assert "0.0.0.0/0" not in ips

        prod = (REPO_ROOT / "deploy/docker-compose.production.yml").read_text(
            encoding="utf-8"
        )
        assert "CH_PASSWORD: ${CH_PASSWORD:?must be set for production}" in prod
        assert "CLICKHOUSE_PASSWORD: ${CH_PASSWORD:?must be set for production}" in prod

    def test_peerdb_has_no_hardcoded_credentials_and_prod_requires_them(self):
        dist = (REPO_ROOT / "docker-compose.distributed.yml").read_text(encoding="utf-8")
        prod = (REPO_ROOT / "deploy/docker-compose.production.yml").read_text(
            encoding="utf-8"
        )
        for literal in (
            "PEERDB_CATALOG_PASSWORD: postgres",
            "POSTGRES_PASSWORD: postgres",
            "POSTGRES_PWD: postgres",
            "_peerdb_minioadmin",
            "PEERDB_PASSWORD: peerdb",
            "peerdb-local-dev",
            "(creds: peerdb / peerdb)",
        ):
            assert literal not in dist, f"Hardcoded PeerDB secret left in distributed compose: {literal}"
        for var in (
            "PEERDB_CATALOG_PASSWORD",
            "PEERDB_MINIO_ROOT_PASSWORD",
            "PEERDB_SERVER_PASSWORD",
            "PEERDB_UI_NEXTAUTH_SECRET",
            "PEERDB_UI_PASSWORD",
        ):
            assert re.search(rf"\$\{{{var}:\?", dist), f"distributed missing required {var}"
            assert f"${{{var}:?must be set for production}}" in prod, (
                f"production overlay missing required {var}"
            )
        assert "PEERDB_ALLOWED_TARGETS: ${PEERDB_ALLOWED_TARGETS:-clickhouse}" in dist


# ---------------------------------------------------------------------------
# Finding #1, #3, #4 — Django startup secret refusals + JSON cache serializer
# ---------------------------------------------------------------------------


class TestSettingsSecurityDefaults:
    def test_valid_production_config_boots_with_signed_safe_redis_serializer(self):
        res = _load_prod_settings(
            "s.CACHES['default']['OPTIONS'].get('SERIALIZER')",
            **_VALID_PROD_ENV,
        )
        assert res.returncode == 0, res.stderr
        assert (
            res.stdout.splitlines()[-1]
            == "tfc.utils.redis_serializer.SignedSafeCacheSerializer"
        )

    def test_signed_safe_redis_serializer_json_fastpath_and_forged_pickle_rejected(self):
        import pickle
        from datetime import datetime, timezone
        from decimal import Decimal
        from uuid import uuid4

        from tfc.utils.redis_serializer import SignedSafeCacheSerializer

        ser = SignedSafeCacheSerializer({})

        # Pure JSON values use the JSON fast path (no pickle ever written)
        raw_json = ser.dumps({"k": [1, True, "ok", None]})
        assert raw_json.startswith(b"v2:json:")
        assert ser.loads(raw_json) == {"k": [1, True, "ok", None]}

        # Legacy Python/Django objects round-trip with exact types under HMAC tag
        uid = uuid4()
        now = datetime(2026, 12, 10, 6, 40, tzinfo=timezone.utc)
        obj = {"id": uid, "ts": now, "amt": Decimal("12.34"), "tags": ("a", "b")}
        raw_hmac = ser.dumps(obj)
        assert raw_hmac.startswith(b"v2:hmac:")
        assert ser.loads(raw_hmac) == obj

        # Forged unsigned raw pickle MUST be rejected without invoking __reduce__
        executed = []

        class _Boom:
            def __reduce__(self):
                return (executed.append, ("pwned",))

        forged = pickle.dumps(_Boom())
        assert ser.loads(forged) is None
        assert executed == []

        # Tampered HMAC tag MUST also be rejected without invoking __reduce__
        tampered = b"v2:hmac:" + (b"0" * 64) + b":" + forged
        assert ser.loads(tampered) is None
        assert executed == []

    @pytest.mark.parametrize("env_type", ["local", "production", "staging"])
    @pytest.mark.parametrize(
        "bad_env,forbidden_echo",
        [
            ({"SECRET_KEY": ""}, DEFAULT_SECRET_KEY),
            ({"SECRET_KEY": PUBLISHED_SECRET_KEY}, PUBLISHED_SECRET_KEY),
            ({"FI_API_SECRET_PEPPER": PUBLISHED_PEPPER}, PUBLISHED_PEPPER),
            ({"FI_COLLECTOR_MEDIA_SECRET": PUBLISHED_MEDIA_SECRET}, PUBLISHED_MEDIA_SECRET),
            ({"PROPERTY_CATALOG_CH_PASSWORD": PUBLISHED_CATALOG_READER}, PUBLISHED_CATALOG_READER),
            ({"PROPERTY_CATALOG_CONSUMER_PASSWORD": PUBLISHED_CATALOG_WRITER}, PUBLISHED_CATALOG_WRITER),
        ],
    )
    def test_published_secret_literals_refused_outside_test_mode(
        self, env_type, bad_env, forbidden_echo
    ):
        res = _load_prod_settings(
            "s.ENV_TYPE",
            **{**_VALID_PROD_ENV, "ENV_TYPE": env_type, **bad_env},
        )
        assert res.returncode == 1, f"expected refusal for {env_type} / {bad_env}"
        assert "[FATAL]" in res.stderr
        assert forbidden_echo not in res.stderr

    def test_test_mode_still_loads_settings(self):
        res = _load_prod_settings(
            "s.ENV_TYPE",
            ENV_TYPE="test",
            SECRET_KEY=PUBLISHED_SECRET_KEY,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.splitlines()[-1] == "test"


# ---------------------------------------------------------------------------
# Finding #1 — observe_media.py refuses published media secret outside test
# ---------------------------------------------------------------------------


class TestObserveMediaSecretPolicy:
    @pytest.mark.parametrize("env_type", [None, "local", "production", "staging"])
    def test_published_media_secret_is_refused_outside_test(self, monkeypatch, env_type):
        from tracer.views.observe_media import (
            ObserveMediaCollectorView,
            _collector_secret_problem,
        )

        if env_type is None:
            monkeypatch.delenv("ENV_TYPE", raising=False)
        else:
            monkeypatch.setenv("ENV_TYPE", env_type)
        monkeypatch.setenv("FI_COLLECTOR_MEDIA_SECRET", PUBLISHED_MEDIA_SECRET)

        assert _collector_secret_problem(PUBLISHED_MEDIA_SECRET) == "published_default"
        req = APIRequestFactory().post(
            "/tracer/internal/observe-media/",
            {},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {PUBLISHED_MEDIA_SECRET}",
        )
        resp = ObserveMediaCollectorView.as_view()(req)
        assert resp.status_code == 503

    def test_published_media_secret_still_allowed_in_explicit_test_mode(
        self, monkeypatch
    ):
        from tracer.views.observe_media import _collector_secret_problem

        monkeypatch.setenv("ENV_TYPE", "test")
        assert _collector_secret_problem(PUBLISHED_MEDIA_SECRET) is None


# ---------------------------------------------------------------------------
# Finding #1 — MCP OAuth bearer token forging blocked (key + stateful check)
# ---------------------------------------------------------------------------


class TestMCPOAuthTokenHardening:
    @pytest.mark.parametrize("bad_secret", ["", PUBLISHED_SECRET_KEY, DEFAULT_SECRET_KEY])
    def test_oauth_utils_refuses_published_or_empty_secret_key(self, bad_secret):
        from mcp_server.oauth_utils import decrypt_oauth_token, generate_oauth_token

        with override_settings(SECRET_KEY=bad_secret, MCP_OAUTH_TOKEN_SECRET=""):
            with pytest.raises(ImproperlyConfigured):
                generate_oauth_token(
                    user_id=str(uuid.uuid4()),
                    org_id=str(uuid.uuid4()),
                    workspace_id=str(uuid.uuid4()),
                    client_id="c1",
                    scope=["evaluations"],
                )
            assert decrypt_oauth_token("gAAAAABfake") is None

    def test_legacy_sha256_secret_key_forged_token_never_decrypts(self):
        from mcp_server.oauth_utils import decrypt_oauth_token

        secret = "custom-unique-secret-key-0123456789abcdef"
        with override_settings(SECRET_KEY=secret, MCP_OAUTH_TOKEN_SECRET=""):
            # Exact exploit from config-defaults.md Finding #1
            legacy_fernet = Fernet(
                base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
            )
            forged = legacy_fernet.encrypt(
                json.dumps(
                    {
                        "type": "mcp_oauth",
                        "user_id": str(uuid.uuid4()),
                        "org_id": str(uuid.uuid4()),
                        "workspace_id": str(uuid.uuid4()),
                        "client_id": "attacker",
                        "scope": ["evaluations"],
                        "expires_at": "2099-01-01T00:00:00+00:00",
                    },
                    sort_keys=True,
                ).encode()
            ).decode()
            assert decrypt_oauth_token(forged) is None

    def test_dedicated_mcp_oauth_token_secret_decouples_from_secret_key(self):
        from mcp_server.oauth_utils import decrypt_oauth_token, generate_oauth_token

        with override_settings(
            SECRET_KEY="secret-a-" + "a" * 32,
            MCP_OAUTH_TOKEN_SECRET="dedicated-mcp-oauth-secret-" + "x" * 32,
        ):
            token, _ = generate_oauth_token(
                user_id="u1",
                org_id="o1",
                workspace_id="w1",
                client_id="c1",
                scope=["evaluations"],
            )
        # Still decrypts even when SECRET_KEY rotates because dedicated secret is used.
        with override_settings(
            SECRET_KEY="secret-b-" + "b" * 32,
            MCP_OAUTH_TOKEN_SECRET="dedicated-mcp-oauth-secret-" + "x" * 32,
        ):
            payload = decrypt_oauth_token(token)
            assert payload is not None
            assert payload["user_id"] == "u1"
        # Refused if dedicated secret changes.
        with override_settings(
            SECRET_KEY="secret-a-" + "a" * 32,
            MCP_OAUTH_TOKEN_SECRET="different-mcp-oauth-secret-" + "y" * 32,
        ):
            assert decrypt_oauth_token(token) is None

    def test_unissued_forged_token_fails_closed_even_with_valid_ciphertext(
        self, monkeypatch
    ):
        from mcp_server import mcp_app, oauth_provider
        from mcp_server.models.oauth_revocation import MCPOAuthAccessRevocation
        from mcp_server.oauth_utils import generate_oauth_token

        isolated_cache = LocMemCache(f"mcp-forged-{uuid.uuid4().hex}", {})
        monkeypatch.setattr(oauth_provider, "cache", isolated_cache)
        monkeypatch.setattr(MCPOAuthAccessRevocation, "is_revoked", classmethod(lambda cls, t: False))
        monkeypatch.setattr(oauth_provider, "_has_db_issued_access_token", lambda t, p: False)

        # Mint a cryptographically valid token offline without writing an ACCESS_PREFIX record.
        forged_token, expires_at = generate_oauth_token(
            user_id=str(uuid.uuid4()),
            org_id=str(uuid.uuid4()),
            workspace_id=str(uuid.uuid4()),
            client_id="forged-client",
            scope=["evaluations"],
        )

        provider = oauth_provider.FutureAGIOAuthProvider(frontend_url="http://localhost")
        assert async_to_sync(provider.load_access_token)(forged_token) is None
        assert mcp_app._authenticate_via_oauth(forged_token) is None

        # Once a matching server-side ACCESS_PREFIX record exists, load_access_token succeeds.
        from mcp_server.oauth_utils import decrypt_oauth_token

        claims = decrypt_oauth_token(forged_token)
        record = oauth_provider.FutureAGIAccessToken(
            token=forged_token,
            client_id=claims["client_id"],
            scopes=claims["scope"],
            expires_at=int(expires_at.timestamp()),
            user_id=claims["user_id"],
            organization_id=claims["org_id"],
            workspace_id=claims["workspace_id"],
        )
        isolated_cache.set(
            f"{oauth_provider.ACCESS_PREFIX}{forged_token}",
            record.model_dump(mode="json"),
            3600,
        )
        loaded = async_to_sync(provider.load_access_token)(forged_token)
        assert loaded is not None
        assert loaded.user_id == claims["user_id"]


# ---------------------------------------------------------------------------
# Finding #6 — SOS impersonation restricted to superuser + reason + CSRF + audit
# ---------------------------------------------------------------------------


def _fake_user(*, is_staff=False, is_superuser=False, is_active=True, email="u@example.com"):
    uid = uuid.uuid4()
    return SimpleNamespace(
        id=uid,
        pk=uid,
        email=email,
        is_authenticated=True,
        is_active=is_active,
        is_staff=is_staff,
        is_superuser=is_superuser,
        organization=SimpleNamespace(name="Acme Org"),
    )


def _make_csrf_post(url: str, user, data: dict, *, include_csrf: bool = True):
    rf = RequestFactory()
    if include_csrf:
        seed = rf.get(url)
        seed.META.setdefault("HTTP_HOST", "testserver")
        token = get_token(seed)
        post_data = {**data, "csrfmiddlewaretoken": token}
        req = rf.post(url, post_data)
        req.COOKIES["csrftoken"] = seed.META["CSRF_COOKIE"]
    else:
        req = rf.post(url, data)
    req.user = user
    req.session = {}
    req._messages = FallbackStorage(req)
    return req


class TestSOSImpersonationHardening:
    def test_has_sos_access_strictly_requires_active_superuser(self):
        from accounts.admin import has_sos_access

        plain_staff = _fake_user(is_staff=True, is_superuser=False)
        inactive_su = _fake_user(is_staff=True, is_superuser=True, is_active=False)
        active_su = _fake_user(is_staff=True, is_superuser=True, is_active=True)

        assert has_sos_access(plain_staff) is False
        assert has_sos_access(inactive_su) is False
        assert has_sos_access(active_su) is True

    def test_plain_staff_denied_page_index_and_post_endpoints(self):
        from accounts.admin import SOSLoginProxy

        sos_admin = admin.site._registry[SOSLoginProxy]
        plain_staff = _fake_user(is_staff=True, is_superuser=False, email="staff@example.com")

        get_req = RequestFactory().get("/admin/accounts/sosloginproxy/")
        get_req.user = plain_staff
        get_req.session = {}
        assert sos_admin.has_module_permission(get_req) is False
        assert sos_admin.has_view_permission(get_req) is False
        with pytest.raises(PermissionDenied):
            sos_admin.sos_login_view(get_req)

        # Admin index hides SOS from non-superuser staff.
        idx_req = RequestFactory().get("/admin/")
        idx_req.user = plain_staff
        idx_req.session = {}
        assert admin.site.get_app_list(idx_req) == []

        # POST login and copy-link return 403 for plain staff.
        post_login = _make_csrf_post(
            "/admin/accounts/sosloginproxy/login/",
            plain_staff,
            {"user_id": str(uuid.uuid4()), "reason": "support ticket #42"},
        )
        assert sos_admin.start_sos_session_view(post_login).status_code == 403

        post_copy = _make_csrf_post(
            "/admin/accounts/sosloginproxy/copy-link/",
            plain_staff,
            {"user_id": str(uuid.uuid4()), "reason": "support ticket #42"},
        )
        assert sos_admin.copy_sos_link_view(post_copy).status_code == 403

    def test_sos_enforces_post_only_and_csrf(self):
        from accounts.admin import SOSLoginProxy

        sos_admin = admin.site._registry[SOSLoginProxy]
        su = _fake_user(is_staff=True, is_superuser=True, email="root@example.com")

        get_req = RequestFactory().get("/admin/accounts/sosloginproxy/login/")
        get_req.user = su
        assert sos_admin.start_sos_session_view(get_req).status_code == 405
        assert sos_admin.copy_sos_link_view(get_req).status_code == 405

        no_csrf_login = _make_csrf_post(
            "/admin/accounts/sosloginproxy/login/",
            su,
            {"user_id": str(uuid.uuid4()), "reason": "ticket #100"},
            include_csrf=False,
        )
        assert sos_admin.start_sos_session_view(no_csrf_login).status_code == 403

        no_csrf_copy = _make_csrf_post(
            "/admin/accounts/sosloginproxy/copy-link/",
            su,
            {"user_id": str(uuid.uuid4()), "reason": "ticket #100"},
            include_csrf=False,
        )
        assert sos_admin.copy_sos_link_view(no_csrf_copy).status_code == 403

    def test_sos_requires_reason_forbids_superuser_target_and_audits_success(
        self, monkeypatch
    ):
        from accounts import admin as accounts_admin
        from accounts.admin import SOSLoginProxy

        sos_admin = admin.site._registry[SOSLoginProxy]
        su = _fake_user(is_staff=True, is_superuser=True, email="root@example.com")
        other_su = _fake_user(is_staff=True, is_superuser=True, email="other-root@example.com")
        customer = _fake_user(is_staff=False, is_superuser=False, email="cust@example.com")

        users_by_id = {str(other_su.id): other_su, str(customer.id): customer}

        class _FakeQS:
            def get(self, *, id, is_active):
                user = users_by_id.get(str(id))
                if user is None or not user.is_active:
                    raise accounts_admin.User.DoesNotExist()
                return user

        fake_manager = MagicMock()
        fake_manager.select_related.return_value = _FakeQS()
        monkeypatch.setattr(accounts_admin.User, "objects", fake_manager)

        mint_mock = MagicMock(return_value=("https://app.example.com/sos?code=abc", None))
        monkeypatch.setattr(accounts_admin, "build_sos_handoff_url", mint_mock)

        # Missing reason -> 400 and never mints.
        req_no_reason = _make_csrf_post(
            "/admin/accounts/sosloginproxy/login/",
            su,
            {"user_id": str(customer.id), "reason": "  "},
        )
        assert sos_admin.start_sos_session_view(req_no_reason).status_code == 400
        mint_mock.assert_not_called()

        # Impersonating another superuser -> 403 and never mints.
        req_su_target = _make_csrf_post(
            "/admin/accounts/sosloginproxy/copy-link/",
            su,
            {"user_id": str(other_su.id), "reason": "support ticket #999"},
        )
        with capture_logs() as denied_logs:
            resp_su = sos_admin.copy_sos_link_view(req_su_target)
        assert resp_su.status_code == 403
        assert any(
            e.get("event") == "sos_impersonation_denied"
            and e.get("denial_reason") == "target_is_superuser"
            for e in denied_logs
        )
        mint_mock.assert_not_called()

        # Superuser impersonating non-superuser with explicit reason -> 200 + audit log.
        req_ok = _make_csrf_post(
            "/admin/accounts/sosloginproxy/copy-link/",
            su,
            {"user_id": str(customer.id), "reason": "Investigating ticket #1234"},
        )
        with capture_logs() as ok_logs:
            resp_ok = sos_admin.copy_sos_link_view(req_ok)
        assert resp_ok.status_code == 200
        assert json.loads(resp_ok.content)["url"] == "https://app.example.com/sos?code=abc"
        audit_events = [e for e in ok_logs if e.get("event") == "sos_impersonation_audit"]
        assert len(audit_events) == 1
        assert audit_events[0]["operator_id"] == str(su.id)
        assert audit_events[0]["target_user_id"] == str(customer.id)
        assert audit_events[0]["reason"] == "Investigating ticket #1234"


# ---------------------------------------------------------------------------
# Finding #7 — Refuse base64 encryption fallback outside explicit local/test
# ---------------------------------------------------------------------------


class TestEncryptionKeyFailClosed:
    @pytest.mark.parametrize("env_type", [None, "production", "staging"])
    @pytest.mark.parametrize(
        "key,ephemeral",
        [
            ("", False),
            (FERNET_KEY, True),
            ("your-fernet-key", False),
        ],
    )
    def test_model_hub_key_at_rest_refuses_base64_fallback_outside_local_test(
        self, monkeypatch, env_type, key, ephemeral
    ):
        from model_hub.services import key_at_rest

        if env_type is None:
            monkeypatch.delenv("ENV_TYPE", raising=False)
            settings_env = "local"  # simulates omitted ENV_TYPE defaulting to local
        else:
            monkeypatch.setenv("ENV_TYPE", env_type)
            settings_env = env_type

        with override_settings(
            ENV_TYPE=settings_env,
            INTEGRATION_ENCRYPTION_KEY=key,
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=ephemeral,
        ):
            with pytest.raises(ImproperlyConfigured, match="INTEGRATION_ENCRYPTION_KEY"):
                key_at_rest.encrypt("sk-live-secret-never-store-in-base64")

    def test_model_hub_key_at_rest_encrypts_under_valid_key_in_production(
        self, monkeypatch
    ):
        from model_hub.services import key_at_rest

        monkeypatch.setenv("ENV_TYPE", "production")
        with override_settings(
            ENV_TYPE="production",
            INTEGRATION_ENCRYPTION_KEY=FERNET_KEY,
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
        ):
            stored = key_at_rest.encrypt("sk-prod-valid-secret-value")
            assert stored.startswith(key_at_rest.ENCRYPTED_PREFIX)
            assert key_at_rest.reveal(stored, "provider key") == "sk-prod-valid-secret-value"

    def test_model_hub_key_at_rest_keeps_legacy_fallback_only_in_explicit_local(
        self, monkeypatch
    ):
        from model_hub.services import key_at_rest

        monkeypatch.setenv("ENV_TYPE", "local")
        with override_settings(
            ENV_TYPE="local",
            INTEGRATION_ENCRYPTION_KEY="",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
        ):
            stored = key_at_rest.encrypt("sk-local-dev-key")
            assert not stored.startswith(key_at_rest.ENCRYPTED_PREFIX)
            assert key_at_rest.reveal(stored, "provider key") == "sk-local-dev-key"

    def test_credential_manager_refuses_unset_or_ephemeral_key_in_production(
        self, monkeypatch
    ):
        from integrations.services.credentials import CredentialManager

        monkeypatch.setenv("ENV_TYPE", "production")
        with override_settings(
            ENV_TYPE="production",
            INTEGRATION_ENCRYPTION_KEY="",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
        ):
            with pytest.raises(ImproperlyConfigured):
                CredentialManager.encrypt({"api_key": "secret"})

        with override_settings(
            ENV_TYPE="production",
            INTEGRATION_ENCRYPTION_KEY=FERNET_KEY,
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
        ):
            with pytest.raises(ImproperlyConfigured):
                CredentialManager.encrypt({"api_key": "secret"})
