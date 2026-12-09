"""A read-only (observe:read) API key never opens an MCP session."""

from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async

from accounts.tests.personal_keys import personal_key_for
from mcp_server.tests.test_streamable_transport import _post_initialize

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


async def test_streamable_http_refuses_a_read_only_api_key(user, workspace):
    credentials = await sync_to_async(personal_key_for)(
        user,
        user.organization,
        name="MCP read-only key",
        api_key=f"mcp-read-{uuid4().hex}",
        secret_key=uuid4().hex,
        workspace=workspace,
        scope="observe:read",
    )

    response = await _post_initialize(
        None,
        extra_headers={
            "X-Api-Key": credentials.api_key,
            "X-Secret-Key": credentials.secret_key,
        },
    )

    assert response.status_code == 403
    body = response.json()
    assert body["error"] == "insufficient_scope"
    assert body["code"] == "api_key_scope_refused"
