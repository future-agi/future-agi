"""MCP OAuth discovery under /api, blank BASE_URL defaults, and Viewer scope."""

import base64
import hashlib
import json
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from asgiref.sync import sync_to_async
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from mcp_server import mcp_app
from mcp_server.oauth_utils import generate_oauth_token
from mcp_server.public_url import absolute_mcp_public_url, mcp_public_url
from mcp_server.response_limits import MAX_RESPONSE_BYTES
from mcp_server.tests.test_streamable_transport import _post_initialize
from mcp_server.tests.test_streamable_transport import (
    oauth_protocol_client as oauth_protocol_client,
)
from mcp_server.tests.test_streamable_transport import (
    protocol_client as protocol_client,
)
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemAssignment,
)
from model_hub.tests.test_annotation_workflow_api import _create_workspace_viewer_user
from model_hub.tests.test_annotation_workflow_api import dataset_rows as dataset_rows
from model_hub.tests.test_annotation_workflow_api import label as label
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.settings.settings import _resolve_base_url, _sdk_api_url
from tfc.tests.sign_in import password_sign_in
from tracer.models.dashboard import Dashboard

pytestmark = pytest.mark.django_db(transaction=True)

TOOL_CALL_URL = "/mcp/internal/tool-call/"
API_ORIGIN_URL = "https://api.example.test:8443"
DEDICATED_MCP_URL = "https://mcp-dedicated.example.test:8443"


@pytest.fixture(autouse=True)
def _clean_workspace_context():
    yield
    mcp_app._clear_context()
    clear_workspace_context()


def _reset_mcp_apps(monkeypatch):
    for attr in ("_oauth_app", "_streamable_app", "_session_manager"):
        monkeypatch.setattr(mcp_app, attr, None)


def _strip_proxy_prefix(url: str, prefix: str) -> str:
    """Simulate a path-split reverse proxy forwarding /api/* -> /*."""
    parsed = urlsplit(url)
    assert parsed.path.startswith(f"{prefix}/"), url
    stripped = parsed.path[len(prefix) :]
    return f"{stripped}?{parsed.query}" if parsed.query else stripped


def _extract_resource_metadata(www_authenticate: str) -> str:
    prefix = 'Bearer resource_metadata="'
    assert www_authenticate.startswith(prefix), www_authenticate
    assert www_authenticate.endswith('"'), www_authenticate
    return www_authenticate[len(prefix) : -1]


def _pkce_pair(seed: str) -> tuple[str, str]:
    verifier = f"{seed}-" + "v" * 40
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _api_key_client_for_user(target_user, organization, workspace) -> APIClient:
    key = OrgApiKey.objects.create(
        name=f"mcp-key-{uuid.uuid4().hex[:8]}",
        type="mcp",
        user=target_user,
        api_key=f"mcp-api-{uuid.uuid4().hex}",
        secret_key=f"mcp-sec-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )
    return client


async def _reservation(item):
    await item.arefresh_from_db()
    return item.reserved_by_id, item.reserved_at, item.reservation_expires_at


def _create_queue_and_item(
    organization,
    workspace,
    creator,
    label_obj,
    dataset_rows_fixture,
    *,
    name: str = "Queue",
    auto_assign: bool = False,
    instructions: str | None = None,
):
    queue = AnnotationQueue.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        created_by=creator,
        auto_assign=auto_assign,
        status="active",
        instructions=instructions,
    )
    AnnotationQueueLabel.objects.create(queue=queue, label=label_obj)
    item = QueueItem.objects.create(
        queue=queue,
        organization=organization,
        workspace=workspace,
        source_type="dataset_row",
        dataset_row=dataset_rows_fixture[1][0],
    )
    return queue, item


