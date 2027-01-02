"""HTTP and service tests for /agentcc/console-run/{authorizations,sign}/."""

import base64
import hashlib
import json
import uuid
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.services import console_run_auth, console_run_signer
from agentcc.services.console_run_signer_keys import add_key, revoke_key
from agentcc.views.console_run import ConsoleRunAuthorizationsView, ConsoleRunSignView
from tfc.envelope_nonces import MemoryNonceStore
from tfc.service_envelope import (
    issue_grant,
    verify_grant,
    verify_request,
)

pytestmark = pytest.mark.django_db

AUTH_SECRET = b"test-only-console-run-auth-secret"
GRANT_SECRET = b"test-only-console-run-grant-secret"
DELEGATED_SECRET = b"test-only-console-run-delegated-secret"
TEST_KEYS = {
    ("fa", "fa-console-run-signer", "k1"): AUTH_SECRET,
    ("fa", "fa-eval-grant", "k1"): GRANT_SECRET,
    ("fa", "gw-delegated", "k1"): DELEGATED_SECRET,
}
NOW = 1_700_000_000
BODY_SHA256 = hashlib.sha256(b'{"model":"gpt-4o-mini"}').hexdigest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _register_signer(kid="ee-k1", deployment="ee-prod-1"):
    private = Ed25519PrivateKey.generate()
    pub = _b64(private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    add_key(deployment=deployment, kid=kid, public_key=pub, operator="ops@test")
    return private


def _make_assertion(
    private: Ed25519PrivateKey,
    raw_body: bytes,
    *,
    kid: str = "ee-k1",
    iss: str = "ee-prod-1",
    aud: str = console_run_signer.AUDIENCE,
    htu: str = console_run_signer.SIGN_ROUTE,
    htm: str = "POST",
    iat: int = NOW,
    exp: int = NOW + 60,
    jti: str | None = None,
    alg: str = "EdDSA",
    typ: str = console_run_signer.ASSERTION_TYP,
) -> str:
    header = _b64(json.dumps({"alg": alg, "kid": kid, "typ": typ}).encode("utf-8"))
    claims = _b64(
        json.dumps(
            {
                "iss": iss,
                "aud": aud,
                "htu": htu,
                "htm": htm,
                "iat": iat,
                "exp": exp,
                "jti": jti or _b64(uuid.uuid4().bytes),
                "bodyhash": hashlib.sha256(raw_body).hexdigest(),
            }
        ).encode("utf-8")
    )
    signing_input = f"{header}.{claims}".encode("ascii")
    sig = _b64(private.sign(signing_input))
    return f"{header}.{claims}.{sig}"


@dataclass
class _FakeGrantRow:
    pk: str
    kind: str
    kid: str
    aud: str
    org: str
    workspace: str
    user: str
    via: str
    sub: str
    scope: str
    iat: int
    exp: int
    model_ids: str
    ee: str = ""
    revoked_at: object = None

    def registry_row(self) -> dict[str, object]:
        row: dict[str, object] = {
            "jti": self.pk,
            "kind": self.kind,
            "kid": self.kid,
            "aud": self.aud,
            "org": self.org,
            "workspace": self.workspace,
            "user": self.user,
            "via": self.via,
            "sub": self.sub,
            "scope": self.scope,
            "iat": self.iat,
            "exp": self.exp,
            "revoked_at": self.revoked_at,
            "models": self.model_ids,
        }
        if self.ee:
            row["ee"] = self.ee
        return row


class _FakeQuerySet:
    def __init__(self, rows: list[_FakeGrantRow]) -> None:
        self._rows = list(rows)

    def select_for_update(self) -> "_FakeQuerySet":
        return self

    def filter(self, **kwargs: object) -> "_FakeQuerySet":
        matched = []
        for row in self._rows:
            ok = True
            for key, val in kwargs.items():
                if key == "revoked_at__isnull":
                    if (row.revoked_at is None) != bool(val):
                        ok = False
                elif key == "exp__gt":
                    if not (isinstance(val, int) and row.exp > val):
                        ok = False
                elif key == "exp__lte":
                    if not (isinstance(val, int) and row.exp <= val):
                        ok = False
                else:
                    if getattr(row, key) != val:
                        ok = False
            if ok:
                matched.append(row)
        return _FakeQuerySet(matched)

    def order_by(self, field: str) -> "_FakeQuerySet":
        reverse = field.startswith("-")
        attr = field.lstrip("-")
        return _FakeQuerySet(
            sorted(self._rows, key=lambda r: getattr(r, attr), reverse=reverse)
        )

    def first(self) -> _FakeGrantRow | None:
        return self._rows[0] if self._rows else None


class _FakeServiceGrantRegistry:
    def __init__(self) -> None:
        self.rows: list[_FakeGrantRow] = []

    @property
    def objects(self) -> _FakeQuerySet:
        return _FakeQuerySet(self.rows)

    def issue(
        self,
        *,
        kind: str,
        org: object,
        user: object,
        workspace: object = None,
        sub: str,
        ttl: int,
        models: list[str] | None = None,
        ee: str | None = None,
        now: int | None = None,
    ):
        token, claims = issue_grant(
            keys=TEST_KEYS,
            kind=kind,
            org=str(org),
            workspace=None if workspace in (None, "-") else str(workspace),
            user=str(user),
            sub=sub,
            ttl=ttl,
            models=models,
            ee=ee,
            now=NOW if now is None else now,
        )
        row = _FakeGrantRow(
            pk=claims["id"],
            kind=claims["kind"],
            kid=claims["kid"],
            aud=claims["aud"],
            org=claims["org"],
            workspace=claims["workspace"],
            user=claims["user"],
            via=claims["via"],
            sub=claims["sub"],
            scope=claims["scope"],
            iat=int(claims["iat"]),
            exp=int(claims["exp"]),
            model_ids=claims["models"],
            ee=claims.get("ee", ""),
        )
        self.rows.append(row)
        return token, claims, row


@pytest.fixture
def org_user_workspace():
    org = Organization.objects.create(name="Console Run Org")
    workspace = Workspace.objects.create(name="Default WS", organization=org)
    user = User.objects.create_user(
        email=f"console-run-{uuid.uuid4().hex[:8]}@example.test",
        name="Console Run User",
        organization=org,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, is_active=True, deleted=False
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user, workspace=workspace, is_active=True, deleted=False
    )
    return org, user, workspace


def _post_authorizations(
    body,
    *,
    user=None,
    org=None,
    workspace=None,
    signed_in=True,
    raw_content_length=None,
):
    factory = APIRequestFactory()
    extra = {}
    if raw_content_length is not None:
        extra["CONTENT_LENGTH"] = str(raw_content_length)
    request = factory.post(
        "/agentcc/console-run/authorizations/",
        data=json.dumps(body),
        content_type="application/json",
        **extra,
    )
    if user is not None:
        force_authenticate(request, user=user)
    for attr, value in (
        ("organization", org),
        ("workspace", workspace),
    ):
        if value is not None:
            setattr(request, attr, value)
    # Real sign-ins are in test_console_session.py.
    with patch.object(
        console_run_auth, "signed_in_for_console", return_value=signed_in
    ):
        return ConsoleRunAuthorizationsView.as_view()(request)


def test_authorizations_happy_path_and_no_store(org_user_workspace):
    org, user, workspace = org_user_workspace
    _register_signer()
    registry = _FakeServiceGrantRegistry()
    with (
        patch.object(
            console_run_auth,
            "list_console_models",
            return_value={"models": [{"model": "gpt-4o-mini"}]},
        ),
        patch.object(
            console_run_auth, "issue_person_grant", side_effect=registry.issue
        ),
    ):
        response = _post_authorizations(
            {"models": ["gpt-4o-mini"]}, user=user, org=org, workspace=workspace
        )
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    result = response.data["result"]
    assert result["run_authorization"].startswith("fe1r.")
    assert uuid.UUID(result["run_id"])
    assert result["exp"] == NOW + console_run_auth.RUN_AUTHORIZATION_TTL
    claims = verify_grant(
        result["run_authorization"],
        keys=TEST_KEYS,
        audience="fa-console-run-signer",
        row=registry.rows[0].registry_row(),
        now=NOW + 5,
    )
    assert claims["org"] == str(org.pk)
    assert claims["user"] == str(user.pk)
    assert claims["ee"] == "ee-prod-1"


def test_authorizations_refuses_non_interactive_missing_org_disabled_and_unlisted(
    org_user_workspace, settings
):
    org, user, workspace = org_user_workspace
    _register_signer()

    resp = _post_authorizations(
        {"models": ["gpt-4o-mini"]},
        user=user,
        org=org,
        workspace=workspace,
        signed_in=False,
    )
    assert resp.status_code == 403
    assert resp.data["code"] == "console_run_session_required"
    assert resp["Cache-Control"] == "no-store"

    resp = _post_authorizations(
        {"models": ["gpt-4o-mini"]}, user=user, org=None, workspace=workspace
    )
    assert resp.status_code == 400
    assert resp["Cache-Control"] == "no-store"

    resp = _post_authorizations(
        {"models": ["x" * (65 * 1024)]},
        user=user,
        org=org,
        workspace=workspace,
    )
    assert resp.status_code == 413
    assert resp.data["code"] == "payload_too_large"
    assert resp["Cache-Control"] == "no-store"

    with patch.object(
        console_run_auth,
        "list_console_models",
        return_value={"models": [{"model": "gpt-4o-mini"}]},
    ):
        resp = _post_authorizations(
            {"models": ["other-model"]}, user=user, org=org, workspace=workspace
        )
    assert resp.status_code == 403
    assert resp.data["code"] == "model_not_in_list"

    settings.AGENTCC_DELEGATED_CONSOLE_RUN_ENABLED = False
    resp = _post_authorizations(
        {"models": ["gpt-4o-mini"]}, user=user, org=org, workspace=workspace
    )
    assert resp.status_code == 403
    assert resp.data["code"] == "console_run_disabled"


def test_authorizations_fails_closed_when_unconfigured_or_grants_unavailable(
    org_user_workspace,
):
    org, user, workspace = org_user_workspace
    resp = _post_authorizations(
        {"models": ["gpt-4o-mini"]}, user=user, org=org, workspace=workspace
    )
    assert resp.status_code == 409
    assert resp.data["code"] == "console_run_not_configured"

    _register_signer()
    with (
        patch.object(
            console_run_auth,
            "list_console_models",
            return_value={"models": [{"model": "gpt-4o-mini"}]},
        ),
        patch.object(
            console_run_auth,
            "issue_person_grant",
            side_effect=console_run_auth.DelegationUnavailable(
                "Service grants unavailable"
            ),
        ),
    ):
        resp = _post_authorizations(
            {"models": ["gpt-4o-mini"]}, user=user, org=org, workspace=workspace
        )
    assert resp.status_code == 503
    assert resp.data["code"] == "console_run_unavailable"


def test_sign_end_to_end_verifies_envelope_and_refuses_replay_and_revocation(
    org_user_workspace,
):
    org, user, workspace = org_user_workspace
    private = _register_signer(kid="ee-k1", deployment="ee-prod-1")
    registry = _FakeServiceGrantRegistry()
    nonce_store = MemoryNonceStore(epoch=NOW - 120)

    run_auth_token, _, auth_row = registry.issue(
        kind="console-run-auth",
        org=org.pk,
        user=user.pk,
        workspace=workspace.pk,
        sub=f"chat:{uuid.uuid4()}",
        ttl=3600,
        models=["gpt-4o-mini"],
        ee="ee-prod-1",
        now=NOW,
    )
    payload = {
        "run_authorization": run_auth_token,
        "route": console_run_signer.CHAT_ROUTE,
        "method": "POST",
        "body_sha256": BODY_SHA256,
        "model": "gpt-4o-mini",
    }
    raw_body = json.dumps(payload).encode("utf-8")
    assertion = _make_assertion(private, raw_body, iat=NOW, exp=NOW + 60)

    factory = APIRequestFactory()

    def _call_sign(body_bytes: bytes, header_val: str | None, at_now: int = NOW + 5):
        headers = (
            {"HTTP_X_OMEGA_EE_ASSERTION": header_val} if header_val is not None else {}
        )
        req = factory.post(
            console_run_signer.SIGN_ROUTE,
            data=body_bytes,
            content_type="application/json",
            **headers,
        )
        with (
            patch.object(console_run_signer, "ServiceGrant", registry),
            patch.object(
                console_run_signer, "issue_person_grant", side_effect=registry.issue
            ),
            patch.object(
                console_run_signer,
                "pair_keys",
                side_effect=lambda iss, aud: {
                    k: v for k, v in TEST_KEYS.items() if k[:2] == (iss, aud)
                },
            ),
            patch.object(console_run_signer, "current_kid", return_value="k1"),
            patch.object(
                console_run_signer, "DurableNonceStore", return_value=nonce_store
            ),
            patch.object(console_run_signer.time, "time", return_value=at_now),
        ):
            return ConsoleRunSignView.as_view()(req)

    resp = _call_sign(raw_body, assertion)
    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    res = resp.data["result"]
    assert res["grant"].startswith("fe1c.")
    verified = verify_request(
        res["envelope"],
        keys=TEST_KEYS,
        audience="gw-delegated",
        method="POST",
        route=console_run_signer.CHAT_ROUTE,
        body=b'{"model":"gpt-4o-mini"}',
        grant=res["grant"],
        nonces=MemoryNonceStore(epoch=NOW - 120),
        now=NOW + 10,
    )
    assert verified["org"] == str(org.pk)
    assert verified["user"] == str(user.pk)
    assert verified["scope"] == "console-run"

    replay = _call_sign(raw_body, assertion)
    assert replay.status_code == 401
    assert replay.data["code"] == "assertion_rejected"

    bad_model_body = json.dumps({**payload, "model": "other-model"}).encode("utf-8")
    resp_cap = _call_sign(
        bad_model_body, _make_assertion(private, bad_model_body, iat=NOW, exp=NOW + 60)
    )
    assert resp_cap.status_code == 403
    assert resp_cap.data["code"] == "model_not_in_cap"

    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=org
    ).update(deleted=True)
    resp_member = _call_sign(
        raw_body, _make_assertion(private, raw_body, iat=NOW, exp=NOW + 60)
    )
    assert resp_member.status_code == 403
    assert resp_member.data["code"] == "member_removed"
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=org
    ).update(deleted=False)

    auth_row.revoked_at = NOW + 1
    resp_revoked = _call_sign(
        raw_body, _make_assertion(private, raw_body, iat=NOW, exp=NOW + 60)
    )
    assert resp_revoked.status_code == 403
    assert resp_revoked.data["code"] == "authorization_revoked"
    auth_row.revoked_at = None

    revoke_key(kid="ee-k1", operator="ops@test")
    resp_key_revoked = _call_sign(
        raw_body, _make_assertion(private, raw_body, iat=NOW, exp=NOW + 60)
    )
    assert resp_key_revoked.status_code == 401
    assert resp_key_revoked.data["code"] == "assertion_rejected"


