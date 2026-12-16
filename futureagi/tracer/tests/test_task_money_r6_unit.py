# ruff: noqa: F811 -- pytest injects fixtures imported from a sibling test module
"""Money regressions run against production functions with external services stubbed."""

import ast
import contextvars
import importlib.util
import sys
import uuid
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
from itertools import chain
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from tracer.tests.test_task_money_r6_followups import owned_localizer  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def module(monkeypatch, name, **values):
    stub = ModuleType(name)
    stub.__dict__.update(values)
    monkeypatch.setitem(sys.modules, name, stub)
    return stub


def functions(path, names, namespace):
    tree = ast.parse((ROOT / path).read_text())
    selected = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]
    assert len(selected) == len(names)
    for node in selected:
        node.decorator_list = []
    exec(
        compile(ast.Module(body=selected, type_ignores=[]), str(ROOT / path), "exec"),
        namespace,
    )
    return SimpleNamespace(**{name: namespace[name] for name in names})


@pytest.fixture
def accounting(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "money_costs", ROOT / "tracer/services/eval_tasks/costs.py"
    )
    costs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(costs)
    monkeypatch.setitem(sys.modules, "tracer.services.eval_tasks.costs", costs)
    module(
        monkeypatch,
        "tracer.services.eval_tasks.entries",
        engine_cost_owner=lambda: ("task", "entry"),
    )
    ledger = Mock()
    ledger.using.return_value = ledger
    module(
        monkeypatch,
        "tracer.models.eval_task",
        EvalTaskCost=SimpleNamespace(objects=ledger),
    )
    monkeypatch.setattr(costs.timezone, "now", lambda: "now")
    config = SimpleNamespace(
        get_eval_per_run_fee=lambda: 0.003,
        calculate_ai_credits=lambda usd: Decimal(str(usd)) * 100,
    )
    module(
        monkeypatch,
        "ee.usage.services.config",
        BillingConfig=SimpleNamespace(get=lambda: config),
    )
    module(
        monkeypatch,
        "ee.usage.schemas.events",
        UsageEvent=lambda **kw: SimpleNamespace(**kw),
    )
    emit = Mock()
    module(monkeypatch, "ee.usage.services.emitter", emit=emit)
    module(
        monkeypatch,
        "ee.usage.utils.event_properties",
        token_usage_properties=lambda _: {},
    )
    module(
        monkeypatch,
        "sdk.utils.helpers",
        _is_jev_evaluator=lambda ev: getattr(ev, "jev", False),
    )
    return costs, ledger, emit


@pytest.mark.parametrize(
    "jev,reported,expected", [(False, 0.6, "0.603"), (True, 0, "0.003")]
)
def test_primary_ledger_includes_server_fee(accounting, jev, reported, expected):
    costs, ledger, emit = accounting
    ns = {
        "uuid": uuid,
        "step_event_id": lambda _: "step",
        "_engine_usage_step": lambda *a: {},
        "_emit_jev_usage": lambda evaluator, **kw: evaluator.jev,
        "_get_billing_event_type": lambda *a: "eval",
    }
    fn = functions(
        "tracer/utils/eval.py", ["_emit_eval_billing"], ns
    )._emit_eval_billing
    fn(
        org_id="org",
        api_call_type="eval",
        source_id="template",
        target_type="span",
        target_id="span",
        result=SimpleNamespace(
            cost={"total_cost": reported},
            evaluator=SimpleNamespace(jev=jev),
            token_usage={},
        ),
        custom_eval_config=SimpleNamespace(id="cfg", model="model"),
        ws_id="ws",
        api_call_log_row=None,
    )
    assert ledger.get_or_create.call_args.kwargs["defaults"]["cost"] == Decimal(
        expected
    )
    assert ledger.get_or_create.call_args.kwargs["billable_run_id"] == "step"
    if not jev:
        assert Decimal(emit.call_args.args[0].properties["raw_cost_usd"]) == Decimal(
            expected
        )


def entry_functions():
    ns = {
        "contextmanager": contextmanager,
        "deepcopy": deepcopy,
        "Any": Any,
        "Iterator": Iterator,
    }
    for name in (
        "_engine_entry_id",
        "_engine_task_id",
        "_engine_preserved_metadata",
        "_engine_entry_config_hash",
    ):
        ns[name] = contextvars.ContextVar(name, default=None)
    return functions(
        "tracer/services/eval_tasks/entries.py",
        ["writing_onto_entry", "engine_entry_run"],
        ns,
    ), ns


def test_generation_survives_writer_and_changes_only_logical_identity():
    fn, ns = entry_functions()
    ids = []
    for generation in (None, "first-rerun", "first-rerun", "second-rerun"):
        metadata = {"_execution_generation": generation} if generation else {}
        with contextmanager(fn.writing_onto_entry)(
            "entry", config_hash="hash", output_metadata=metadata
        ):
            ids.append(fn.engine_entry_run())
            if generation:
                assert (
                    ns["_engine_preserved_metadata"].get()["_execution_generation"]
                    == generation
                )
    assert ids[0] != ids[1]
    assert ids[1] == ids[2]
    assert ids[2] != ids[3]


