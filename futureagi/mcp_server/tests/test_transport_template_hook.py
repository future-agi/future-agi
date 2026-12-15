"""The tool-call route skips the outer write check for every tool.

Each tool call is a POST whether it reads or writes, so authentication no
longer judges the call by its method. The write check runs on the resolved
inner route inside ``executor.execute_sync`` instead; see
``test_transport_viewer_access.py`` for the viewer read and write cases and the
catalog check that every write tool reaches it. The tenant check still runs
here first.
"""

import json

import pytest
from django.urls import resolve
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.authentication import _is_workspace_write
from accounts.tests.test_rbac_regressions import reader_auth as reader_auth
from mcp_server.generated_registry import registry

TOOL_CALL_URL = "/mcp/internal/tool-call/"


def _tool_call(body, content_type="application/json"):
    """The tool-call POST as authentication sees it, before the view parses it."""
    raw = APIRequestFactory().generic(
        "POST",
        TOOL_CALL_URL,
        body,
        content_type=content_type,
        HTTP_AUTHORIZATION="Bearer offline-fixture",
    )
    raw.resolver_match = resolve(TOOL_CALL_URL)
    return Request(raw, parsers=[JSONParser()])


def _call_for(tool_name):
    return _tool_call(json.dumps({"tool_name": tool_name, "params": {}}))


def test_no_tool_call_takes_the_outer_write_check():
    names = [tool.name for tool in registry.list_all()]
    assert names

    checked = [name for name in names if _is_workspace_write(_call_for(name))]
    assert checked == []


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (json.dumps({"tool_name": "get_prompt_template"})[:-1], "application/json"),
        (json.dumps({"tool_name": "get_prompt_template"}), "text/plain"),
    ],
    ids=["malformed-json", "unparsed-content-type"],
)
def test_the_skip_does_not_read_the_body(body, content_type):
    # The view rejects these bodies itself before any tool runs.
    assert _is_workspace_write(_tool_call(body, content_type)) is False


def test_a_viewer_passes_authentication_for_any_tool(reader_auth):
    # The inner route refuses a viewer's write; authentication only sets the
    # workspace for the view.
    auth, user, workspace, _ = reader_auth
    for tool_name in ("get_prompt_template", "create_prompt_template"):
        request = _call_for(tool_name)
        assert auth.authenticate(request) == (user, "fixture-token")
        assert request.workspace is workspace


def test_a_tool_call_still_needs_access_to_the_workspace(reader_auth):
    # The skip comes after the tenant check, never in place of it.
    auth, _, _, access = reader_auth
    access.return_value = False
    for tool_name in ("get_prompt_template", "create_prompt_template"):
        with pytest.raises(PermissionDenied, match="Access denied to this workspace"):
            auth.authenticate(_call_for(tool_name))