def test_sign_refuses_missing_assertion_and_fails_closed_without_registry():
    factory = APIRequestFactory()
    body = json.dumps(
        {
            "run_authorization": "fe1r.invalid.mac",
            "route": console_run_signer.CHAT_ROUTE,
            "method": "POST",
            "body_sha256": BODY_SHA256,
            "model": "gpt-4o-mini",
        }
    ).encode("utf-8")
    req = factory.post(
        console_run_signer.SIGN_ROUTE, data=body, content_type="application/json"
    )
    resp = ConsoleRunSignView.as_view()(req)
    assert resp.status_code == 401
    assert resp.data["code"] == "assertion_rejected"
    assert resp["Cache-Control"] == "no-store"

    private = _register_signer(kid="ee-k-stub", deployment="ee-stub")
    assertion = _make_assertion(
        private, body, kid="ee-k-stub", iss="ee-stub", iat=NOW, exp=NOW + 60
    )
    nonce_store = MemoryNonceStore(epoch=NOW - 120)
    req_stub = factory.post(
        console_run_signer.SIGN_ROUTE,
        data=body,
        content_type="application/json",
        HTTP_X_OMEGA_EE_ASSERTION=assertion,
    )
    with (
        patch.object(
            console_run_signer, "ServiceGrant", type("_NoReg", (), {"objects": None})
        ),
        patch.object(console_run_signer, "DurableNonceStore", return_value=nonce_store),
        patch.object(console_run_signer.time, "time", return_value=NOW + 5),
    ):
        resp_stub = ConsoleRunSignView.as_view()(req_stub)
    assert resp_stub.status_code == 503
    assert resp_stub.data["code"] == "signer_unavailable"