async def test_oauth_discovery_under_api_prefix_proxy_and_rfc_paths(
    settings, monkeypatch, auth_client
):
    """Single-origin /api deployments serve discovery via proxy and RFC paths."""
    public = "https://app.example.com/api"
    settings.CLOUD_DEPLOYMENT = ""
    settings.BASE_URL = public
    settings.FI_API_PUBLIC_URL = public
    settings.FRONTEND_BASE_URL = "https://app.example.com"
    settings.MCP_SERVER_HOST = None
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    _reset_mcp_apps(monkeypatch)

    config = await sync_to_async(auth_client.get)("/mcp/config/")
    assert config.status_code == 200
    endpoint = config.data["result"]["mcp_url"]
    assert endpoint == f"{public}/mcp"

    proxied_mcp_path = _strip_proxy_prefix(endpoint, "/api")
    assert proxied_mcp_path == "/mcp"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
        base_url="https://app.example.com",
    ) as transport:
        challenge = await transport.get(proxied_mcp_path)
    assert challenge.status_code == 401
    metadata_url = _extract_resource_metadata(challenge.headers["WWW-Authenticate"])
    assert metadata_url == f"{public}/.well-known/oauth-protected-resource/mcp"

    proxied_metadata_path = _strip_proxy_prefix(metadata_url, "/api")
    assert proxied_metadata_path == "/.well-known/oauth-protected-resource/mcp"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.get_mcp_oauth_app()),
        base_url="https://app.example.com",
    ) as oauth:
        proxied_resource = await oauth.get(proxied_metadata_path)
        assert proxied_resource.status_code == 200
        resource_body = proxied_resource.json()
        assert resource_body["resource"] == endpoint
        [issuer] = resource_body["authorization_servers"]
        assert issuer.rstrip("/") == public

        rfc_resource = await oauth.get("/.well-known/oauth-protected-resource/api/mcp")
        assert rfc_resource.status_code == 200
        assert rfc_resource.json() == resource_body

        cors_preflight = await oauth.options(
            proxied_metadata_path,
            headers={
                "Origin": "https://client.example.test",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert cors_preflight.status_code == 200

        proxied_auth_path = _strip_proxy_prefix(
            f"{issuer.rstrip('/')}/.well-known/oauth-authorization-server", "/api"
        )
        proxied_server = await oauth.get(proxied_auth_path)
        assert proxied_server.status_code == 200
        advertised = proxied_server.json()
        assert advertised["issuer"].rstrip("/") == public
        for suffix, field in (
            ("authorize", "authorization_endpoint"),
            ("register", "registration_endpoint"),
            ("token", "token_endpoint"),
            ("revoke", "revocation_endpoint"),
        ):
            assert advertised[field] == f"{public}/{suffix}"

        rfc_server = await oauth.get("/.well-known/oauth-authorization-server/api")
        assert rfc_server.status_code == 200
        assert rfc_server.json() == advertised

        callback = "https://client.example.test/callback"
        registered = await oauth.post(
            _strip_proxy_prefix(advertised["registration_endpoint"], "/api"),
            json={
                "redirect_uris": [callback],
                "token_endpoint_auth_method": "client_secret_post",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_name": "Prefix proxy test",
            },
        )
        assert registered.status_code == 201
        _, challenge_code = _pkce_pair("prefix-proxy")
        consent = await oauth.get(
            _strip_proxy_prefix(advertised["authorization_endpoint"], "/api"),
            params={
                "client_id": registered.json()["client_id"],
                "redirect_uri": callback,
                "response_type": "code",
                "code_challenge": challenge_code,
                "code_challenge_method": "S256",
                "state": "prefix-proxy",
            },
        )
    assert consent.status_code == 302
    assert consent.headers["location"].startswith(
        "https://app.example.com/mcp/authorize?request_id="
    )


def test_stdio_tool_call_allows_assigned_viewer_read_and_denies_writes(
    organization, workspace, user, label, dataset_rows
):
    """Stdio /mcp/internal/tool-call/ allows assigned Viewer reads, not writes."""
    queue, item = _create_queue_and_item(
        organization,
        workspace,
        user,
        label,
        dataset_rows,
        name="Stdio viewer queue",
    )
    assigned_viewer = _create_workspace_viewer_user(
        organization, workspace, email_prefix="stdio-assigned"
    )
    AnnotationQueueAnnotator.objects.create(
        queue=queue, user=assigned_viewer, role="annotator", roles=["annotator"]
    )
    QueueItemAssignment.objects.create(queue_item=item, user=assigned_viewer)
    outsider_viewer = _create_workspace_viewer_user(
        organization, workspace, email_prefix="stdio-outsider"
    )

    assigned_client = _api_key_client_for_user(assigned_viewer, organization, workspace)
    outsider_client = _api_key_client_for_user(outsider_viewer, organization, workspace)
    base_params = {"queue_id": str(queue.id), "id": str(item.id)}

    for options in ({}, {"reserve": False}):
        resp = assigned_client.post(
            TOOL_CALL_URL,
            {
                "tool_name": "get_annotation_item_detail",
                "params": base_params | options,
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        assert resp.data["status"] is True
        [returned_label] = resp.data["result"]["data"]["labels"]
        assert returned_label["label_id"] == str(label.id)
        item.refresh_from_db()
        assert (item.reserved_by_id, item.reserved_at, item.reservation_expires_at) == (
            None,
            None,
            None,
        )

    reserve_resp = assigned_client.post(
        TOOL_CALL_URL,
        {
            "tool_name": "get_annotation_item_detail",
            "params": base_params | {"reserve": True},
        },
        format="json",
    )
    assert reserve_resp.status_code == 403, reserve_resp.data
    item.refresh_from_db()
    assert (item.reserved_by_id, item.reserved_at, item.reservation_expires_at) == (
        None,
        None,
        None,
    )

    write_resp = assigned_client.post(
        TOOL_CALL_URL,
        {
            "tool_name": "create_dashboard",
            "params": {"name": "viewer-blocked-dashboard"},
        },
        format="json",
    )
    assert write_resp.status_code == 403, write_resp.data
    assert not Dashboard.no_workspace_objects.filter(
        name="viewer-blocked-dashboard"
    ).exists()

    outsider_resp = outsider_client.post(
        TOOL_CALL_URL,
        {"tool_name": "get_annotation_item_detail", "params": base_params},
        format="json",
    )
    assert outsider_resp.status_code == 403, outsider_resp.data


async def test_legacy_null_workspace_queue_visible_only_to_default_workspace_viewer(
    organization, workspace, user, label, dataset_rows, oauth_protocol_client
):
    """Default-workspace Viewers read legacy null-workspace queues; others cannot."""

    def _seed():
        assert workspace.is_default is True
        other_workspace = Workspace.no_workspace_objects.create(
            name="Non-default workspace",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        queue, item = _create_queue_and_item(
            organization,
            workspace,
            user,
            label,
            dataset_rows,
            name="Legacy org queue",
        )
        AnnotationQueue.no_workspace_objects.filter(pk=queue.pk).update(workspace=None)
        QueueItem.no_workspace_objects.filter(pk=item.pk).update(workspace=None)
        queue.refresh_from_db()
        item.refresh_from_db()
        assert queue.workspace_id is None
        assert item.workspace_id is None

        default_viewer = _create_workspace_viewer_user(
            organization, workspace, email_prefix="legacy-default"
        )
        other_viewer = _create_workspace_viewer_user(
            organization, other_workspace, email_prefix="legacy-other"
        )
        for viewer in (default_viewer, other_viewer):
            AnnotationQueueAnnotator.objects.create(
                queue=queue, user=viewer, role="annotator", roles=["annotator"]
            )
            QueueItemAssignment.objects.create(queue_item=item, user=viewer)

        default_token, _ = generate_oauth_token(
            default_viewer.pk,
            organization.pk,
            workspace.pk,
            "legacy-client",
            "annotations",
            session_hash=default_viewer.get_session_auth_hash(),
        )
        other_token, _ = generate_oauth_token(
            other_viewer.pk,
            organization.pk,
            other_workspace.pk,
            "legacy-client",
            "annotations",
            session_hash=other_viewer.get_session_auth_hash(),
        )
        return item, default_token, other_token

    item, default_token, other_token = await sync_to_async(_seed)()
    args = {"queue_id": str(item.queue_id), "id": str(item.id)}

    async with oauth_protocol_client(token=default_token) as client:
        for options in ({}, {"reserve": False}):
            detail = await client.call_tool(
                "get_annotation_item_detail", args | options
            )
            assert not detail.isError, detail
            [returned] = detail.structuredContent["labels"]
            assert returned["label_id"] == str(label.id)
            assert await _reservation(item) == (None, None, None)

        denied_reserve = await client.call_tool(
            "get_annotation_item_detail", args | {"reserve": True}
        )
        assert denied_reserve.isError
        assert denied_reserve.structuredContent["error"]["code"] == "HTTP_403"
        assert await _reservation(item) == (None, None, None)

    async with oauth_protocol_client(token=other_token) as client:
        denied_other = await client.call_tool("get_annotation_item_detail", args)
    assert denied_other.isError
    assert denied_other.structuredContent["error"]["code"] == "HTTP_403"
    assert await _reservation(item) == (None, None, None)


@pytest.mark.parametrize(
    "environ",
    [{}, {"BASE_URL": ""}, {"BASE_URL": "   "}],
    ids=["absent", "blank", "whitespace"],
)
async def test_blank_base_url_resolves_to_deployment_default_and_absolute_discovery(
    settings, monkeypatch, auth_client, environ
):
    """Blank or whitespace BASE_URL falls back to the deployment default."""
    local_base = _resolve_base_url(environ, cloud_deployment="", is_local=False)
    assert local_base == "http://localhost:8000"
    assert _sdk_api_url(environ, local_base) == "http://localhost:8000"

    cloud_base = _resolve_base_url(environ, cloud_deployment="US", is_local=False)
    assert cloud_base == "https://api.futureagi.com"
    assert _sdk_api_url(environ, cloud_base) == "https://api.futureagi.com"

    explicit = _resolve_base_url(
        {"BASE_URL": "  https://api.example.test  "},
        cloud_deployment="",
        is_local=False,
    )
    assert explicit == "https://api.example.test"

    settings.CLOUD_DEPLOYMENT = ""
    settings.BASE_URL = local_base
    settings.FI_API_PUBLIC_URL = _sdk_api_url(environ, local_base)
    settings.MCP_SERVER_HOST = "   "
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    _reset_mcp_apps(monkeypatch)

    assert mcp_public_url() == "http://localhost:8000"
    assert absolute_mcp_public_url() == "http://localhost:8000"

    config = await sync_to_async(auth_client.get)("/mcp/config/")
    assert config.status_code == 200
    assert config.data["result"]["mcp_url"] == "http://localhost:8000/mcp"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.get_mcp_oauth_app()),
        base_url="http://localhost:8000",
    ) as oauth:
        resource = await oauth.get("/.well-known/oauth-protected-resource/mcp")
        server = await oauth.get("/.well-known/oauth-authorization-server")
    assert resource.status_code == 200
    assert resource.json()["resource"] == "http://localhost:8000/mcp"
    assert server.status_code == 200
    assert server.json()["issuer"].rstrip("/") == "http://localhost:8000"

    mcp_app.get_mcp_streamable_app()
    async with mcp_app._session_manager.run():
        challenge = await _post_initialize(None, {"Host": "localhost:8000"})
    assert challenge.status_code == 401
    metadata = "http://localhost:8000/.well-known/oauth-protected-resource/mcp"
    expected_challenge = f'Bearer resource_metadata="{metadata}"'
    assert challenge.headers["WWW-Authenticate"] == expected_challenge


async def test_non_member_viewer_denied_on_auto_assign_queue_without_assignments(
    organization, workspace, user, label, dataset_rows, oauth_protocol_client
):
    """A workspace Viewer outside an auto-assign queue cannot read its items."""

    def _seed():
        queue, item = _create_queue_and_item(
            organization,
            workspace,
            user,
            label,
            dataset_rows,
            name="Auto-assign queue",
            auto_assign=True,
        )
        viewer = _create_workspace_viewer_user(
            organization, workspace, email_prefix="auto-outsider"
        )
        token, _ = generate_oauth_token(
            viewer.pk,
            organization.pk,
            workspace.pk,
            "auto-client",
            "annotations",
            session_hash=viewer.get_session_auth_hash(),
        )
        return queue, item, viewer, token

    queue, item, viewer, token = await sync_to_async(_seed)()
    args = {"queue_id": str(queue.id), "id": str(item.id)}

    async with oauth_protocol_client(token=token) as client:
        for options in ({}, {"reserve": False}):
            denied = await client.call_tool(
                "get_annotation_item_detail", args | options
            )
            assert denied.isError
            assert denied.structuredContent["error"]["code"] == "HTTP_403"
            assert "labels" not in denied.structuredContent
            assert await _reservation(item) == (None, None, None)

    def _add_member():
        AnnotationQueueAnnotator.objects.create(
            queue=queue, user=viewer, role="annotator", roles=["annotator"]
        )

    await sync_to_async(_add_member)()

    async with oauth_protocol_client(token=token) as client:
        allowed = await client.call_tool("get_annotation_item_detail", args)
    assert not allowed.isError, allowed
    [returned] = allowed.structuredContent["labels"]
    assert returned["label_id"] == str(label.id)
    assert await _reservation(item) == (None, None, None)


async def test_viewer_completes_oauth_consent_and_reads_assigned_item(
    settings,
    monkeypatch,
    organization,
    workspace,
    user,
    label,
    dataset_rows,
    oauth_protocol_client,
):
    """A Viewer completes browser OAuth consent and uses the minted token."""
    public = "https://api.example.test"
    callback = "https://client.example.test/callback"
    settings.CLOUD_DEPLOYMENT = ""
    settings.BASE_URL = public
    settings.FI_API_PUBLIC_URL = public
    settings.FRONTEND_BASE_URL = "https://app.example.test"
    settings.MCP_SERVER_HOST = None
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    _reset_mcp_apps(monkeypatch)

    def _seed():
        queue, item = _create_queue_and_item(
            organization,
            workspace,
            user,
            label,
            dataset_rows,
            name="Consent flow queue",
        )
        viewer = _create_workspace_viewer_user(
            organization, workspace, email_prefix="oauth-viewer"
        )
        AnnotationQueueAnnotator.objects.create(
            queue=queue, user=viewer, role="annotator", roles=["annotator"]
        )
        QueueItemAssignment.objects.create(queue_item=item, user=viewer)
        return queue, item, viewer

    queue, item, viewer = await sync_to_async(_seed)()
    verifier, challenge = _pkce_pair("viewer-consent")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.get_mcp_oauth_app()),
        base_url=public,
    ) as oauth:
        registered = await oauth.post(
            "/register",
            json={
                "redirect_uris": [callback],
                "token_endpoint_auth_method": "client_secret_post",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_name": "Viewer consent client",
            },
        )
        assert registered.status_code == 201, registered.text
        client_info = registered.json()

        auth_redirect = await oauth.get(
            "/authorize",
            params={
                "client_id": client_info["client_id"],
                "redirect_uri": callback,
                "response_type": "code",
                "scope": "annotations",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "viewer-state",
            },
        )
        assert auth_redirect.status_code == 302
        [request_id] = parse_qs(urlsplit(auth_redirect.headers["location"]).query)[
            "request_id"
        ]

        def _approve_as_viewer():
            key_client = _api_key_client_for_user(viewer, organization, workspace)
            key_denied = key_client.post(
                "/mcp/oauth/approve/",
                {
                    "request_id": request_id,
                    "approved": True,
                    "selected_groups": ["annotations"],
                },
                format="json",
            )
            assert key_denied.status_code == 403, key_denied.data
            clear_workspace_context()

            signed_in_viewer = password_sign_in(viewer, workspace)
            info = signed_in_viewer.get(
                "/mcp/oauth/approve-info/", {"request_id": request_id}
            )
            assert info.status_code == 200, info.data
            return signed_in_viewer.post(
                "/mcp/oauth/approve/",
                {
                    "request_id": request_id,
                    "approved": True,
                    "selected_groups": ["annotations"],
                },
                format="json",
            )

        approval = await sync_to_async(_approve_as_viewer)()
        assert approval.status_code == 200, approval.data
        redirect_url = approval.json()["result"]["redirect_url"]
        query = parse_qs(urlsplit(redirect_url).query)
        assert query["state"] == ["viewer-state"]
        [auth_code] = query["code"]

        token_resp = await oauth.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": callback,
                "client_id": client_info["client_id"],
                "client_secret": client_info["client_secret"],
                "code_verifier": verifier,
            },
        )
        assert token_resp.status_code == 200, token_resp.text
        access_token = token_resp.json()["access_token"]

    args = {"queue_id": str(queue.id), "id": str(item.id)}
    async with oauth_protocol_client(token=access_token) as client:
        detail = await client.call_tool("get_annotation_item_detail", args)
        assert not detail.isError, detail
        [returned] = detail.structuredContent["labels"]
        assert returned["label_id"] == str(label.id)
        assert await _reservation(item) == (None, None, None)

        denied = await client.call_tool(
            "get_annotation_item_detail", args | {"reserve": True}
        )
        assert denied.isError
        assert denied.structuredContent["error"]["code"] == "HTTP_403"
        assert await _reservation(item) == (None, None, None)


