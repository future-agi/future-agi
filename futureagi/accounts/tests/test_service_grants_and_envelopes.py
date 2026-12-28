"""Tests for ServiceGrant persistence, revocation, DurableNonceStore, and live Console run delegation."""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.db import IntegrityError, connections, transaction
from django.test import override_settings
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.service_grant import BatchCancellationIntent, ServiceGrant
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.envelope_keys import current_kid, pair_keys
from accounts.services.envelope_store import DurableNonceStore
from accounts.services.service_grants import (
    issue_person_grant,
    redaction_fragments,
    revoke_grants,
    revoke_person_grants,
)
from agentcc.services import console_run_auth, console_run_signer
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.service_envelope import EnvelopeRejected, verify_grant


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


TEST_SECRET = hashlib.sha256(b"service-grants-test-fixture-key").hexdigest()


def _make_org_user_workspace(suffix: str):
    org = Organization.objects.create(name=f"sg-org-{suffix}")
    ws = Workspace.objects.create(
        name=f"sg-ws-{suffix}", organization=org, is_default=True
    )
    user = User.objects.create(
        email=f"sg-{suffix}@example.com",
        name=f"SG User {suffix}",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=ws,
        role="admin",
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    return org, ws, user


@pytest.mark.django_db
class TestServiceGrantsAndEnvelopes:
    def test_envelope_keys_fail_closed_on_missing_or_placeholder_secret(self):
        with override_settings(SERVICE_ENVELOPE_KID="k9"):
            assert current_kid() == "k9"

        with pytest.raises(EnvelopeRejected):
            pair_keys("unknown-issuer", "unknown-audience")

        with override_settings(AGENTCC_ADMIN_TOKEN="short"):
            with pytest.raises(EnvelopeRejected):
                pair_keys("gateway", "fa-eval")

        with override_settings(API_SECRET_PEPPER=TEST_SECRET):
            keys = pair_keys("fa", "fa-eval-grant")
            assert ("fa", "fa-eval-grant", current_kid()) in keys

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_issue_and_verify_console_run_grants_and_cascade_revocation(self):
        org, ws, user = _make_org_user_workspace(uuid.uuid4().hex[:8])
        run_sub = f"chat:{uuid.uuid4()}"

        with transaction.atomic():
            auth_tok, auth_claims, auth_row = issue_person_grant(
                kind="console-run-auth",
                org=org.pk,
                user=user.pk,
                workspace=ws.pk,
                sub=run_sub,
                ttl=3600,
                models=["gpt-4o", "model-beta"],
                ee="ee-prod-1",
            )
            run_tok, run_claims, run_row = issue_person_grant(
                kind="console-run",
                org=org.pk,
                user=user.pk,
                workspace=ws.pk,
                sub=run_sub,
                ttl=600,
                models=["gpt-4o"],
            )

        assert auth_row is not None
        assert run_row is not None
        assert auth_row.kind == "console-run-auth"
        assert auth_row.ee == "ee-prod-1"
        assert run_row.kind == "console-run"
        assert run_row.model_ids == "gpt-4o"

        verified = verify_grant(
            run_tok,
            keys=pair_keys("fa", "fa-eval-grant"),
            audience="fa-eval-grant",
            row=run_row.registry_row(),
        )
        assert verified["id"] == run_claims["id"]
        assert verified["org"] == str(org.pk)
        assert auth_tok.startswith("fe1r.")

        published: list[str] = []
        with patch(
            "accounts.services.service_grants.publish_grant_revocation",
            side_effect=published.append,
        ):
            revoke_grants(
                ServiceGrant.objects.filter(pk=auth_row.pk),
                reason="manual_revoke",
            )

        auth_row.refresh_from_db()
        run_row.refresh_from_db()
        assert auth_row.revoked_at is not None
        assert auth_row.revoked_reason == "manual_revoke"
        # Child console-run grant revoked with parent console-run-auth
        assert run_row.revoked_at is not None
        assert run_row.revoked_reason == "manual_revoke"

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_revoke_person_grants_and_batch_cancellation_intent(self):
        org, ws, user = _make_org_user_workspace(uuid.uuid4().hex[:8])
        batch_id = uuid.uuid4()
        agent_id = uuid.uuid4()
        attempt_id = uuid.uuid4()

        with transaction.atomic():
            _, _, batch_row = issue_person_grant(
                kind="batch",
                org=org.pk,
                user=user.pk,
                workspace=ws.pk,
                sub=f"batch:{batch_id}",
                ttl=1800,
            )
            sandbox_tok, _, sandbox_row = issue_person_grant(
                kind="sandbox",
                org=org.pk,
                user=user.pk,
                workspace=ws.pk,
                sub=f"attempt:{agent_id}:{attempt_id}",
                ttl=1800,
            )

        fragments = redaction_fragments(attempt_id)
        assert sandbox_tok in fragments
        assert f"fit_{sandbox_row.jti}" in fragments

        revoke_person_grants(user.pk, org.pk)

        batch_row.refresh_from_db()
        sandbox_row.refresh_from_db()
        assert batch_row.revoked_at is not None
        assert sandbox_row.revoked_at is not None
        assert BatchCancellationIntent.objects.filter(grant=batch_row).exists()

    def test_service_grant_db_constraints_reject_invalid_rows(self):
        org_id = uuid.uuid4()
        now = int(time.time())
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                ServiceGrant.objects.create(
                    jti=uuid.uuid4().hex[:24],
                    kind="sandbox",
                    kid="k1",
                    aud="fa-eval-grant",
                    org=org_id,
                    via="grant",
                    sub="sandbox:1:2",
                    scope="eval",
                    iat=now,
                    exp=now,  # violates exp > iat
                )

        with pytest.raises(IntegrityError):
            with transaction.atomic():
                ServiceGrant.objects.create(
                    jti=uuid.uuid4().hex[:24],
                    kind="console-run",
                    kid="k1",
                    aud="fa-eval-grant",
                    org=org_id,
                    via="grant",
                    sub="chat:1",
                    scope="eval",
                    iat=now,
                    exp=now + 60,
                    model_ids="",  # violates console_run_models
                )

    def test_durable_nonce_store_consumes_once_and_rejects_replay_across_rollback(self):
        store = DurableNonceStore()
        now = int(time.time())
        nonce_id = f"ccr:{uuid.uuid4().hex[:24]}"

        # Non-fa-eval audience always fails closed
        assert store.consume("other-aud", nonce_id, now, now + 60, now) is False

        # First consume commits independently even when outer transaction rolls back
        try:
            with transaction.atomic():
                assert store.consume("fa-eval", nonce_id, now, now + 60, now) is True
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass

        # Replay must be refused even after the caller rolled back
        assert store.consume("fa-eval", nonce_id, now, now + 60, now) is False

    @override_settings(
        API_SECRET_PEPPER=TEST_SECRET,
        AGENTCC_ADMIN_TOKEN=TEST_SECRET,
        SERVICE_ENVELOPE_KID="k1",
    )
    def test_live_console_run_authorization_and_signing_without_compat_stub(self):
        """Proves real ServiceGrant + issue_person_grant + DurableNonceStore power Console runs."""
        org, ws, user = _make_org_user_workspace(uuid.uuid4().hex[:8])
        factory = APIRequestFactory()

        # 1. Mint real run authorization via console_run_auth (no fake registry!)
        req = factory.post("/agentcc/console-run/authorizations/", {}, format="json")
        req.user = user
        req.organization = org
        req.workspace = ws

        with (
            patch.object(console_run_auth, "console_run_enabled", return_value=True),
            patch.object(console_run_auth, "signed_in_for_console", return_value=True),
            patch.object(
                console_run_auth, "registered_deployment", return_value="ee-live-1"
            ),
            patch.object(
                console_run_auth,
                "list_console_models",
                return_value={"models": [{"model": "gpt-4o"}]},
            ),
        ):
            auth_result = console_run_auth.authorize_console_run(req, ["gpt-4o"])

        run_auth_token = auth_result["run_authorization"]
        assert run_auth_token.startswith("fe1r.")
        assert ServiceGrant.objects.filter(
            kind="console-run-auth", org=org.pk, user=user.pk
        ).exists()

        # 2. Sign a Console model call using real ServiceGrant + DurableNonceStore
        priv = Ed25519PrivateKey.generate()
        pub = priv.public_key()
        now = int(time.time())
        body_dict = {
            "run_authorization": run_auth_token,
            "route": console_run_signer.CHAT_ROUTE,
            "method": "POST",
            "body_sha256": hashlib.sha256(b'{"messages":[]}').hexdigest(),
            "model": "gpt-4o",
        }
        raw_body = json.dumps(body_dict).encode("utf-8")
        header = b64url(
            json.dumps(
                {
                    "alg": "EdDSA",
                    "kid": "signer-1",
                    "typ": console_run_signer.ASSERTION_TYP,
                }
            ).encode()
        )
        payload = b64url(
            json.dumps(
                {
                    "iss": "ee-live-1",
                    "aud": console_run_signer.AUDIENCE,
                    "htu": console_run_signer.SIGN_ROUTE,
                    "htm": "POST",
                    "iat": now,
                    "exp": now + 60,
                    "jti": b64url(uuid.uuid4().bytes),
                    "bodyhash": hashlib.sha256(raw_body).hexdigest(),
                }
            ).encode()
        )
        sig = b64url(priv.sign(f"{header}.{payload}".encode("ascii")))
        assertion = f"{header}.{payload}.{sig}"

        sign_req = factory.post(
            console_run_signer.SIGN_ROUTE,
            raw_body,
            content_type="application/json",
            HTTP_X_OMEGA_EE_ASSERTION=assertion,
        )

        with (
            patch.object(console_run_signer, "console_run_enabled", return_value=True),
            patch.object(
                console_run_signer,
                "active_key",
                return_value=(pub, "ee-live-1"),
            ),
        ):
            signed = console_run_signer.sign_console_run(sign_req, now=now)
            assert signed["grant"].startswith("fe1c.")
            assert signed["envelope"].startswith("fe1.")

            # Replaying the exact same assertion nonce must fail closed
            with pytest.raises(console_run_signer.SignRefused) as exc_info:
                console_run_signer.sign_console_run(sign_req, now=now)
            assert exc_info.value.status == 401

    def test_durable_nonce_store_prunes_expired_nonces(self, monkeypatch):
        from accounts.models.envelope_nonce import EnvelopeNonce
        from accounts.services import envelope_store as envelope_store_mod

        store = DurableNonceStore()
        now = 1_700_000_000
        expired_id = f"exp-{uuid.uuid4().hex[:10]}"
        fresh_id = f"fresh-{uuid.uuid4().hex[:10]}"
        trigger_id = f"trig-{uuid.uuid4().hex[:10]}"

        # Seed one expired (older than now - 300) and one fresh nonce without pruning
        monkeypatch.setattr(envelope_store_mod.secrets, "randbelow", lambda _n: 1)
        assert (
            store.consume("fa-eval", expired_id, now - 1000, now - 500, now - 600)
            is True
        )
        assert store.consume("fa-eval", fresh_id, now, now + 600, now) is True

        # Trigger probabilistic cleanup deterministically via randbelow == 0
        monkeypatch.setattr(envelope_store_mod.secrets, "randbelow", lambda _n: 0)
        assert store.consume("fa-eval", trigger_id, now, now + 600, now) is True

        conn = connections["default"].copy(alias="envelope_nonce_verify")
        try:
            conn.ensure_connection()
            conn.set_autocommit(True)
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM accounts_envelope_nonce WHERE aud = %s AND id = ANY(%s)",
                    ["fa-eval", [expired_id, fresh_id, trigger_id]],
                )
                remaining = {row[0] for row in cursor.fetchall()}
                assert expired_id not in remaining
                assert fresh_id in remaining
                assert trigger_id in remaining
                store._prune_expired(cursor, now + 10_000)
        finally:
            conn.close()
        assert EnvelopeNonce._meta.db_table == "accounts_envelope_nonce"
