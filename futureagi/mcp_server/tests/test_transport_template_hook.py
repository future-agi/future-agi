"""Opening a prompt template is the tool-call route's only skip of the write check."""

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
OPEN_TEMPLATE = "get_prompt_template"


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


def test_only_opening_a_template_skips_the_write_check():
    others = [tool.name for tool in registry.list_all() if tool.name != OPEN_TEMPLATE]
    assert registry.get(OPEN_TEMPLATE) is not None
    assert others
    assert _is_workspace_write(_call_for(OPEN_TEMPLATE)) is False

    skipped = [name for name in others if not _is_workspace_write(_call_for(name))]
    assert skipped == []


@pytest.mark.parametrize(
    "body",
    [
        {"tool_name": OPEN_TEMPLATE.upper()},
        {"tool_name": f" {OPEN_TEMPLATE} "},
        {"tool_name": [OPEN_TEMPLATE]},
        {"params": {"tool_name": OPEN_TEMPLATE}},
        [{"tool_name": OPEN_TEMPLATE}],
        OPEN_TEMPLATE,
    ],
    ids=["upper-case", "padded", "list-name", "nested", "list-body", "string-body"],
)
def test_a_near_miss_body_keeps_the_write_check(body):
    assert _is_workspace_write(_tool_call(json.dumps(body))) is True


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (json.dumps({"tool_name": OPEN_TEMPLATE})[:-1], "application/json"),
        (json.dumps({"tool_name": OPEN_TEMPLATE}), "text/plain"),
    ],
    ids=["malformed-json", "unparsed-content-type"],
)
def test_an_unreadable_body_keeps_the_write_check(body, content_type):
    assert _is_workspace_write(_tool_call(body, content_type)) is True


def test_a_viewer_may_open_a_template_and_nothing_else(reader_auth):
    auth, user, workspace, _ = reader_auth
    request = _call_for(OPEN_TEMPLATE)
    assert auth.authenticate(request) == (user, "fixture-token")
    assert request.workspace is workspace

    malformed = json.dumps({"tool_name": OPEN_TEMPLATE})[:-1]
    for refused in (_call_for("create_prompt_template"), _tool_call(malformed)):
        with pytest.raises(PermissionDenied, match="Write access denied"):
            auth.authenticate(refused)


def test_opening_a_template_still_needs_access_to_the_workspace(reader_auth):
    # The skip comes after the tenant check, never in place of it.
    auth, _, _, access = reader_auth
    access.return_value = False
    with pytest.raises(PermissionDenied, match="Access denied to this workspace"):
        auth.authenticate(_call_for(OPEN_TEMPLATE))