async def test_soft_deleted_queue_membership_revokes_viewer_read_with_same_token(
    organization, workspace, user, label, dataset_rows, oauth_protocol_client
):
    """Soft-deleting queue membership blocks reads even while item assignment stays."""

    def _seed():
        queue, item = _create_queue_and_item(
            organization,
            workspace,
            user,
            label,
            dataset_rows,
            name="Membership revocation queue",
        )
        viewer = _create_workspace_viewer_user(
            organization, workspace, email_prefix="revoked-member"
        )
        annotator = AnnotationQueueAnnotator.objects.create(
            queue=queue, user=viewer, role="annotator", roles=["annotator"]
        )
        assignment = QueueItemAssignment.objects.create(queue_item=item, user=viewer)
        token, _ = generate_oauth_token(
            viewer.pk,
            organization.pk,
            workspace.pk,
            "member-client",
            "annotations",
            session_hash=viewer.get_session_auth_hash(),
        )
        return queue, item, annotator, assignment, token

    queue, item, annotator, assignment, token = await sync_to_async(_seed)()
    args = {"queue_id": str(queue.id), "id": str(item.id)}

    async with oauth_protocol_client(token=token) as client:
        first = await client.call_tool("get_annotation_item_detail", args)
        assert not first.isError, first
        [returned] = first.structuredContent["labels"]
        assert returned["label_id"] == str(label.id)

    def _soft_delete_membership():
        annotator.deleted = True
        annotator.save(update_fields=["deleted"])
        assert QueueItemAssignment.objects.filter(
            pk=assignment.pk, deleted=False
        ).exists()

    await sync_to_async(_soft_delete_membership)()

    async with oauth_protocol_client(token=token) as client:
        second = await client.call_tool("get_annotation_item_detail", args)
    assert second.isError
    assert second.structuredContent["error"]["code"] == "HTTP_403"
    assert "labels" not in second.structuredContent
    assert await _reservation(item) == (None, None, None)


