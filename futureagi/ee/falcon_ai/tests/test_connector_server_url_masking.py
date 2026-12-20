"""Real HTTP tests for masking credentials embedded in MCP connector URLs.

``GET /falcon-ai/mcp-connectors/``, ``GET /falcon-ai/mcp-connectors/{id}/``,
and create/update responses must mask credentials embedded in ``server_url``
(userinfo, credential query/fragment parameters, and path-embedded keys) while
leaving clean URLs and stored database values intact.
"""

import socket

import pytest
from rest_framework import status

from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from ee.falcon_ai.models import MCPConnector
from tfc.tests.sign_in import password_sign_in
from tfc.utils import ssrf_guard

LIST_URL = "/falcon-ai/mcp-connectors/"
PUBLIC_IP = "93.184.216.34"
TEST_HOSTS = frozenset({"mcp.example.com", "mcp.example.net"})


def _detail_url(connector_id):
    return f"{LIST_URL}{connector_id}/"


@pytest.fixture(autouse=True)
def _public_test_dns(monkeypatch):
    """Resolve synthetic documentation hosts to a public IP without network."""
    real_getaddrinfo = ssrf_guard.socket.getaddrinfo

    def _getaddrinfo(host, port, *args, **kwargs):
        if host in TEST_HOSTS:
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    (PUBLIC_IP, port or 0),
                )
            ]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", _getaddrinfo)


