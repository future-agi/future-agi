"""Unit tests ensuring HTTP evidence drafting processes at most one batch synchronously."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_SERVICE_PATH = Path(__file__).resolve().parents[1] / "services" / "evidence_drafts.py"
_TASKS_PATH = Path(__file__).resolve().parents[1] / "tasks" / "evidence_drafts.py"


def _extract_functions(
    path: Path, names: set[str], extra_ns: dict[str, Any]
) -> dict[str, Any]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    selected: list[ast.stmt] = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    ns: dict[str, Any] = dict(extra_ns)
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), ns)
    return ns


class _NoopAtomic:
    def __enter__(self) -> _NoopAtomic:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _make_harness(
    *,
    batches: list[list[Any]],
    starting_data: str = "ready",
    ready_batch_indices: set[int] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ready_batches = set(ready_batch_indices or ())
    state: dict[str, Any] = {
        "batch_reads": 0,
        "continued": [],
        "bulk_updates": [],
        "enqueued": [],
        "scheduled_conv": [],
        "on_commit_cbs": [],
        "cursor": 0,
        "remaining": sum(len(b) for b in batches),
    }

    class _CasesMgr:
        def filter(self, **kw: Any) -> _CasesMgr:
            self._filter_kw = kw
            return self

        def select_for_update(self, **_kw: Any) -> _CasesMgr:
            return self

        def order_by(self, *_a: Any) -> _CasesMgr:
            return self

        def __getitem__(self, _sl: slice) -> list[Any]:
            idx = state["cursor"]
            if idx >= len(batches):
                return []
            return list(batches[idx])

        def __iter__(self):
            idx = state["cursor"]
            if idx >= len(batches):
                return iter(())
            return iter(batches[idx])

        def exists(self) -> bool:
            return state["cursor"] < len(batches) and state["remaining"] > 0

        def update(self, **kw: Any) -> int:
            state["bulk_updates"].append(kw)
            state["remaining"] = 0
            state["cursor"] = len(batches)
            return 1

    imp = SimpleNamespace(
        id="imp-1",
        organization_id="org-1",
        environment_id="env-1",
        drafting_job_id=None,
        drafting_stopped_at=None,
        starting_data=starting_data,
        source_kind="session",
        created_by=SimpleNamespace(id="user-1"),
        cases=_CasesMgr(),
        save=MagicMock(),
    )

    class _ImportMgr:
        def filter(self, **_kw: Any) -> _ImportMgr:
            return self

        def select_for_update(self, **_kw: Any) -> _ImportMgr:
            return self

        def select_related(self, *_a: Any) -> _ImportMgr:
            return self

        def first(self) -> Any:
            return imp

        def get(self, **_kw: Any) -> Any:
            return imp

    def _read_batch_evidence(_imp: Any, _batch: list[Any]) -> dict[str, Any]:
        state["batch_reads"] += 1
        return {}

    def _read_batch(_locked: Any, cases: list[Any], _ev: Any, **_kw: Any) -> None:
        idx = state["cursor"]
        if idx not in ready_batches:
            for c in cases:
                c.status = "duplicate"
        state["cursor"] += 1
        state["remaining"] = max(0, state["remaining"] - len(cases))

    def _on_commit(cb: Any) -> None:
        state["on_commit_cbs"].append(cb)
        cb()

    import sys
    import types

    def _mod(name: str, **attrs: Any) -> types.ModuleType:
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        return m

    fake_modules = {
        "simulate.selectors.evidence_import": _mod(
            "simulate.selectors.evidence_import", is_production=lambda _i: False
        ),
        "simulate.services.evidence_import": _mod(
            "simulate.services.evidence_import",
            RepeatReads=lambda: SimpleNamespace(),
            lock_import_environment=lambda _eid: SimpleNamespace(id="env-1"),
            read_batch=_read_batch,
            read_repeat_candidates=lambda *_a, **_kw: SimpleNamespace(),
            source_keys=lambda *_a, **_kw: [],
        ),
        "simulate.services.hosted_harness_conversation": _mod(
            "simulate.services.hosted_harness_conversation",
            enqueue_message=lambda job, **kw: (
                state["enqueued"].append(kw),
                (SimpleNamespace(id="conv-1"), SimpleNamespace(id="cmd-1"), True),
            )[1],
        ),
        "simulate.services.hosted_harness_ingress": _mod(
            "simulate.services.hosted_harness_ingress",
            _public_base_url=lambda _r: "https://example.test",
        ),
        "simulate.tasks.hosted_harness_conversation": _mod(
            "simulate.tasks.hosted_harness_conversation",
            schedule_conversation_runtime=lambda cid, url: state[
                "scheduled_conv"
            ].append((cid, url)),
        ),
    }
    saved_mods = {k: sys.modules.get(k) for k in fake_modules}
    sys.modules.update(fake_modules)

    def _fake_block(cases: list[Any], _reason: str) -> None:
        for c in cases:
            c.status = "blocked"

    ns = _extract_functions(
        _SERVICE_PATH,
        {"start_next_batch"},
        {
            "EvidenceImport": SimpleNamespace(
                no_workspace_objects=_ImportMgr(),
                StartingData=SimpleNamespace(BLOCKED="blocked"),
                StopReason=SimpleNamespace(USAGE_LIMIT="usage_limit"),
            ),
            "EvidenceImportCase": SimpleNamespace(
                Status=SimpleNamespace(
                    QUEUED="queued", PENDING="pending", BLOCKED="blocked"
                ),
                ReasonCode=SimpleNamespace(NONE="none"),
            ),
            "DRAFT_BATCH": 2,
            "NO_STARTING_STATE": "No starting state",
            "REASON_LENGTH": 200,
            "REASON_CODES": {"No starting state": "no_starting_state"},
            "ORIGIN": "evidence_draft",
            "read_batch_evidence": _read_batch_evidence,
            "transaction": SimpleNamespace(
                atomic=lambda: _NoopAtomic(), on_commit=_on_commit
            ),
            "_block": _fake_block,
            "check_harness_action": lambda *_a: {"allowed": True},
            "_stop": MagicMock(),
            "_drafting_job": lambda _env, _locked: SimpleNamespace(id="dj-1"),
            "turn_message": lambda *_a, **_kw: "draft prompt",
            "timezone": SimpleNamespace(now=lambda: datetime(2026, 12, 18, tzinfo=UTC)),
            "logger": SimpleNamespace(info=MagicMock(), exception=MagicMock()),
            "_continue_later": lambda eid: state["continued"].append(eid),
        },
    )
    state["saved_mods"] = saved_mods
    return ns, state


def _cleanup_mods(state: dict[str, Any]) -> None:
    import sys

    for k, prev in state["saved_mods"].items():
        if prev is None:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = prev


def test_http_draft_processes_at_most_one_batch_and_schedules_async_continuation() -> (
    None
):
    batches = [
        [
            SimpleNamespace(
                id="c1", status="queued", parts=None, variant=0, source_id="s1"
            )
        ],
        [
            SimpleNamespace(
                id="c2", status="queued", parts=None, variant=0, source_id="s2"
            )
        ],
        [
            SimpleNamespace(
                id="c3", status="queued", parts=None, variant=0, source_id="s3"
            )
        ],
    ]
    ns, state = _make_harness(batches=batches, ready_batch_indices=set())
    try:
        result = ns["start_next_batch"]("imp-1", max_batches=1)
        assert result is None
        assert state["batch_reads"] == 1
        assert state["continued"] == ["imp-1"]
    finally:
        _cleanup_mods(state)

    source = _SERVICE_PATH.read_text(encoding="utf-8")
    assert "max_batches=1" in source


def test_blocked_starting_data_blocks_all_remaining_queued_in_single_batch_pass() -> (
    None
):
    batches = [
        [
            SimpleNamespace(
                id="c1", status="queued", parts=None, variant=0, source_id="s1"
            )
        ],
        [
            SimpleNamespace(
                id="c2", status="queued", parts=None, variant=0, source_id="s2"
            )
        ],
    ]
    ns, state = _make_harness(
        batches=batches, starting_data="blocked", ready_batch_indices={0, 1}
    )
    try:
        result = ns["start_next_batch"]("imp-1", max_batches=1)
        assert result is None
        assert state["batch_reads"] == 1
        assert len(state["bulk_updates"]) == 1
        assert state["bulk_updates"][0]["status"] == "blocked"
        assert state["continued"] == []
    finally:
        _cleanup_mods(state)


def test_background_start_next_batch_chains_across_duplicate_batches() -> None:
    batches = [
        [
            SimpleNamespace(
                id="c1", status="queued", parts=None, variant=0, source_id="s1"
            )
        ],
        [
            SimpleNamespace(
                id="c2",
                status="queued",
                parts=None,
                variant=0,
                source_id="s2",
                shows="s",
            )
        ],
    ]
    ns, state = _make_harness(batches=batches, ready_batch_indices={1})
    try:
        result = ns["start_next_batch"]("imp-1")
        assert result is not None
        assert result.id == "conv-1"
        assert state["batch_reads"] == 2
        assert state["continued"] == []
    finally:
        _cleanup_mods(state)


def test_continue_evidence_drafting_task_wired_for_background_chaining() -> None:
    tasks_src = _TASKS_PATH.read_text(encoding="utf-8")
    assert "def continue_evidence_drafting(" in tasks_src
    assert "def schedule_next_batch(" in tasks_src
    assert "_next_batch(evidence_import_id, settled=False)" in tasks_src
