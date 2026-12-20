"""Regression tests proving narrow-scope personal keys are refused across every auth path."""

from __future__ import annotations

import ast
import base64
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework.views import APIView

from accounts.api_key_policy import APIKeyRetired
from accounts.authentication import LangfuseBasicAuthentication
from accounts.key_scopes import (
    REFUSED_CODE,
    SCOPE_EVALUATIONS_RUN,
    SCOPE_FULL,
    SCOPE_OBSERVE_READ,
)
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.omega_api_key import authenticate_api_key, key_is_current
from accounts.omega_session import HostAssertionSigner
from accounts.tests.omega_test_support import (
    ephemeral_signer,
    install_rollout,
    key_headers,
)
from accounts.views.handoff_exchange import WebSocketSessionAuthentication
from agentcc.mcp_personal_auth import PersonalConnectionAuthentication
from mcp_server import mcp_app
from model_hub.authentication.skills_context import ContextCredentialAuthentication
from model_hub.models.ai_model import AIModel
from model_hub.services.skills_hub.errors import SkillsHubError
from omega_hub.auth import HubAPIKeyAuthentication
from simulate.authentication import TrainerApiKeyAuthentication
from simulate.services.hosted_harness import HostedHarnessError
from simulate.views.reading_model import ReadingModelAuthentication
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.services.attachments import bootstrap as attachment_bootstrap
from tracer.services.attachments import principal as attachment_principal
from tracer.services.attachments.bootstrap import Writer
from tracer.services.attachments.contract import AttachmentError
from tracer.views.observe_media import CollectorMediaAuthentication

NARROW_SCOPES = (SCOPE_OBSERVE_READ, SCOPE_EVALUATIONS_RUN)


class _UnscopedRouteView(APIView):
    permission_classes = [AllowAny]


def _make_tenant(suffix: str):
    org = Organization.objects.create(name=f"scoped-path-org-{suffix}")
    ws = Workspace.objects.create(
        name=f"scoped-path-ws-{suffix}",
        organization=org,
        is_default=True,
        is_active=True,
    )
    user = User.objects.create(
        email=f"scoped-path-{suffix}@example.com",
        name=f"Scoped Path User {suffix}",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
        is_active=True,
    )
    membership = OrganizationMembership.objects.create(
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
        organization_membership=membership,
    )
    return org, ws, user


def _make_personal_key(
    org: Organization,
    ws: Workspace | None,
    user: User,
    *,
    scope: str,
    retired: bool = False,
) -> tuple[OrgApiKey, str]:
    suffix = uuid.uuid4().hex
    secret = f"sec-{suffix}"
    key = OrgApiKey.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        user=user,
        name=f"key-{scope}-{suffix[:8]}",
        type="user",
        scope=scope,
        api_key=f"pub-{suffix}",
        secret_key=secret,
        enabled=True,
        retired_at=timezone.now() if retired else None,
        retired_reason="explicit_retirement" if retired else "",
    )
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=ws)
    key.refresh_from_db()
    return key, secret


def _resolved_request(
    factory: APIRequestFactory,
    method: str,
    path: str,
    *,
    view_cls=_UnscopedRouteView,
    headers: dict[str, str] | None = None,
):
    req = getattr(factory, method.lower())(path, **(headers or {}))
    req.resolver_match = SimpleNamespace(func=view_cls.as_view())
    return req