@pytest.mark.django_db
class TestMCPConnectorServerUrlMasking:
    @pytest.mark.parametrize(
        ("raw_url", "expected_masked", "hidden_values"),
        [
            pytest.param(
                "https://alice:top-secret-pw@mcp.example.com/mcp",
                f"https://{ENCRYPTED_SENTINEL}@mcp.example.com/mcp",
                ("alice", "top-secret-pw"),
                id="userinfo_user_and_password",
            ),
            pytest.param(
                "https://ghp_userinfo_secret@mcp.example.com/mcp",
                f"https://{ENCRYPTED_SENTINEL}@mcp.example.com/mcp",
                ("ghp_userinfo_secret",),
                id="userinfo_token_only",
            ),
            pytest.param(
                "https://mcp.example.com/mcp?api_key=sk_query_secret_99&region=us",
                f"https://mcp.example.com/mcp?api_key={ENCRYPTED_SENTINEL}&region=us",
                ("sk_query_secret_99",),
                id="query_api_key_keeps_non_secret_param",
            ),
            pytest.param(
                "https://mcp.example.com/mcp"
                "?token=tok_secret_1&auth=bearer_secret_2#secret=frag_secret_3",
                "https://mcp.example.com/mcp"
                f"?token={ENCRYPTED_SENTINEL}&auth={ENCRYPTED_SENTINEL}"
                f"#secret={ENCRYPTED_SENTINEL}",
                ("tok_secret_1", "bearer_secret_2", "frag_secret_3"),
                id="query_and_fragment_secrets",
            ),
            pytest.param(
                "https://mcp.example.com/mcp/sk_live_0123456789abcdef",
                f"https://mcp.example.com/mcp/{ENCRYPTED_SENTINEL}",
                ("sk_live_0123456789abcdef",),
                id="path_embedded_key",
            ),
        ],
    )
    def test_list_and_detail_mask_embedded_url_credentials(
        self,
        organization,
        workspace,
        user,
        raw_url,
        expected_masked,
        hidden_values,
    ):
        connector = MCPConnector.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            name="Secret URL Connector",
            server_url=raw_url,
            transport="streamable_http",
            auth_type="none",
        )
        client = password_sign_in(user, workspace)

        list_resp = client.get(LIST_URL)
        assert list_resp.status_code == status.HTTP_200_OK, list_resp.data
        results = list_resp.data["results"]
        assert len(results) == 1
        assert results[0]["id"] == str(connector.id)
        assert results[0]["server_url"] == expected_masked
        list_body = list_resp.content.decode()
        for secret in hidden_values:
            assert secret not in list_body

        detail_resp = client.get(_detail_url(connector.id))
        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.data
        assert detail_resp.data["result"]["id"] == str(connector.id)
        assert detail_resp.data["result"]["server_url"] == expected_masked
        detail_body = detail_resp.content.decode()
        for secret in hidden_values:
            assert secret not in detail_body

        # Stored DB URL stays intact for outbound connector calls.
        connector.refresh_from_db()
        assert connector.server_url == raw_url

    def test_create_and_patch_responses_mask_url_credentials_while_storing_raw_url(
        self,
        workspace,
        user,
    ):
        client = password_sign_in(user, workspace)
        create_url = "https://mcp.example.com/mcp?api_key=sk_create_42&mode=read"
        expected_create_masked = (
            f"https://mcp.example.com/mcp?api_key={ENCRYPTED_SENTINEL}&mode=read"
        )

        create_resp = client.post(
            LIST_URL,
            {
                "name": "Query Auth MCP",
                "server_url": create_url,
                "transport": "streamable_http",
                "auth_type": "none",
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        connector_id = create_resp.data["result"]["id"]
        assert create_resp.data["result"]["server_url"] == expected_create_masked
        assert "sk_create_42" not in create_resp.content.decode()

        connector = MCPConnector.no_workspace_objects.get(pk=connector_id)
        assert connector.server_url == create_url

        rename_resp = client.patch(
            _detail_url(connector_id),
            {"name": "Renamed Query Auth MCP"},
            format="json",
        )
        assert rename_resp.status_code == status.HTTP_200_OK, rename_resp.data
        assert rename_resp.data["result"]["server_url"] == expected_create_masked
        assert "sk_create_42" not in rename_resp.content.decode()

        detail = client.get(_detail_url(connector_id))
        assert detail.status_code == status.HTTP_200_OK
        displayed_url = detail.data["result"]["server_url"]
        assert displayed_url == expected_create_masked
        echoed = client.patch(
            _detail_url(connector_id),
            {"name": "Updated display name", "server_url": displayed_url},
            format="json",
        )
        assert echoed.status_code == status.HTTP_200_OK, echoed.data
        assert echoed.data["result"]["server_url"] == displayed_url
        connector.refresh_from_db()
        assert connector.name == "Updated display name"
        assert connector.server_url == create_url

        updated_url = "https://mcp.example.net/mcp?token=tok_patch_77"
        masked_updated = f"https://mcp.example.net/mcp?token={ENCRYPTED_SENTINEL}"
        update_resp = client.patch(
            _detail_url(connector_id),
            {"server_url": updated_url},
            format="json",
        )
        assert update_resp.status_code == status.HTTP_200_OK, update_resp.data
        assert update_resp.data["result"]["server_url"] == masked_updated
        assert "tok_patch_77" not in update_resp.content.decode()

        connector.refresh_from_db()
        assert connector.server_url == updated_url

    def test_patch_with_edited_masked_url_is_refused(self, workspace, user):
        client = password_sign_in(user, workspace)
        create_url = "https://mcp.example.com/mcp?api_key=sk_x&mode=read"
        create_resp = client.post(
            LIST_URL,
            {
                "name": "Masked Edit MCP",
                "server_url": create_url,
                "transport": "streamable_http",
                "auth_type": "none",
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        connector_id = create_resp.data["result"]["id"]

        detail = client.get(_detail_url(connector_id))
        assert detail.status_code == status.HTTP_200_OK, detail.data
        displayed_url = detail.data["result"]["server_url"]
        assert ENCRYPTED_SENTINEL in displayed_url

        edited = displayed_url.replace("mode=read", "mode=write")
        resp = client.patch(
            _detail_url(connector_id),
            {"name": "Renamed Masked Edit MCP", "server_url": edited},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.data

        connector = MCPConnector.no_workspace_objects.get(pk=connector_id)
        assert connector.server_url == create_url
        assert connector.name == "Masked Edit MCP"

    @pytest.mark.parametrize(
        "clean_url",
        [
            "https://mcp.example.com/mcp",
            "https://mcp.example.com/v2/mcp?region=us",
        ],
    )
    def test_clean_server_urls_are_returned_unchanged(
        self,
        organization,
        workspace,
        user,
        clean_url,
    ):
        connector = MCPConnector.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            name="Clean URL Connector",
            server_url=clean_url,
            transport="streamable_http",
            auth_type="none",
        )
        client = password_sign_in(user, workspace)

        list_resp = client.get(LIST_URL)
        assert list_resp.status_code == status.HTTP_200_OK, list_resp.data
        assert list_resp.data["results"][0]["server_url"] == clean_url

        detail_resp = client.get(_detail_url(connector.id))
        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.data
        assert detail_resp.data["result"]["server_url"] == clean_url