def test_source_requeue_persists_a_new_generation():
    from django.db.models import Case, CharField, F, Func, JSONField, Value, When
    from django.db.models.functions import Coalesce

    query = Mock()
    entry = SimpleNamespace(
        id="entry",
        custom_eval_config_id="cfg",
        status="errored",
        config_hash="hash",
        updated_at=1,
    )
    query.iterator.return_value = iter([entry])
    query.update.return_value = 1
    ns = {
        "EvalTask": object,
        "ResolvedRowSet": object,
        "defaultdict": defaultdict,
        "chain": chain,
        "resolved_config_hash": lambda _: "hash",
        "_entry_identity": lambda *a: "source",
        "RowType": SimpleNamespace(SPANS="span", TRACES="trace", SESSIONS="session"),
        "RunType": SimpleNamespace(CONTINUOUS="continuous"),
        "EvalEntryStatus": SimpleNamespace(
            COMPLETED="completed",
            ERRORED="errored",
            SKIPPED="skipped",
            PENDING="pending",
        ),
        "EvalLogger": SimpleNamespace(objects=Mock(filter=Mock(return_value=query))),
        "Case": Case,
        "CharField": CharField,
        "Value": Value,
        "When": When,
        "F": F,
        "Func": Func,
        "JSONField": JSONField,
        "Coalesce": Coalesce,
        "uuid4": uuid.uuid4,
        "_REQUEUE_CHUNK": 100,
    }
    fn = functions(
        "tracer/services/eval_tasks/reconciler.py", ["_requeue_and_drop"], ns
    )._requeue_and_drop
    task = SimpleNamespace(
        id="task",
        evals=SimpleNamespace(all=lambda: [SimpleNamespace(id="cfg")]),
        row_type="span",
        run_type="continuous",
        continuous_cursor=2,
    )
    resolved = SimpleNamespace(
        matched_ids=["source"], candidate_ids=["source"], full_state=False
    )
    assert fn(task, resolved=resolved) == (1, 0)
    metadata_write = query.update.call_args.kwargs.get("output_metadata")
    assert metadata_write is not None, (
        "source-driven reruns must durably advance identity"
    )
    assert "_execution_generation" in repr(metadata_write)


def localizer_functions(namespace):
    path = "model_hub/tasks/user_evaluation.py"
    tree = ast.parse((ROOT / path).read_text())
    names = [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and (
            node.name.startswith("_task_localizer")
            or node.name
            in (
                "_create_or_refresh_span_localization",
                "process_single_error_localization",
                "_stored_usage_event_id",
            )
        )
    ]
    return functions(path, names, namespace)


def test_span_localizer_carries_owner_and_retry_stable_execution(monkeypatch):
    entry_fn, entry_ns = entry_functions()
    module(
        monkeypatch,
        "tracer.services.eval_tasks.entries",
        engine_entry_run=entry_fn.engine_entry_run,
        writing_onto_entry=contextmanager(entry_fn.writing_onto_entry),
    )
    factory = Mock()
    factory.objects.filter.return_value.exists.return_value = False
    primary = Mock()
    ns = {
        "EvalTemplate": object,
        "EvalLogger": SimpleNamespace(objects=primary),
        "Workspace": object,
        "Any": Any,
        "uuid": uuid,
        "ErrorLocalizerTask": factory,
        "ErrorLocalizerSource": SimpleNamespace(OBSERVE="observe"),
        "_validate_error_localizer_fields": lambda *a: ("pending", None),
        "resolve_pass_threshold": lambda *a: None,
        "logger": Mock(),
        "_USAGE_EVENT_ID": "usage_event_id",
    }
    fn = localizer_functions(ns)._create_or_refresh_span_localization
    metadata = []
    for generation in ("one", "one", "two"):
        entry = SimpleNamespace(
            id="entry",
            pk="entry",
            updated_at="claim",
            eval_task_id="task",
            config_hash="hash",
            output_metadata={"_execution_generation": generation},
        )
        primary.using.return_value.select_for_update.return_value.filter.return_value.first.return_value = entry
        fn(
            eval_template=SimpleNamespace(
                config={}, criteria="rule", description="rule"
            ),
            eval_logger=entry,
            project=SimpleNamespace(organization="org"),
            target_workspace="ws",
            value=False,
            mapping={"text": "x"},
            input_types={"text": "text"},
            eval_explanation="failed",
            log_id="log",
            eval_config={},
        )
        metadata.append(factory.call_args.kwargs["metadata"])
    assert metadata[0]["eval_task_id"] == "task"
    assert metadata[0]["eval_entry_id"] == "entry"
    assert metadata[0]["usage_event_id"] == metadata[1]["usage_event_id"]
    assert metadata[1]["usage_event_id"] != metadata[2]["usage_event_id"]


@pytest.mark.django_db
@pytest.mark.parametrize("blocked", [False, True])
def test_async_localizer_checks_gate_and_records_separate_cost(
    monkeypatch, owned_localizer, settings, blocked
):
    from ee.usage.services.emitter import emit
    from tracer.models.eval_task import EvalTaskCost
    from tracer.tests.test_task_money_r6_followups import run_localizer

    settings.USAGE_EVENTS_ENABLED = True
    case = owned_localizer
    gate = Mock(return_value="weekly spend limit reached" if blocked else None)
    monkeypatch.setattr("tracer.services.eval_tasks.gates.spend_gate", gate)
    run_localizer(case)
    rows = EvalTaskCost.objects.filter(task_id=case.owner.pk)
    if blocked:
        case.factory.assert_not_called()
        assert not rows.exists()
        assert case.task.status == "skipped"
    else:
        case.localizer.localize_errors.assert_called_once()
        row = rows.get()
        assert str(row.billable_run_id) == case.task.metadata["usage_event_id"]
        assert row.task_id == case.owner.pk
        assert row.entry_id == case.entry.pk
        assert row.cost == Decimal("0.25")
        assert emit.call_args.args[0].event_id == str(row.billable_run_id)
    gate.assert_called_once_with(case.owner)
