"""Unit tests for incremental harness usage replay and DB-side pending eval hold count."""

from __future__ import annotations

import ast
import sys
import types
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

_HARNESS_USAGE_PATH = (
    Path(__file__).resolve().parents[1] / "services" / "harness_usage.py"
)


def _extract(names: set[str], extra_ns: dict[str, Any]) -> dict[str, Any]:
    source = _HARNESS_USAGE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_HARNESS_USAGE_PATH))
    selected: list[ast.stmt] = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    ns: dict[str, Any] = dict(extra_ns)
    exec(
        compile(
            ast.Module(body=selected, type_ignores=[]),
            str(_HARNESS_USAGE_PATH),
            "exec",
        ),
        ns,
    )
    return ns


def test_replay_harness_usage_emits_only_unemitted_record_ids(monkeypatch) -> None:
    from simulate.services import harness_authoring_meter

    # This attempt has no metered authoring key; the meter is not under test here.
    monkeypatch.setattr(harness_authoring_meter, "scope_is_metered", lambda _s: False)
    emitted_store: dict[str, set[str]] = {}
    emit_calls: list[frozenset[str] | None] = []

    class _FakeCache:
        def get(self, key: str, default: Any = None) -> Any:
            return emitted_store.get(key, default)

        def set(self, key: str, value: Any, timeout: int | None = None) -> None:
            emitted_store[key] = set(value)

    attempt = SimpleNamespace(
        id="att-1",
        job_id="job-1",
        state="running",
        terminal_stage="",
        failure_attribution=None,
        cleanup_verified_at=None,
        authoring_usage_report=None,
        attempt_number=1,
        usage_report={
            "schema_version": "v1",
            "records": [
                {"id": "r1", "scenario_key": "s1", "action": "text_call", "amount": 10},
                {"id": "r2", "scenario_key": "s2", "action": "text_call", "amount": 20},
            ],
        },
    )
    job = SimpleNamespace(id="job-1", payload={"metadata": {"simulation_only": True}})

    def _fake_emit(
        cur: Any, rep: dict[str, Any], *, record_ids: frozenset[str] | None = None
    ) -> None:
        emit_calls.append(record_ids)
        ids = [
            str(r["id"])
            for r in rep["records"]
            if record_ids is None or str(r["id"]) in record_ids
        ]
        ns["_mark_emitted_record_ids"](cur.id, ids)

    ns = _extract(
        {
            "_emitted_record_ids_cache_key",
            "_get_emitted_record_ids",
            "_mark_emitted_record_ids",
            "replay_harness_usage",
        },
        {
            "Any": Any,
            "HostedHarnessAttempt": SimpleNamespace(
                State=SimpleNamespace(FAILED="failed"),
                no_workspace_objects=SimpleNamespace(get=lambda **_kw: attempt),
            ),
            "HostedHarnessJob": SimpleNamespace(
                all_objects=SimpleNamespace(
                    only=lambda *_a: SimpleNamespace(get=lambda **_kw: job)
                )
            ),
            "cache": _FakeCache(),
            "_EMITTED_RECORD_IDS_TTL_SECONDS": 21600,
            "_REPORT_KEY": "usage_reports",
            "_AUTHORING_REPORT_KEY": "authoring_usage_reports",
            "emit_harness_usage": _fake_emit,
            "flush_pending_sandbox_runtime_events": lambda _id: None,
            "price_run": lambda _id: None,
            "logger": MagicMock(),
        },
    )

    # First incremental replay emits full batch (r1, r2) and records them as emitted.
    ns["replay_harness_usage"](attempt, incremental=True)
    assert emit_calls == [None]

    # Second incremental replay after r3 arrives emits ONLY r3.
    attempt.usage_report["records"].append(
        {"id": "r3", "scenario_key": "s3", "action": "text_call", "amount": 30}
    )
    ns["replay_harness_usage"](attempt, incremental=True)
    assert emit_calls == [None, frozenset({"r3"})]

    # Third incremental replay with no new records skips emit_harness_usage completely.
    ns["replay_harness_usage"](attempt, incremental=True)
    assert emit_calls == [None, frozenset({"r3"})]

    # Default replay (incremental=False) performs a full idempotent replay.
    ns["replay_harness_usage"](attempt)
    assert emit_calls == [None, frozenset({"r3"}), None]

    # Explicit force_full_replay also bypasses the emitted cache even with incremental=True.
    ns["replay_harness_usage"](attempt, incremental=True, force_full_replay=True)
    assert emit_calls == [None, frozenset({"r3"}), None, None]


