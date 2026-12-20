"""Unit tests verifying workspace-scoped RunTest lookups and 404 responses."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db.models import Q
from django.http import Http404

from simulate.models import RunTest
from simulate.views.chat_simulation import RunTestChatExecutionView
from simulate.views.prompt_simulation import (
    ExecutePromptSimulationView,
    PromptSimulationDetailView,
)
from simulate.views.run_test import (
    AddEvalConfigView,
    RunTestDeleteView,
    RunTestDetailView,
    TestExecutionBulkDeleteView,
    UpdateEvalConfigView,
)

RT_MOD = "simulate.views.run_test"
CHAT_MOD = "simulate.views.chat_simulation"
PROMPT_MOD = "simulate.views.prompt_simulation"


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _fake_request() -> SimpleNamespace:
    org = SimpleNamespace(id=uuid4())
    return SimpleNamespace(
        organization=org,
        user=SimpleNamespace(id=uuid4(), organization=org),
        validated_data={},
        data={},
    )


def test_run_test_detail_delete_passes_workspace_filter_and_returns_404() -> None:
    ws_q = Q(workspace_id=uuid4())
    seen: list[tuple[object, ...]] = []

    def fake_get(model, *args, **kwargs):
        seen.append((model, *args))
        raise Http404

    with (
        patch(f"{RT_MOD}.run_test_workspace_filter", return_value=ws_q),
        patch(f"{RT_MOD}.get_object_or_404", side_effect=fake_get),
    ):
        resp = _unwrap(RunTestDetailView.delete)(
            RunTestDetailView(), _fake_request(), uuid4()
        )

    assert resp.status_code == 404
    assert seen == [(RunTest, ws_q)]


def test_run_test_bulk_delete_and_delete_pass_workspace_filter_and_return_404() -> (
    None
):
    ws_q = Q(workspace_id=uuid4())
    seen: list[tuple[object, ...]] = []

    def fake_get(model, *args, **kwargs):
        seen.append((model, *args))
        raise Http404

    with (
        patch(f"{RT_MOD}.run_test_workspace_filter", return_value=ws_q),
        patch(f"{RT_MOD}.get_object_or_404", side_effect=fake_get),
    ):
        resp_bulk = _unwrap(TestExecutionBulkDeleteView.post)(
            TestExecutionBulkDeleteView(), _fake_request(), uuid4()
        )
        resp_del = _unwrap(RunTestDeleteView.delete)(
            RunTestDeleteView(), _fake_request(), uuid4()
        )

    assert resp_bulk.status_code == 404
    assert resp_del.status_code == 404
    assert seen == [(RunTest, ws_q), (RunTest, ws_q)]


def test_eval_config_views_pass_workspace_filter_and_return_404_not_500() -> None:
    ws_q = Q(workspace_id=uuid4())
    seen: list[tuple[object, ...]] = []

    def fake_get(model, *args, **kwargs):
        seen.append((model, *args))
        raise Http404

    with (
        patch(f"{RT_MOD}.run_test_workspace_filter", return_value=ws_q),
        patch(f"{RT_MOD}.get_object_or_404", side_effect=fake_get),
    ):
        resp_add = _unwrap(AddEvalConfigView.post)(
            AddEvalConfigView(), _fake_request(), uuid4()
        )
        resp_upd = _unwrap(UpdateEvalConfigView.post)(
            UpdateEvalConfigView(), _fake_request(), uuid4(), uuid4()
        )

    assert resp_add.status_code == 404
    assert resp_upd.status_code == 404
    assert seen == [(RunTest, ws_q), (RunTest, ws_q)]


def test_chat_execution_view_passes_workspace_filter_and_returns_404() -> None:
    ws_q = Q(workspace_id=uuid4())
    seen: list[tuple[object, ...]] = []

    def fake_get(model, *args, **kwargs):
        seen.append((model, *args))
        raise Http404

    with (
        patch(f"{CHAT_MOD}.run_test_workspace_filter", return_value=ws_q),
        patch(f"{CHAT_MOD}.get_object_or_404", side_effect=fake_get),
    ):
        resp = _unwrap(RunTestChatExecutionView.post)(
            RunTestChatExecutionView(), _fake_request(), uuid4()
        )

    assert resp.status_code == 404
    assert seen == [(RunTest, ws_q)]


def test_prompt_simulation_patch_and_delete_pass_workspace_filter_and_404() -> None:
    ws_q = Q(workspace_id=uuid4())
    seen_run_test: list[tuple[object, ...]] = []

    def fake_get(model, *args, **kwargs):
        if model is RunTest:
            seen_run_test.append((model, *args))
            raise Http404
        return SimpleNamespace(id=uuid4())

    with (
        patch(f"{PROMPT_MOD}.run_test_workspace_filter", return_value=ws_q),
        patch(f"{PROMPT_MOD}.get_object_or_404", side_effect=fake_get),
    ):
        resp_patch = _unwrap(PromptSimulationDetailView.patch)(
            PromptSimulationDetailView(), _fake_request(), uuid4(), uuid4()
        )
        resp_delete = _unwrap(PromptSimulationDetailView.delete)(
            PromptSimulationDetailView(), _fake_request(), uuid4(), uuid4()
        )

    assert resp_patch.status_code == 404
    assert resp_delete.status_code == 404
    assert seen_run_test == [(RunTest, ws_q), (RunTest, ws_q)]


def test_execute_prompt_simulation_passes_workspace_filter_and_returns_404() -> None:
    ws_q = Q(workspace_id=uuid4())
    seen_run_test: list[tuple[object, ...]] = []

    def fake_get(model, *args, **kwargs):
        if model is RunTest:
            seen_run_test.append((model, *args))
            raise Http404
        return SimpleNamespace(id=uuid4())

    with (
        patch(f"{PROMPT_MOD}.run_test_workspace_filter", return_value=ws_q),
        patch(f"{PROMPT_MOD}.get_object_or_404", side_effect=fake_get),
    ):
        resp = _unwrap(ExecutePromptSimulationView.post)(
            ExecutePromptSimulationView(), _fake_request(), uuid4(), uuid4()
        )

    assert resp.status_code == 404
    assert seen_run_test == [(RunTest, ws_q)]
