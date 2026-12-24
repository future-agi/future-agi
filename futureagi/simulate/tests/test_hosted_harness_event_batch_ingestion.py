"""Unit tests for O(1) batched event ingestion in hosted_harness_ingestion."""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_INGESTION_PATH = (
    Path(__file__).resolve().parents[1] / "services" / "hosted_harness_ingestion.py"
)


def _load_event_batch_namespace(stubs: dict[str, Any]) -> dict[str, Any]:
    """Compile and execute the batched event helpers from hosted_harness_ingestion.py
    with injected ORM stubs so tests run cleanly without a Django DB."""
    src = _INGESTION_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    wanted = {
        "_EventBatchContext",
        "_prefetch_event_batch_context",
        "_flush_pending_event_rows",
        "_flush_event_batch_context",
        "_validate_event",
        "_store_event",
    }
    selected: list[ast.stmt] = [
        ast.ImportFrom(
            module="__future__",
            names=[ast.alias(name="annotations", asname=None)],
            level=0,
        )
    ]
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in wanted:
            selected.append(node)
    mod = ast.Module(body=selected, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns: dict[str, Any] = {
        "dataclass": dataclass,
        "field": field,
        "Any": Any,
        "Sequence": Any,
        **stubs,
    }
    exec(compile(mod, str(_INGESTION_PATH), "exec"), ns)  # noqa: S102
    return ns


def _base_stubs(
    *,
    existing_ids: list[tuple[str, Any, int, str]] | None = None,
    existing_seqs: list[tuple[int, str]] | None = None,
    executions: list[tuple[str, str, str]] | None = None,
    scenarios: list[tuple[str, str, str]] | None = None,
    receipted_exec_ids: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    counts: dict[str, Any] = {
        "event_filter_queries": 0,
        "event_bulk_create_calls": 0,
        "event_bulk_created_rows": [],
        "exec_filter_queries": 0,
        "scen_filter_queries": 0,
        "receipt_queries": 0,
        "call_updates": [],
    }

    class FakeEventModel:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

        class no_workspace_objects:
            @staticmethod
            def filter(**kwargs: Any) -> Any:
                counts["event_filter_queries"] += 1
                if "event_id__in" in kwargs:
                    for val in kwargs["event_id__in"]:
                        if isinstance(val, str) and "\x00" in val:
                            raise ValueError(
                                "PostgreSQL text fields cannot contain NUL (0x00) bytes"
                            )
                    rows = list(existing_ids or [])
                    return SimpleNamespace(values_list=lambda *_f, **_kw: rows)
                if "sequence__in" in kwargs:
                    rows2 = list(existing_seqs or [])
                    return SimpleNamespace(values_list=lambda *_f, **_kw: rows2)
                raise AssertionError(f"Unexpected per-event query: {kwargs}")

            @staticmethod
            def bulk_create(objs: list[Any]) -> list[Any]:
                counts["event_bulk_create_calls"] += 1
                counts["event_bulk_created_rows"].extend(objs)
                return objs

    class FakeExecModel:
        class no_workspace_objects:
            @staticmethod
            def filter(**kwargs: Any) -> Any:
                counts["exec_filter_queries"] += 1
                assert "execution_key__in" in kwargs
                for val in kwargs["execution_key__in"]:
                    if isinstance(val, str) and "\x00" in val:
                        raise ValueError(
                            "PostgreSQL text fields cannot contain NUL (0x00) bytes"
                        )
                rows = list(executions or [])
                return SimpleNamespace(values_list=lambda *_f, **_kw: rows)

    class FakeScenModel:
        class no_workspace_objects:
            @staticmethod
            def filter(**kwargs: Any) -> Any:
                counts["scen_filter_queries"] += 1
                assert "scenario_key__in" in kwargs
                for val in kwargs["scenario_key__in"]:
                    if isinstance(val, str) and "\x00" in val:
                        raise ValueError(
                            "PostgreSQL text fields cannot contain NUL (0x00) bytes"
                        )
                rows = list(scenarios or [])
                return SimpleNamespace(values_list=lambda *_f, **_kw: rows)

    class FakeReceiptModel:
        class no_workspace_objects:
            @staticmethod
            def filter(**kwargs: Any) -> Any:
                counts["receipt_queries"] += 1
                rows = list(receipted_exec_ids or [])
                return SimpleNamespace(values_list=lambda *_f, **_kw: rows)

    class FakeCallModel:
        class CallStatus:
            ONGOING = "ongoing"

        class objects:
            @staticmethod
            def filter(*, id__in: list[Any]) -> Any:
                ids = list(id__in)

                def _update(**kw: Any) -> int:
                    counts["call_updates"].append((ids, kw))
                    return len(ids)

                return SimpleNamespace(update=_update)

    stubs: dict[str, Any] = {
        "HostedHarnessAttempt": Any,
        "HostedHarnessEvent": FakeEventModel,
        "HostedHarnessExecution": FakeExecModel,
        "HostedHarnessScenario": FakeScenModel,
        "HostedHarnessReceipt": FakeReceiptModel,
        "CallExecution": FakeCallModel,
        "HostedHarnessError": RuntimeError,
        "_EVENT_TYPES": {
            "log",
            "stage_changed",
            "scenario_started",
            "call_connected",
            "terminal",
        },
        "_assert_body_binding": lambda _att, _ev: None,
        "canonical_json_bytes": lambda p: json.dumps(p, sort_keys=True).encode("utf-8"),
        "canonical_digest": lambda p: f"dig:{json.dumps(p, sort_keys=True)}",
        "storable_jsonb_strings": lambda p: p,
        "jsonb_keys_storable": lambda _p: True,
        "_event_payload_error": lambda _t, _s, _p: None,
        "_json_ready": lambda p: p,
        # Live view hooks: off here, so these only need to exist.
        "_SCENARIO_SCOPED_EVENT_TYPES": {"scenario_started", "call_connected"},
        "_STRICT_STORABLE_EVENT_TYPES": {"scenario_started", "call_connected"},
        "_LIVE_VIEW_EVENT_TYPES": frozenset(),
        "AlkV14EventType": SimpleNamespace(
            SCENARIO_TURN="scenario_turn",
            SCENARIO_GRADING="scenario_grading",
            CALL_MONITOR="call_monitor",
        ),
        "LiveViewEventType": SimpleNamespace(SCENARIO_RETRIED="scenario_retried"),
        "CallMonitorProvider": SimpleNamespace(
            VAPI=SimpleNamespace(value="vapi"),
            LIVEKIT=SimpleNamespace(value="livekit"),
        ),
        "_redact_call_monitor_payload": lambda p: p,
        "_strip_sensitive_listen_fields": lambda p: p,
        "_normalize_livekit_origin_url": lambda url: url,
        "live_view_enabled": lambda org=None: False,
        "build_live_run_event_item": lambda **_kw: {},
        "publish_live_run_event": lambda *_a: None,
        "timezone": SimpleNamespace(now=lambda: "2026-12-18T00:00:00Z"),
    }
    return stubs, counts


def _make_attempt() -> tuple[Any, list[tuple[str, Any]]]:
    job_saves: list[tuple[str, Any]] = []
    job: Any = SimpleNamespace(
        id="job-1",
        current_stage="queued",
        content_updated_at=None,
    )
    job.save = lambda **kw: job_saves.append((job.current_stage, kw))
    attempt = SimpleNamespace(
        id="att-1",
        job_id="job-1",
        job=job,
        attempt_number=1,
        terminal_event_received=False,
        cleanup_verified_at=None,
    )
    return attempt, job_saves


def _event(
    seq: int,
    ev_type: str,
    payload: dict[str, Any],
    *,
    event_id: str | None = None,
    digest: str | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id or f"ev-{seq}",
        "sequence": seq,
        "stage": "running",
        "type": ev_type,
        "payload": payload,
        "digest": digest or f"dig:{json.dumps(payload, sort_keys=True)}",
        "emitted_at": "2026-12-18T00:00:00Z",
    }


def test_event_batch_prefetch_and_bulk_create_bounds_queries_for_100_events() -> None:
    stubs, counts = _base_stubs(
        executions=[
            ("scen-1", "exec-1", "call-1"),
            ("scen-2", "exec-2", "call-2"),
        ]
    )
    ns = _load_event_batch_namespace(stubs)
    attempt, job_saves = _make_attempt()

    events: list[dict[str, Any]] = [
        _event(1, "stage_changed", {"to": "starting"}),
        _event(2, "scenario_started", {"scenario_key": "scen-1"}),
        _event(3, "scenario_started", {"scenario_key": "scen-2"}),
        _event(4, "stage_changed", {"to": "running"}),
    ]
    for seq in range(5, 101):
        events.append(_event(seq, "log", {"msg": f"line-{seq}"}))

    batch_ctx = ns["_prefetch_event_batch_context"](attempt, events)
    # Prefetch ran in O(1): 2 event queries + 1 execution query, 0 scenario fallback.
    assert counts["event_filter_queries"] == 2
    assert counts["exec_filter_queries"] == 1
    assert counts["scen_filter_queries"] == 0

    for ev in events:
        rej = ns["_validate_event"](attempt, ev, batch_ctx=batch_ctx)
        assert rej is None
        ns["_store_event"](attempt, ev, rej, batch_ctx=batch_ctx)

    # Zero extra DB queries during the 100-event loop!
    assert counts["event_filter_queries"] == 2
    assert counts["event_bulk_create_calls"] == 0

    ns["_flush_event_batch_context"](attempt, batch_ctx)

    assert counts["event_bulk_create_calls"] == 1
    assert len(counts["event_bulk_created_rows"]) == 100
    # Two stage_changed events coalesced into 1 job.save() with the final stage.
    assert len(job_saves) == 1
    assert job_saves[0][0] == "running"
    # Both scenario_started calls updated in 1 batched CallExecution.update().
    assert counts["receipt_queries"] == 1
    assert counts["call_updates"] == [
        (
            ["call-1", "call-2"],
            {"status": "ongoing", "completed_at": None, "error_message": ""},
        )
    ]


def test_event_batch_handles_duplicate_event_id_sequence_conflict_and_unknown_scenario() -> (
    None
):
    payload_ok = {"msg": "ok"}
    dig_ok = f"dig:{json.dumps(payload_ok, sort_keys=True)}"
    stubs, counts = _base_stubs(
        existing_ids=[("ev-db-dup", "att-1", 1, dig_ok)],
        existing_seqs=[(1, "ev-db-dup")],
        executions=[("known-scen", "exec-1", "call-1")],
    )
    ns = _load_event_batch_namespace(stubs)
    attempt, _ = _make_attempt()

    events = [
        # 1. Idempotent DB duplicate -> accepted, not re-inserted
        _event(1, "log", payload_ok, event_id="ev-db-dup", digest=dig_ok),
        # 2. Conflicting event_id (different sequence) -> rejected
        _event(2, "log", payload_ok, event_id="ev-db-dup", digest=dig_ok),
        # 3. Sequence conflict against existing seq 1 -> rejected
        _event(1, "log", payload_ok, event_id="ev-other", digest=dig_ok),
        # 4. Unknown scenario_key -> rejected
        _event(
            3, "scenario_started", {"scenario_key": "missing-scen"}, event_id="ev-3"
        ),
        # 5. Valid new event followed by intra-batch idempotent duplicate
        _event(4, "log", {"msg": "new"}, event_id="ev-4"),
        _event(4, "log", {"msg": "new"}, event_id="ev-4"),
    ]

    batch_ctx = ns["_prefetch_event_batch_context"](attempt, events)
    rejections = []
    for ev in events:
        rej = ns["_validate_event"](attempt, ev, batch_ctx=batch_ctx)
        if rej:
            rejections.append((rej["event_id"], rej["code"]))
        ns["_store_event"](attempt, ev, rej, batch_ctx=batch_ctx)
    ns["_flush_event_batch_context"](attempt, batch_ctx)

    assert rejections == [
        ("ev-db-dup", "event_id_conflict"),
        ("ev-other", "event_sequence_conflict"),
        ("ev-3", "scenario_unknown"),
    ]
    created_ids = [row.event_id for row in counts["event_bulk_created_rows"]]
    # ev-db-dup was already in DB; intra-batch duplicate ev-4 was only inserted once.
    # ev-other reuses sequence 1, which the attempt already stored: it is rejected,
    # not stored (a second row would break uniq_harness_event_sequence).
    assert created_ids == ["ev-3", "ev-4"]


def test_event_batch_skips_ongoing_update_for_already_receipted_scenarios() -> None:
    stubs, counts = _base_stubs(
        executions=[
            ("scen-done", "exec-done", "call-done"),
            ("scen-live", "exec-live", "call-live"),
        ],
        receipted_exec_ids=["exec-done"],
    )
    ns = _load_event_batch_namespace(stubs)
    attempt, _ = _make_attempt()

    events = [
        _event(1, "scenario_started", {"scenario_key": "scen-done"}),
        _event(2, "scenario_started", {"scenario_key": "scen-live"}),
    ]
    batch_ctx = ns["_prefetch_event_batch_context"](attempt, events)
    for ev in events:
        rej = ns["_validate_event"](attempt, ev, batch_ctx=batch_ctx)
        assert rej is None
        ns["_store_event"](attempt, ev, rej, batch_ctx=batch_ctx)
    ns["_flush_event_batch_context"](attempt, batch_ctx)

    assert counts["call_updates"] == [
        (
            ["call-live"],
            {"status": "ongoing", "completed_at": None, "error_message": ""},
        )
    ]


def test_ingest_event_batch_wires_prefetch_and_flush_without_touching_attempt_lock() -> (
    None
):
    src = _INGESTION_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    ingest_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "ingest_event_batch"
    )
    unparsed = ast.unparse(ingest_fn)
    assert "_prefetch_event_batch_context(attempt, events)" in unparsed
    assert "_flush_event_batch_context(attempt, batch_ctx)" in unparsed


def test_event_batch_prefetch_skips_nul_bytes_so_unstorable_scenario_key_is_rejected_alone() -> (
    None
):
    def _strip_nul(value: Any) -> Any:
        if isinstance(value, str):
            return value.replace("\x00", "")
        if isinstance(value, dict):
            return {k: _strip_nul(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_strip_nul(v) for v in value]
        return value

    stubs, counts = _base_stubs()
    stubs["storable_jsonb_strings"] = _strip_nul
    ns = _load_event_batch_namespace(stubs)
    attempt, _ = _make_attempt()

    events = [
        _event(
            1,
            "scenario_started",
            {"scenario_key": "one\x00", "world_index": 0, "scenario_attempt": 1},
            event_id="ev-1",
        ),
        _event(2, "log", {"level": "info", "message": "after"}, event_id="ev-2"),
    ]
    batch_ctx = ns["_prefetch_event_batch_context"](attempt, events)
    rejections = []
    for ev in events:
        rej = ns["_validate_event"](attempt, ev, batch_ctx=batch_ctx)
        if rej:
            rejections.append((rej["sequence"], rej["code"]))
        ns["_store_event"](attempt, ev, rej, batch_ctx=batch_ctx)
    ns["_flush_event_batch_context"](attempt, batch_ctx)

    assert rejections == [(1, "event_payload_invalid")]
    assert counts["exec_filter_queries"] == 0
    assert counts["scen_filter_queries"] == 0
    stored = [
        (row.sequence, row.accepted, row.payload)
        for row in counts["event_bulk_created_rows"]
    ]
    assert stored == [
        (1, False, None),
        (2, True, {"level": "info", "message": "after"}),
    ]