@pytest.mark.django_db
class TestScopedKeyEnforcementAcrossAllAuthPaths:
    @pytest.mark.parametrize("scope", NARROW_SCOPES)
    def test_mcp_authenticate_and_set_context_refuses_scoped_keys(self, scope):
        org, ws, user = _make_tenant(f"mcp-ctx-{scope}")
        scoped_key, scoped_secret = _make_personal_key(org, ws, user, scope=scope)
        full_key, full_secret = _make_personal_key(org, ws, user, scope=SCOPE_FULL)
        retired_key, retired_secret = _make_personal_key(
            org, ws, user, scope=SCOPE_FULL, retired=True
        )

        with pytest.raises(PermissionDenied) as exc_info:
            mcp_app._authenticate_and_set_context(
                scoped_key.api_key, scoped_secret, str(ws.pk)
            )
        assert exc_info.value.get_codes() == REFUSED_CODE

        with pytest.raises(APIKeyRetired):
            mcp_app._authenticate_and_set_context(
                retired_key.api_key, retired_secret, str(ws.pk)
            )

        ctx = mcp_app._authenticate_and_set_context(
            full_key.api_key, full_secret, str(ws.pk)
        )
        assert ctx is not None
        assert ctx.user.pk == user.pk
        assert ctx.organization.pk == org.pk
        assert ctx.workspace.pk == ws.pk

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("scope", NARROW_SCOPES)
    async def test_mcp_streamable_http_returns_403_for_scoped_key_and_401_for_retired(
        self, scope
    ):
        from asgiref.sync import sync_to_async

        org, ws, user = await sync_to_async(_make_tenant)(f"mcp-asgi-{scope}")
        scoped_key, scoped_secret = await sync_to_async(_make_personal_key)(
            org, ws, user, scope=scope
        )
        retired_key, retired_secret = await sync_to_async(_make_personal_key)(
            org, ws, user, scope=SCOPE_FULL, retired=True
        )
        full_key, full_secret = await sync_to_async(_make_personal_key)(
            org, ws, user, scope=SCOPE_FULL
        )

        async def _call_asgi(api_key: str, secret: str):
            messages = []

            async def _receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(message):
                messages.append(message)

            asgi_scope = {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "headers": [
                    (b"x-api-key", api_key.encode()),
                    (b"x-secret-key", secret.encode()),
                    (b"x-workspace-id", str(ws.pk).encode()),
                ],
            }
            await mcp_app._mcp_streamable_with_auth(asgi_scope, _receive, _send)
            start = next(m for m in messages if m["type"] == "http.response.start")
            body = b"".join(
                m.get("body", b"")
                for m in messages
                if m["type"] == "http.response.body"
            )
            return start["status"], json.loads(body.decode("utf-8"))

        status_scoped, body_scoped = await _call_asgi(scoped_key.api_key, scoped_secret)
        assert status_scoped == 403
        assert body_scoped["error"] == "access_denied"
        assert body_scoped["code"] == REFUSED_CODE

        status_retired, body_retired = await _call_asgi(
            retired_key.api_key, retired_secret
        )
        assert status_retired == 401
        assert body_retired["code"] == APIKeyRetired.default_code

        downstream_called = []

        async def _fake_streamable_app(asgi_scope, receive, send):
            downstream_called.append(True)
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": b'{"ok":true}'})

        with patch.object(
            mcp_app, "get_mcp_streamable_app", return_value=_fake_streamable_app
        ):
            status_full, body_full = await _call_asgi(full_key.api_key, full_secret)
        assert status_full == 200
        assert body_full == {"ok": True}
        assert downstream_called == [True]

    @pytest.mark.parametrize("scope", NARROW_SCOPES)
    def test_omega_api_key_and_session_exchange_refuse_scoped_keys(
        self, scope, monkeypatch
    ):
        org, ws, user = _make_tenant(f"omega-ex-{scope}")
        scoped_key, scoped_secret = _make_personal_key(org, ws, user, scope=scope)
        full_key, full_secret = _make_personal_key(org, ws, user, scope=SCOPE_FULL)
        retired_key, retired_secret = _make_personal_key(
            org, ws, user, scope=SCOPE_FULL, retired=True
        )

        # Direct accounts.omega_api_key.authenticate_api_key + key_is_current
        with pytest.raises(PermissionDenied) as exc_info:
            authenticate_api_key(scoped_key.api_key, scoped_secret)
        assert exc_info.value.get_codes() == REFUSED_CODE
        assert key_is_current(scoped_key.pk, user, org) is False

        with pytest.raises(AuthenticationFailed):
            authenticate_api_key(retired_key.api_key, retired_secret)
        assert key_is_current(retired_key.pk, user, org) is False

        admitted = authenticate_api_key(full_key.api_key, full_secret)
        assert admitted.pk == full_key.pk
        assert key_is_current(full_key.pk, user, org) is True

        # End-to-end OmegaSessionExchangeView HTTP POST
        install_rollout(monkeypatch)
        signer = ephemeral_signer()
        monkeypatch.setattr(
            HostAssertionSigner, "from_environment", classmethod(lambda cls: signer)
        )

        client = APIClient()
        resp_scoped = client.post(
            "/accounts/omega/session-exchange/",
            data={"audience": "omega-squad"},
            format="json",
            **key_headers(scoped_key, scoped_secret),
            HTTP_X_ORGANIZATION_ID=str(org.pk),
            HTTP_X_WORKSPACE_ID=str(ws.pk),
        )
        assert resp_scoped.status_code == 403, resp_scoped.content
        assert "accessToken" not in (resp_scoped.json() or {})

        resp_full = client.post(
            "/accounts/omega/session-exchange/",
            data={"audience": "omega-squad"},
            format="json",
            **key_headers(full_key, full_secret),
            HTTP_X_ORGANIZATION_ID=str(org.pk),
            HTTP_X_WORKSPACE_ID=str(ws.pk),
        )
        assert resp_full.status_code == 200, resp_full.content
        assert resp_full.json()["accessToken"]

    @pytest.mark.parametrize("scope", NARROW_SCOPES)
    def test_omega_observe_target_refuses_scoped_keys(self, scope, monkeypatch):
        org, ws, user = _make_tenant(f"omega-obs-{scope}")
        project = Project.objects.create(
            name=f"omega-obs-proj-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        scoped_key, scoped_secret = _make_personal_key(org, ws, user, scope=scope)
        full_key, full_secret = _make_personal_key(org, ws, user, scope=SCOPE_FULL)

        install_rollout(monkeypatch)
        client = APIClient()

        resp_scoped = client.get(
            "/accounts/omega/observe-target/",
            {"project_id": str(project.pk)},
            **key_headers(scoped_key, scoped_secret),
        )
        assert resp_scoped.status_code == 403, resp_scoped.content

        resp_full = client.get(
            "/accounts/omega/observe-target/",
            {"project_id": str(project.pk)},
            **key_headers(full_key, full_secret),
        )
        assert resp_full.status_code == 200, resp_full.content
        assert resp_full.json()["projectId"] == str(project.pk)

    @pytest.mark.parametrize("scope", NARROW_SCOPES)
    def test_tracer_attachments_principal_and_bootstrap_refuse_scoped_keys(self, scope):
        org, ws, user = _make_tenant(f"attach-{scope}")
        scoped_key, scoped_secret = _make_personal_key(org, ws, user, scope=scope)
        full_key, full_secret = _make_personal_key(org, ws, user, scope=SCOPE_FULL)
        retired_key, retired_secret = _make_personal_key(
            org, ws, user, scope=SCOPE_FULL, retired=True
        )

        factory = APIRequestFactory()

        req_scoped = factory.post(
            "/tracer/attachment-sessions",
            HTTP_X_API_KEY=scoped_key.api_key,
            HTTP_X_SECRET_KEY=scoped_secret,
        )
        with pytest.raises(AttachmentError) as exc_info:
            attachment_principal.identity(req_scoped)
        assert exc_info.value.status == 403
        assert exc_info.value.code == "credential_scope_unsupported"

        req_retired = factory.post(
            "/tracer/attachment-sessions",
            HTTP_X_API_KEY=retired_key.api_key,
            HTTP_X_SECRET_KEY=retired_secret,
        )
        with pytest.raises(AttachmentError) as retired_exc:
            attachment_principal.identity(req_retired)
        assert retired_exc.value.status == 401

        req_full = factory.post(
            "/tracer/attachment-sessions",
            HTTP_X_API_KEY=full_key.api_key,
            HTTP_X_SECRET_KEY=full_secret,
        )
        ident = attachment_principal.identity(req_full)
        assert ident.kind == "api_key"
        assert ident.id == full_key.pk

        # Defense-in-depth: bootstrap._check_identity also refuses scoped keys
        scoped_writer = Writer("api_key", scoped_key.pk, org.pk, ws.pk)
        with pytest.raises(AttachmentError) as boot_exc:
            attachment_bootstrap._check_identity(scoped_writer, ws)
        assert boot_exc.value.status == 403
        assert boot_exc.value.code == "credential_scope_unsupported"

        full_writer = Writer("api_key", full_key.pk, org.pk, ws.pk)
        attachment_bootstrap._check_identity(full_writer, ws)

    @pytest.mark.parametrize("scope", NARROW_SCOPES)
    def test_personal_connection_langfuse_hub_and_trainer_auth_refuse_scoped_keys(
        self, scope
    ):
        org, ws, user = _make_tenant(f"multi-{scope}")
        scoped_key, scoped_secret = _make_personal_key(org, ws, user, scope=scope)
        full_key, full_secret = _make_personal_key(org, ws, user, scope=SCOPE_FULL)
        retired_key, retired_secret = _make_personal_key(
            org, ws, user, scope=SCOPE_FULL, retired=True
        )
        factory = APIRequestFactory()

        # 1. agentcc PersonalConnectionAuthentication
        pc_auth = PersonalConnectionAuthentication()
        with pytest.raises(PermissionDenied) as pc_exc:
            pc_auth.authenticate(
                _resolved_request(
                    factory,
                    "POST",
                    "/agentcc/mcp/connect/",
                    headers=key_headers(scoped_key, scoped_secret),
                )
            )
        assert pc_exc.value.get_codes() == REFUSED_CODE

        with pytest.raises(APIKeyRetired):
            pc_auth.authenticate(
                _resolved_request(
                    factory,
                    "POST",
                    "/agentcc/mcp/connect/",
                    headers=key_headers(retired_key, retired_secret),
                )
            )

        pc_user, _ = pc_auth.authenticate(
            _resolved_request(
                factory,
                "POST",
                "/agentcc/mcp/connect/",
                headers=key_headers(full_key, full_secret),
            )
        )
        assert pc_user.pk == user.pk

        # 2. LangfuseBasicAuthentication
        lf_auth = LangfuseBasicAuthentication()
        scoped_basic = base64.b64encode(
            f"{scoped_key.api_key}:{scoped_secret}".encode()
        ).decode()
        full_basic = base64.b64encode(
            f"{full_key.api_key}:{full_secret}".encode()
        ).decode()
        with pytest.raises(PermissionDenied) as lf_exc:
            lf_auth.authenticate(
                _resolved_request(
                    factory,
                    "POST",
                    "/tracer/v1/traces/",
                    headers={"HTTP_AUTHORIZATION": f"Basic {scoped_basic}"},
                )
            )
        assert lf_exc.value.get_codes() == REFUSED_CODE

        lf_user, _ = lf_auth.authenticate(
            _resolved_request(
                factory,
                "POST",
                "/tracer/v1/traces/",
                headers={"HTTP_AUTHORIZATION": f"Basic {full_basic}"},
            )
        )
        assert lf_user.pk == user.pk

        # 3. omega_hub HubAPIKeyAuthentication
        hub_auth = HubAPIKeyAuthentication()
        with pytest.raises(PermissionDenied) as hub_exc:
            hub_auth.authenticate(
                _resolved_request(
                    factory,
                    "GET",
                    "/hub/packages/",
                    headers=key_headers(scoped_key, scoped_secret),
                )
            )
        assert hub_exc.value.get_codes() == REFUSED_CODE

        hub_user, _ = hub_auth.authenticate(
            _resolved_request(
                factory,
                "GET",
                "/hub/packages/",
                headers=key_headers(full_key, full_secret),
            )
        )
        assert hub_user.pk == user.pk

        # 4. simulate TrainerApiKeyAuthentication (X-API-Key: api:secret and Bearer api:secret)
        trainer_auth = TrainerApiKeyAuthentication()
        for hdrs in (
            {"HTTP_X_API_KEY": f"{scoped_key.api_key}:{scoped_secret}"},
            {"HTTP_AUTHORIZATION": f"Bearer {scoped_key.api_key}:{scoped_secret}"},
        ):
            with pytest.raises(PermissionDenied) as tr_exc:
                trainer_auth.authenticate(
                    _resolved_request(
                        factory, "POST", "/simulate/rl/sessions/", headers=hdrs
                    )
                )
            assert tr_exc.value.get_codes() == REFUSED_CODE

        tr_user, _ = trainer_auth.authenticate(
            _resolved_request(
                factory,
                "POST",
                "/simulate/rl/sessions/",
                headers={"HTTP_X_API_KEY": f"{full_key.api_key}:{full_secret}"},
            )
        )
        assert tr_user.pk == user.pk

    @pytest.mark.parametrize("scope", NARROW_SCOPES)
    def test_other_custom_authenticators_and_observe_media_reject_scoped_keys(
        self, scope
    ):
        org, ws, user = _make_tenant(f"other-{scope}")
        scoped_key, scoped_secret = _make_personal_key(org, ws, user, scope=scope)
        factory = APIRequestFactory()

        # ObserveMediaUrlView uses default APIKeyAuthentication -> refuses scoped keys (403)
        client = APIClient()
        resp_media = client.get(
            f"/tracer/observe-media/{uuid.uuid4()}/url/",
            **key_headers(scoped_key, scoped_secret),
        )
        assert resp_media.status_code == 403, resp_media.content

        # CollectorMediaAuthentication never accepts X-Api-Key/X-Secret-Key
        assert (
            CollectorMediaAuthentication().authenticate(
                factory.post(
                    "/tracer/observe-media/collector/",
                    **key_headers(scoped_key, scoped_secret),
                )
            )
            is None
        )

        # model_hub ContextCredentialAuthentication rejects X-Api-Key/X-Secret-Key
        ctx_auth = ContextCredentialAuthentication()
        assert (
            ctx_auth.authenticate(
                factory.get("/skills/", **key_headers(scoped_key, scoped_secret))
            )
            is None
        )
        with pytest.raises(SkillsHubError) as sk_exc:
            req_ctx = Request(
                factory.get(
                    "/skills/",
                    HTTP_AUTHORIZATION="Context dummy-token",
                    **key_headers(scoped_key, scoped_secret),
                )
            )
            ctx_auth.authenticate(req_ctx)
        assert sk_exc.value.status == 401

        # accounts WebSocketSessionAuthentication rejects OrgApiKey headers (401)
        with pytest.raises(AuthenticationFailed):
            WebSocketSessionAuthentication().authenticate(
                factory.post(
                    "/accounts/ws-ticket/",
                    **key_headers(scoped_key, scoped_secret),
                )
            )

        # simulate ReadingModelAuthentication rejects OrgApiKey values (401)
        with pytest.raises(HostedHarnessError) as rm_exc:
            ReadingModelAuthentication().authenticate(
                factory.post(
                    "/simulate/reading-model/messages/",
                    HTTP_X_API_KEY=scoped_key.api_key,
                    HTTP_X_SECRET_KEY=scoped_secret,
                )
            )
        assert rm_exc.value.status_code == 401


def _call_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            if isinstance(child.func, ast.Name):
                names.add(child.func.id)
            elif isinstance(child.func, ast.Attribute):
                names.add(child.func.attr)
    return names


def _references_name(node: ast.AST, target: str) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id == target:
            return True
        if isinstance(child, ast.Attribute) and child.attr == target:
            return True
    return False


def test_ast_all_direct_org_api_key_auth_paths_enforce_scope():
    """Static whole-repo sweep: every direct OrgApiKey secret-verification path must call refuse_scoped_key_request."""
    backend_root = Path(__file__).resolve().parents[2]
    discovered: dict[str, set[str]] = {}

    for py_file in sorted(backend_root.rglob("*.py")):
        rel = py_file.relative_to(backend_root).as_posix()
        parts = py_file.relative_to(backend_root).parts
        if (
            "migrations" in parts
            or "tests" in parts
            or py_file.name.startswith("test_")
            or py_file.name.endswith("_test.py")
            or rel == "accounts/services/org_api_key_secret.py"
            or ".venv" in parts
        ):
            continue
        source = py_file.read_text(encoding="utf-8")
        if (
            "get_org_api_key_for_secret" not in source
            and "verify_org_api_key_secret" not in source
            and not ("OrgApiKey" in source and "compare_digest" in source)
        ):
            continue
        tree = ast.parse(source, filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = _call_names(node)
            is_direct_secret_auth = (
                "get_org_api_key_for_secret" in calls
                or "verify_org_api_key_secret" in calls
                or ("compare_digest" in calls and _references_name(node, "OrgApiKey"))
            )
            if is_direct_secret_auth:
                discovered[f"{rel}::{node.name}"] = calls

    expected_paths = {
        "accounts/api_key_policy.py::authenticate_api_key",
        "accounts/authentication.py::_authenticate_key_pair",
        "accounts/authentication.py::authenticate",
        "accounts/omega_api_key.py::authenticate_api_key",
        "agentcc/mcp_personal_auth.py::_authenticate_key_pair",
        "mcp_server/mcp_app.py::_authenticate_and_set_context",
        "tracer/services/attachments/principal.py::identity",
    }

    assert set(discovered.keys()) == expected_paths, (
        "Direct OrgApiKey secret-verification entry points drifted from audited set! "
        f"Unexpected: {sorted(set(discovered.keys()) - expected_paths)}, "
        f"Missing: {sorted(expected_paths - set(discovered.keys()))}"
    )

    missing_scope_guard = [
        path
        for path, calls in sorted(discovered.items())
        if "refuse_scoped_key_request" not in calls
    ]
    assert missing_scope_guard == [], (
        f"Direct OrgApiKey auth path(s) missing refuse_scoped_key_request: {missing_scope_guard}"
    )
