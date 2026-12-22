"""Tests for authenticated request organization scoping in simulate views."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from simulate.views import agent_definition, chat_simulation, run_test

VIEWS_DIR = Path(__file__).resolve().parents[1] / "views"
_FACTORY = APIRequestFactory()


@pytest.mark.parametrize(
    "filename",
    ["chat_simulation.py", "agent_definition.py", "run_test.py"],
)
def test_simulate_views_have_no_user_organization_fallback(filename):
    source = (VIEWS_DIR / filename).read_text(encoding="utf-8")
    assert "user.organization" not in source


def _make_request(
    method: str = "get",
    *,
    data: dict | None = None,
    explicit_none: bool = False,
    **extra,
) -> Request:
    user = SimpleNamespace(
        id="user-1",
        is_authenticated=True,
        organization=SimpleNamespace(id="legacy-user-org", pk="legacy-user-org"),
    )
    factory_fn = getattr(_FACTORY, method.lower())
    wsgi_req = (
        factory_fn("/", data=data, format="json")
        if data is not None
        else factory_fn("/")
    )
    req = Request(wsgi_req, parsers=[JSONParser()])
    req._user = user
    if explicit_none:
        req.organization = None
    for key, value in extra.items():
        setattr(req, key, value)
    return req


@pytest.mark.parametrize("explicit_none", [False, True])
def test_chat_simulation_views_refuse_unbound_request_organization(explicit_none):
    get_req = _make_request("get", explicit_none=explicit_none)
    post_req = _make_request("post", data={}, explicit_none=explicit_none)

    with patch(
        "simulate.views.chat_simulation.RunTest.no_workspace_objects.filter"
    ) as qs:
        resp = chat_simulation.RunTestNameView().get(get_req, run_test_name="demo")
    assert resp.status_code == 404
    qs.assert_not_called()

    resp_exec = chat_simulation.RunTestChatExecutionView().post(
        post_req, run_test_id="rt-1"
    )
    assert resp_exec.status_code == 404

    resp_batch = chat_simulation.TestExecutionChatBatchView().post(
        post_req, test_execution_id="exec-1"
    )
    assert resp_batch.status_code == 404

    resp_send = chat_simulation.ChatSendMessageView().post(
        post_req, call_execution_id="call-1"
    )
    assert resp_send.status_code == 404

    with patch("simulate.views.chat_simulation.RunTest.objects.get") as mock_get:
        resp_sdk = chat_simulation.ChatSDKCodeView().get(get_req, run_test_id="rt-1")
    assert resp_sdk.status_code == 400
    mock_get.assert_not_called()


@pytest.mark.parametrize("explicit_none", [False, True])
def test_agent_definition_views_refuse_unbound_request_organization(explicit_none):
    bulk_del_req = _make_request(
        "delete",
        data={"agent_ids": [str(uuid4())]},
        explicit_none=explicit_none,
    )
    create_req = _make_request(
        "post",
        data={
            "agent_name": "demo",
            "agent_type": "text",
            "commit_message": "init",
        },
        explicit_none=explicit_none,
    )
    edit_req = _make_request("put", data={}, explicit_none=explicit_none)
    del_req = _make_request("delete", explicit_none=explicit_none)

    with patch("simulate.views.agent_definition.delete_agents") as mock_delete:
        resp_bulk = agent_definition.AgentDefinitionView().delete(bulk_del_req)
    assert resp_bulk.status_code == 404
    mock_delete.assert_not_called()

    with patch(
        "simulate.views.agent_definition.validate_agent_knowledge_base"
    ) as mock_kb:
        resp_create = agent_definition.CreateAgentDefinitionView().post(create_req)
    assert resp_create.status_code == 404
    mock_kb.assert_not_called()

    with patch("simulate.views.agent_definition.lock_request_agent") as mock_lock:
        resp_edit = agent_definition.EditAgentDefinitionView().put(edit_req, "agent-1")
    assert resp_edit.status_code == 404
    mock_lock.assert_not_called()

    with patch(
        "simulate.views.agent_definition.AgentDefinition.objects.get"
    ) as mock_get:
        resp_del = agent_definition.DeleteAgentDefinitionView().delete(
            del_req, "agent-1"
        )
    assert resp_del.status_code == 404
    mock_get.assert_not_called()

    viewset = agent_definition.AgentDefinitionOperationsViewSet()
    viewset.request = del_req
    serializer = MagicMock()
    with pytest.raises(PermissionDenied):
        viewset.perform_create(serializer)
    serializer.save.assert_not_called()


@pytest.mark.parametrize("explicit_none", [False, True])
def test_run_test_views_refuse_unbound_request_organization(explicit_none):
    req = _make_request("get", explicit_none=explicit_none)

    resp_list = run_test.RunTestListView().get(req)
    assert resp_list.status_code == 404

    with patch("simulate.views.run_test.get_object_or_404") as mock_get:
        resp_detail = run_test.RunTestDetailView().get(req, "rt-1")
        resp_summary = run_test.RunTestEvalSummaryView().get(req, "rt-1")
        resp_opt = run_test.TestExecutionOptimiserAnalysisView().get(req, "exec-1")
    assert resp_detail.status_code == 404
    assert resp_summary.status_code == 404
    assert resp_opt.status_code == 404
    mock_get.assert_not_called()


def test_bound_authenticated_request_scope_passes_organization_guard():
    scoped_org = SimpleNamespace(id="scoped-org", pk="scoped-org")
    agent_id = uuid4()
    req = _make_request(
        "delete",
        data={"agent_ids": [str(agent_id)]},
        _authenticated_request_scope=(scoped_org, None),
    )
    with patch(
        "simulate.views.agent_definition.delete_agents",
        return_value=(1, 1, []),
    ) as mock_delete:
        resp = agent_definition.AgentDefinitionView().delete(req)
    assert resp.status_code == 200
    mock_delete.assert_called_once_with(scoped_org, [agent_id])