def test_billable_records_with_receipts_narrows_receipt_query_when_record_ids_given() -> (
    None
):
    filter_called = False
    all_called = False

    receipt_r2 = SimpleNamespace(
        execution_id="ex-2",
        execution=SimpleNamespace(execution_key="s2"),
        scenario=SimpleNamespace(scenario_key="s2"),
        status="completed",
        body={"call": {"duration_seconds": 12}},
    )

    class _FakeReceipts:
        def filter(self, *_args: Any, **_kw: Any) -> _FakeReceipts:
            nonlocal filter_called
            filter_called = True
            return self

        def select_related(self, *_args: Any) -> _FakeReceipts:
            return self

        def all(self) -> list[Any]:
            nonlocal all_called
            all_called = True
            return [receipt_r2]

        def __iter__(self):
            return iter([receipt_r2])

    class _FakeQ:
        def __init__(self, **_kw: Any) -> None:
            pass

        def __or__(self, _other: Any) -> _FakeQ:
            return self

    attempt = SimpleNamespace(
        result_receipts=_FakeReceipts(),
        receipt_history={},
        job=SimpleNamespace(id="job-1"),
    )
    report = {
        "records": [
            {"id": "r1", "scenario_key": "s1", "action": "text_call", "amount": 10},
            {"id": "r2", "scenario_key": "s2", "action": "text_call", "amount": 20},
        ]
    }

    ns = _extract(
        {"_billable_records_with_receipts"},
        {
            "HostedHarnessAttempt": Any,
            "Q": _FakeQ,
            "_expected_harness_call_action": lambda _job: "text_call",
            "is_billable_receipt": lambda _st, call, _dom: bool(call),
            "PLATFORM_FAILURE_DOMAINS": ("platform",),
        },
    )

    pairs = list(
        ns["_billable_records_with_receipts"](
            attempt, report, record_ids=frozenset({"r2"})
        )
    )
    assert len(pairs) == 1
    assert pairs[0][0]["id"] == "r2"
    assert filter_called is True
    assert all_called is False


def test_pending_eval_hold_usd_uses_db_distinct_count_without_loading_body_call() -> (
    None
):
    distinct_called = False
    values_fields: list[tuple[str, ...]] = []
    filter_q_nodes: list[Any] = []
    exclude_kwargs: list[dict[str, Any]] = []

    class _ExprQ:
        def __init__(self, **kw: Any) -> None:
            self.items: set[tuple[str, bool]] = {(k, False) for k in kw}

        def __invert__(self) -> _ExprQ:
            out = _ExprQ()
            out.items = {(k, not neg) for k, neg in self.items}
            return out

        def __or__(self, other: _ExprQ) -> _ExprQ:
            out = _ExprQ()
            out.items = self.items | other.items
            return out

    class _FakeQS:
        def filter(self, *args: Any, **_kw: Any) -> _FakeQS:
            filter_q_nodes.extend(args)
            return self

        def exclude(self, *_args: Any, **kw: Any) -> _FakeQS:
            exclude_kwargs.append(kw)
            return self

        def values_list(self, *_args: Any, **_kw: Any) -> Any:
            raise AssertionError("must not load body__call JSON blobs via values_list")

        def values(self, *fields: str) -> _FakeQS:
            values_fields.append(fields)
            return self

        def distinct(self) -> _FakeQS:
            nonlocal distinct_called
            distinct_called = True
            return self

        def count(self) -> int:
            return 3

    stub_names = ("simulate", "simulate.services", "simulate.services.harness_evals")
    prev = {n: sys.modules.get(n) for n in stub_names}
    sim_pkg = types.ModuleType("simulate")
    sim_pkg.__path__ = []
    svc_pkg = types.ModuleType("simulate.services")
    svc_pkg.__path__ = []
    he_mod = types.ModuleType("simulate.services.harness_evals")
    he_mod.runnable_eval_config_ids = lambda _rt_id: ["e1", "e2"]  # type: ignore[attr-defined]
    sys.modules["simulate"] = sim_pkg
    sys.modules["simulate.services"] = svc_pkg
    sys.modules["simulate.services.harness_evals"] = he_mod
    try:
        ns = _extract(
            {"pending_eval_hold_usd"},
            {
                "HostedHarnessJob": Any,
                "Decimal": Decimal,
                "Q": _ExprQ,
                "HostedHarnessReceipt": SimpleNamespace(no_workspace_objects=_FakeQS()),
                "PLATFORM_FAILURE_DOMAINS": ("platform",),
                "CallExecution": SimpleNamespace(
                    CallStatus=SimpleNamespace(FAILED="failed", CANCELLED="cancelled")
                ),
                "settings": SimpleNamespace(AGENT_FIX_WORST_CASE_USD_PER_EVAL="0.02"),
                "_job_org_id": lambda _job: "org-1",
                "_org_uses_v2_pricing": lambda _org_id: True,
            },
        )
        job = SimpleNamespace(id="job-1", run_test_id="rt-1")
        hold = ns["pending_eval_hold_usd"](job)
    finally:
        for n, m in prev.items():
            if m is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = m

    # (3 pending + 1 asking) * 2 evals * $0.02 = $0.1600
    assert hold == Decimal("0.1600")
    assert distinct_called is True
    assert values_fields == [("execution__call_execution_id",)]
    # Must never use bare .exclude() on optional JSONB keys (3-valued NULL trap).
    assert not any("body__failure__domain__in" in kw for kw in exclude_kwargs)
    assert not any(
        "execution__call_execution__call_metadata__eval_completed" in kw
        for kw in exclude_kwargs
    )
    q_sets = [node.items for node in filter_q_nodes if isinstance(node, _ExprQ)]
    assert {
        ("body__failure__isnull", False),
        ("body__failure__domain__isnull", False),
        ("body__failure__domain__in", True),
    } in q_sets
    assert {
        ("execution__call_execution__call_metadata__isnull", False),
        ("execution__call_execution__call_metadata__eval_completed__isnull", False),
        ("execution__call_execution__call_metadata__eval_completed", True),
    } in q_sets