@pytest.mark.parametrize(
    "mcp_override, allowed_url, blocked_url",
    [
        (None, API_ORIGIN_URL, DEDICATED_MCP_URL),
        (DEDICATED_MCP_URL, DEDICATED_MCP_URL, API_ORIGIN_URL),
    ],
    ids=["api-default", "dedicated-mcp-override"],
)
async def test_dedicated_mcp_address_enforces_host_and_origin_on_initialize(
    settings,
    monkeypatch,
    user,
    workspace,
    mcp_override,
    allowed_url,
    blocked_url,
):
    """Authenticated initialize accepts only the active MCP host and origin."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = API_ORIGIN_URL
    settings.MCP_SERVER_HOST = None
    if mcp_override is None:
        monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("MCP_SERVER_BASE_URL", mcp_override)
    _reset_mcp_apps(monkeypatch)

    token, _ = generate_oauth_token(
        user.pk,
        workspace.organization_id,
        workspace.pk,
        "host-check",
        "context",
        session_hash=user.get_session_auth_hash(),
    )
    bearer = f"Bearer {token}"
    allowed_host = urlsplit(allowed_url).netloc
    blocked_host = urlsplit(blocked_url).netloc

    mcp_app.get_mcp_streamable_app()
    async with mcp_app._session_manager.run():
        accepted = await _post_initialize(
            bearer, {"Host": allowed_host, "Origin": allowed_url}
        )
        wrong_host = await _post_initialize(
            bearer, {"Host": blocked_host, "Origin": allowed_url}
        )
        wrong_origin = await _post_initialize(
            bearer, {"Host": allowed_host, "Origin": blocked_url}
        )
    assert accepted.status_code == 200
    assert wrong_host.status_code == 421
    assert wrong_origin.status_code == 403


async def test_oversized_annotation_detail_is_shortened_or_a_receipt_of_the_reservation(
    organization,
    workspace,
    user,
    label,
    dataset_rows,
    oauth_protocol_client,
    protocol_client,
):
    """Oversized detail reads are shortened; committed reservations return a receipt."""

    def _seed():
        queue, item = _create_queue_and_item(
            organization,
            workspace,
            user,
            label,
            dataset_rows,
            name="Oversized detail queue",
            instructions="r" * (MAX_RESPONSE_BYTES + 4096),
        )
        viewer = _create_workspace_viewer_user(
            organization, workspace, email_prefix="oversized-viewer"
        )
        AnnotationQueueAnnotator.objects.create(
            queue=queue, user=viewer, role="annotator", roles=["annotator"]
        )
        QueueItemAssignment.objects.create(queue_item=item, user=viewer)
        token, _ = generate_oauth_token(
            viewer.pk,
            organization.pk,
            workspace.pk,
            "oversized-client",
            "annotations",
            session_hash=viewer.get_session_auth_hash(),
        )
        return queue, item, token

    queue, item, token = await sync_to_async(_seed)()
    args = {"queue_id": str(queue.id), "id": str(item.id)}

    async with oauth_protocol_client(token=token) as client:
        for options in ({}, {"reserve": False}):
            oversized_read = await client.call_tool(
                "get_annotation_item_detail", args | options
            )
            assert not oversized_read.isError, oversized_read
            answer = oversized_read.structuredContent
            assert len(json.dumps(answer).encode()) <= MAX_RESPONSE_BYTES
            assert answer["item"]["id"] == str(item.id)
            assert "/queue/instructions" in answer["_mcp"]["shortened_text"]
            assert "http_status" not in answer["_mcp"]
            assert await _reservation(item) == (None, None, None)

    async with protocol_client() as client:
        reserved = await client.call_tool(
            "get_annotation_item_detail", args | {"reserve": True}
        )
    assert not reserved.isError, reserved
    assert reserved.structuredContent["_mcp"]["truncated"] is True
    assert reserved.structuredContent["_mcp"]["http_status"] == 200
    owner, start, expiry = await _reservation(item)
    assert owner == user.pk
    assert start is not None and expiry > start
