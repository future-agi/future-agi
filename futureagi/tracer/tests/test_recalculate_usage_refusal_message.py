"""Behavioral unit tests for billing refusal messages on eval-task Recalculate."""

from __future__ import annotations

import ast
import importlib
import sys
import types
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUN_ENTRY_PATH = _REPO_ROOT / "tracer" / "services" / "eval_tasks" / "run_entry.py"
_OBS_SPAN_PATH = _REPO_ROOT / "tracer" / "views" / "observation_span.py"


class _StubEvalEntryStatus:
    COMPLETED = "completed"
    ERRORED = "errored"
    SKIPPED = "skipped"
    RUNNING = "running"


class _NoopLogger:
    def info(self, *_a: Any, **_kw: Any) -> None:
        pass

    def exception(self, *_a: Any, **_kw: Any) -> None:
        pass


def _load_run_entry_helpers() -> tuple[str, Any]:
    with suppress(Exception):
        from django.conf import settings

        if settings.configured:
            mod = importlib.import_module("tracer.services.eval_tasks.run_entry")
            return mod.USAGE_LIMIT_SKIP, mod.usage_limit_refusal_message

    tree = ast.parse(_RUN_ENTRY_PATH.read_text(encoding="utf-8"))
    nodes: list[ast.stmt] = [
        ast.ImportFrom(
            module="__future__", names=[ast.alias(name="annotations")], level=0
        )
    ]
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "USAGE_LIMIT_SKIP"
        ):
            nodes.append(node)
        elif (
            isinstance(node, ast.FunctionDef)
            and node.name == "usage_limit_refusal_message"
        ):
            nodes.append(node)
    mod_ast = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(mod_ast)
    ns: dict[str, Any] = {}
    exec(compile(mod_ast, str(_RUN_ENTRY_PATH), "exec"), ns)  # noqa: S102
    assert "usage_limit_refusal_message" in ns, (
        "usage_limit_refusal_message not found in run_entry.py"
    )
    return ns["USAGE_LIMIT_SKIP"], ns["usage_limit_refusal_message"]


def _load_recompute_runtime(
    *,
    run_entry_fn: Any,
    abandon_fn: Any,
    eval_logger_cls: Any,
) -> dict[str, Any]:
    with suppress(Exception):
        from django.conf import settings

        if settings.configured:
            obs_mod = importlib.import_module("tracer.views.observation_span")
            run_mod = importlib.import_module("tracer.services.eval_tasks.run_entry")
            return {
                "django": True,
                "obs_mod": obs_mod,
                "run_mod": run_mod,
                "EvalEntryStatus": obs_mod.EvalEntryStatus,
                "RESTORED": obs_mod.RESTORED,
                "LEFT_RETIRED": obs_mod.LEFT_RETIRED,
                "HANDED_TO_TASK": obs_mod.HANDED_TO_TASK,
                "_RecalculateLeftNoResult": obs_mod._RecalculateLeftNoResult,
                "_LEFT_NO_RESULT_MESSAGES": obs_mod._LEFT_NO_RESULT_MESSAGES,
                "_recompute_task_result": obs_mod._recompute_task_result,
            }

    usage_limit_skip, refusal_message_fn = _load_run_entry_helpers()
    tree = ast.parse(_OBS_SPAN_PATH.read_text(encoding="utf-8"))
    wanted_names = {
        "_RecalculateLeftNoResult",
        "_LEFT_NO_RESULT_MESSAGES",
        "_recompute_task_result",
    }
    nodes: list[ast.stmt] = [
        ast.ImportFrom(
            module="__future__", names=[ast.alias(name="annotations")], level=0
        )
    ]
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and (
            node.name in wanted_names
        ):
            nodes.append(node)
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in wanted_names
        ):
            nodes.append(node)

    mod_ast = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(mod_ast)

    fake_run_entry_mod = types.ModuleType("tracer.services.eval_tasks.run_entry")
    fake_run_entry_mod.USAGE_LIMIT_SKIP = usage_limit_skip  # type: ignore[attr-defined]
    fake_run_entry_mod.run_entry = run_entry_fn  # type: ignore[attr-defined]
    fake_run_entry_mod.usage_limit_refusal_message = refusal_message_fn  # type: ignore[attr-defined]

    ns: dict[str, Any] = {
        "RESTORED": "restored",
        "LEFT_RETIRED": "left_retired",
        "HANDED_TO_TASK": "handed_to_task",
        "EvalEntryStatus": _StubEvalEntryStatus,
        "EvalLogger": eval_logger_cls,
        "abandon_recalculation": abandon_fn,
        "keep_replacement": MagicMock(),
        "logger": _NoopLogger(),
    }
    exec(compile(mod_ast, str(_OBS_SPAN_PATH), "exec"), ns)  # noqa: S102
    ns["django"] = False
    ns["fake_run_entry_mod"] = fake_run_entry_mod
    return ns


def _make_fake_eval_logger_cls(skipped_reason: str | None) -> tuple[Any, MagicMock]:
    qs = MagicMock()
    qs.using.return_value = qs
    qs.filter.return_value = qs
    qs.values_list.return_value = qs
    qs.first.return_value = skipped_reason
    return types.SimpleNamespace(objects=qs), qs


