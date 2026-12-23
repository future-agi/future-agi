"""Tests for feedback_run_scope and EvaluationRunner feedback workspace binding."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import DatabaseError

from model_hub.utils.feedback_run_scope import (
    STARTED_BY_PERSON,
    STARTED_BY_SCHEDULE,
    default_workspace_id,
    feedback_workspace_for_run,
)
from model_hub.views.eval_runner import EvaluationRunner


def test_feedback_workspace_for_person_matches_target_and_refuses_mismatch():
    assert (
        feedback_workspace_for_run(
            "org-1",
            "ws-1",
            started_by=STARTED_BY_PERSON,
            workspace_id="ws-1",
        )
        == "ws-1"
    )
    assert (
        feedback_workspace_for_run(
            "org-1",
            "ws-1",
            started_by=STARTED_BY_PERSON,
            workspace_id="ws-2",
        )
        is None
    )
    assert (
        feedback_workspace_for_run(
            "org-1",
            "ws-1",
            started_by=STARTED_BY_PERSON,
            workspace_id=None,
        )
        is None
    )
    assert (
        feedback_workspace_for_run(
            None,
            "ws-1",
            started_by=STARTED_BY_PERSON,
            workspace_id="ws-1",
        )
        is None
    )


def test_feedback_workspace_for_null_target_requires_default_workspace(monkeypatch):
    monkeypatch.setattr(
        "model_hub.utils.feedback_run_scope.default_workspace_id",
        lambda org_id: "ws-default" if org_id == "org-1" else None,
    )

    assert (
        feedback_workspace_for_run(
            "org-1",
            None,
            started_by=STARTED_BY_PERSON,
            workspace_id="ws-default",
        )
        == "ws-default"
    )
    assert (
        feedback_workspace_for_run(
            "org-1",
            None,
            started_by=STARTED_BY_PERSON,
            workspace_id="ws-private",
        )
        is None
    )
    assert (
        feedback_workspace_for_run(
            "org-1",
            None,
            started_by=STARTED_BY_SCHEDULE,
            workspace_id=None,
        )
        == "ws-default"
    )
    assert (
        feedback_workspace_for_run(
            "org-1",
            None,
            started_by=STARTED_BY_SCHEDULE,
            workspace_id="ws-private",
        )
        is None
    )


def test_feedback_workspace_for_schedule_uses_metric_workspace_or_default(monkeypatch):
    monkeypatch.setattr(
        "model_hub.utils.feedback_run_scope.default_workspace_id",
        lambda org_id: "ws-default",
    )

    assert (
        feedback_workspace_for_run(
            "org-1",
            "ws-private",
            started_by=STARTED_BY_SCHEDULE,
            workspace_id="ws-private",
        )
        == "ws-private"
    )
    assert (
        feedback_workspace_for_run(
            "org-1",
            "ws-default",
            started_by=STARTED_BY_SCHEDULE,
            workspace_id=None,
        )
        == "ws-default"
    )
    assert (
        feedback_workspace_for_run(
            "org-1",
            "ws-private",
            started_by=STARTED_BY_SCHEDULE,
            workspace_id=None,
        )
        is None
    )


def test_feedback_workspace_for_run_rejects_unknown_starter():
    with pytest.raises(ValueError, match="unknown run starter"):
        feedback_workspace_for_run(
            "org-1",
            "ws-1",
            started_by="ambient",
            workspace_id="ws-1",
        )


def test_default_workspace_id_fails_closed_on_lookup_error(monkeypatch):
    class _BrokenWorkspace:
        class no_workspace_objects:
            @staticmethod
            def filter(**kwargs):
                raise DatabaseError("db unavailable")

    monkeypatch.setattr("accounts.models.workspace.Workspace", _BrokenWorkspace)
    assert default_workspace_id("org-1") is None
    assert default_workspace_id(None) is None


def test_eval_runner_honors_explicit_none_feedback_workspace_without_querying(
    monkeypatch,
):
    emb_factory = Mock()
    monkeypatch.setattr("model_hub.views.eval_runner.EmbeddingManager", emb_factory)

    runner = EvaluationRunner(
        user_eval_metric_id=None,
        format_output=True,
        organization_id="org-1",
        workspace_id="ws-1",
        feedback_workspace_id=None,
    )
    runner.eval_template = SimpleNamespace(id="tpl-1")

    assert runner.get_few_shot_examples(["q"], ["prompt"]) == []
    emb_factory.assert_not_called()


def test_eval_runner_metric_binding_passes_scheduled_workspace_and_refuses_mismatch(
    monkeypatch,
):
    manager = Mock()
    manager.retrieve_avg_rag_based_examples.return_value = []
    monkeypatch.setattr("model_hub.views.eval_runner.EmbeddingManager", lambda: manager)

    good_dataset = SimpleNamespace(organization_id="org-1", workspace_id="ws-1")
    good_metric = SimpleNamespace(
        id="metric-1",
        organization_id="org-1",
        workspace_id="ws-1",
        dataset=good_dataset,
    )
    runner = EvaluationRunner(
        user_eval_metric_id="metric-1",
        format_output=True,
        organization_id="org-1",
        workspace_id="ws-1",
    )
    runner.eval_template = SimpleNamespace(id="tpl-1")
    runner.user_eval_metric = good_metric
    runner.dataset = good_dataset

    runner.get_few_shot_examples(["q"], ["prompt"])
    manager.retrieve_avg_rag_based_examples.assert_called_once_with(
        eval_id="tpl-1",
        inputs=["q"],
        input_cols=["prompt"],
        organization_id="org-1",
        workspace_id="ws-1",
    )

    # Cross-workspace mismatch between metric and dataset must be refused.
    manager.reset_mock()
    mismatched_dataset = SimpleNamespace(organization_id="org-1", workspace_id="ws-2")
    bad_metric = SimpleNamespace(
        id="metric-2",
        organization_id="org-1",
        workspace_id="ws-1",
        dataset=mismatched_dataset,
    )
    bad_runner = EvaluationRunner(
        user_eval_metric_id="metric-2",
        format_output=True,
        organization_id="org-1",
        workspace_id="ws-1",
    )
    bad_runner.eval_template = SimpleNamespace(id="tpl-1")
    bad_runner.user_eval_metric = bad_metric

    assert bad_runner.get_few_shot_examples(["q"], ["prompt"]) == []
    manager.retrieve_avg_rag_based_examples.assert_not_called()