def test_emit_harness_usage_only_marks_emitted_records_after_successful_emit() -> None:
    marked: list[str] = []
    emitted_events: list[str] = []

    def _fake_emit(event: Any) -> None:
        if event.event_id == "evt-r2":
            raise RuntimeError("transient emitter failure")
        emitted_events.append(event.event_id)

    stub_names = (
        "ee",
        "ee.usage",
        "ee.usage.schemas",
        "ee.usage.schemas.events",
        "ee.usage.services",
        "ee.usage.services.emitter",
    )
    prev = {n: sys.modules.get(n) for n in stub_names}
    for pkg_name in ("ee", "ee.usage", "ee.usage.schemas", "ee.usage.services"):
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = []
        sys.modules[pkg_name] = pkg
    events_mod = types.ModuleType("ee.usage.schemas.events")
    events_mod.UsageEvent = lambda **kw: SimpleNamespace(**kw)  # type: ignore[attr-defined]
    emitter_mod = types.ModuleType("ee.usage.services.emitter")
    emitter_mod.emit = _fake_emit  # type: ignore[attr-defined]
    sys.modules["ee.usage.schemas.events"] = events_mod
    sys.modules["ee.usage.services.emitter"] = emitter_mod

    attempt = SimpleNamespace(
        id="att-1",
        job=SimpleNamespace(
            id="job-1",
            organization_id="org-1",
            workspace_id="ws-1",
            test_execution_id="te-1",
        ),
    )
    items = [
        (
            {
                "id": "r1",
                "scenario_key": "s1",
                "action": "text_call",
                "amount": 10,
                "unit": "tokens",
                "funding": "platform",
                "occurred_at": "2026-12-18T10:00:00Z",
            },
            None,
        ),
        (
            {
                "id": "r2",
                "scenario_key": "s2",
                "action": "text_call",
                "amount": 20,
                "unit": "tokens",
                "funding": "platform",
                "occurred_at": "2026-12-18T10:01:00Z",
            },
            None,
        ),
    ]
    try:
        ns = _extract(
            {"emit_harness_usage"},
            {
                "Any": Any,
                "Decimal": Decimal,
                "HostedHarnessAttempt": Any,
                "is_oss": lambda: False,
                "_org_uses_v2_pricing": lambda _org_id: True,
                "_expected_harness_call_action": lambda _job: "text_call",
                "_billable_records_with_receipts": lambda *_a, **_kw: items,
                "usage_event_id": lambda _aid, rid: f"evt-{rid}",
                "_bounded_usage_timestamp": lambda _att, ts: ts,
                "_mark_emitted_record_ids": lambda _aid, ids: marked.extend(ids),
                "logger": MagicMock(),
            },
        )
        with pytest.raises(RuntimeError, match="transient emitter failure"):
            ns["emit_harness_usage"](attempt, {"records": []})
    finally:
        for n, m in prev.items():
            if m is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = m

    assert emitted_events == ["evt-r1"]
    assert marked == ["r1"]