def _invoke_recompute(
    *,
    run_status_attr: str,
    skipped_reason: str | None,
    abandon_outcome_key: str,
) -> tuple[Any, dict[str, Any], MagicMock]:
    eval_logger_cls, qs = _make_fake_eval_logger_cls(skipped_reason)
    abandon_fn = MagicMock()
    run_entry_fn = MagicMock()
    rt = _load_recompute_runtime(
        run_entry_fn=run_entry_fn,
        abandon_fn=abandon_fn,
        eval_logger_cls=eval_logger_cls,
    )
    run_entry_fn.return_value = getattr(rt["EvalEntryStatus"], run_status_attr)
    abandon_fn.return_value = rt[abandon_outcome_key]
    previous = types.SimpleNamespace(pk="prev-1", eval_task_id="task-1")
    entry = types.SimpleNamespace(pk="entry-1")

    if rt["django"]:
        obs_mod = rt["obs_mod"]
        run_mod = rt["run_mod"]
        with (
            patch.object(obs_mod, "EvalLogger", eval_logger_cls),
            patch.object(obs_mod, "abandon_recalculation", abandon_fn),
            patch.object(run_mod, "run_entry", run_entry_fn),
            pytest.raises(rt["_RecalculateLeftNoResult"]) as exc_info,
        ):
            rt["_recompute_task_result"](previous, entry, feedback_id="fb-1")
        return exc_info.value, rt, qs

    with (
        patch.dict(
            sys.modules,
            {"tracer.services.eval_tasks.run_entry": rt["fake_run_entry_mod"]},
        ),
        pytest.raises(rt["_RecalculateLeftNoResult"]) as exc_info,
    ):
        rt["_recompute_task_result"](previous, entry, feedback_id="fb-1")
    return exc_info.value, rt, qs


def test_usage_limit_refusal_message_parses_billing_reasons() -> None:
    prefix, parse_msg = _load_run_entry_helpers()
    assert (
        parse_msg(f"{prefix}: FREE_TIER_LIMIT: Free tier evaluation limit reached.")
        == "Free tier evaluation limit reached."
    )
    assert (
        parse_msg(f"{prefix}: BUDGET_PAUSED: Budget paused: contact billing")
        == "Budget paused: contact billing"
    )
    assert parse_msg(f"{prefix}: Usage limit exceeded") == "Usage limit exceeded"
    assert parse_msg(f"{prefix}: FREE_TIER_LIMIT:   ") is None
    assert parse_msg(f"{prefix}:") is None
    assert parse_msg("missing_input") is None
    assert parse_msg(None) is None


def test_recompute_task_result_surfaces_billing_refusal_reason_on_usage_limit_skip() -> (
    None
):
    prefix, _ = _load_run_entry_helpers()
    exc, rt, qs = _invoke_recompute(
        run_status_attr="SKIPPED",
        skipped_reason=f"{prefix}: FREE_TIER_LIMIT: Monthly evaluation quota exceeded.",
        abandon_outcome_key="RESTORED",
    )
    assert exc.outcome == rt["RESTORED"]
    assert exc.message == "Monthly evaluation quota exceeded."
    qs.using.assert_called_once_with("default")
    qs.filter.assert_called_once_with(pk="entry-1")
    qs.values_list.assert_called_once_with("skipped_reason", flat=True)


def test_recompute_task_result_keeps_generic_message_for_non_billing_skip() -> None:
    exc, rt, _qs = _invoke_recompute(
        run_status_attr="SKIPPED",
        skipped_reason="missing_input",
        abandon_outcome_key="RESTORED",
    )
    assert exc.outcome == rt["RESTORED"]
    assert exc.message == rt["_LEFT_NO_RESULT_MESSAGES"][rt["RESTORED"]]


def test_recompute_task_result_keeps_generic_message_for_errored_run() -> None:
    exc, rt, qs = _invoke_recompute(
        run_status_attr="ERRORED",
        skipped_reason=None,
        abandon_outcome_key="RESTORED",
    )
    assert exc.outcome == rt["RESTORED"]
    assert exc.message == rt["_LEFT_NO_RESULT_MESSAGES"][rt["RESTORED"]]
    qs.using.assert_not_called()


def test_recompute_task_result_keeps_handed_to_task_message_even_if_skipped_reason_present() -> (
    None
):
    prefix, _ = _load_run_entry_helpers()
    exc, rt, _qs = _invoke_recompute(
        run_status_attr="SKIPPED",
        skipped_reason=f"{prefix}: FREE_TIER_LIMIT: Monthly evaluation quota exceeded.",
        abandon_outcome_key="HANDED_TO_TASK",
    )
    assert exc.outcome == rt["HANDED_TO_TASK"]
    assert exc.message == rt["_LEFT_NO_RESULT_MESSAGES"][rt["HANDED_TO_TASK"]]


def test_recompute_task_result_preserves_left_retired_notice_with_usage_limit_reason() -> (
    None
):
    prefix, _ = _load_run_entry_helpers()
    exc, rt, _qs = _invoke_recompute(
        run_status_attr="SKIPPED",
        skipped_reason=f"{prefix}: FREE_TIER_LIMIT: Monthly evaluation quota exceeded.",
        abandon_outcome_key="LEFT_RETIRED",
    )
    assert exc.outcome == rt["LEFT_RETIRED"]
    left_retired_msg = rt["_LEFT_NO_RESULT_MESSAGES"][rt["LEFT_RETIRED"]]
    assert left_retired_msg in exc.message
    assert "Monthly evaluation quota exceeded." in exc.message
    assert exc.message == f"{left_retired_msg} Monthly evaluation quota exceeded."
