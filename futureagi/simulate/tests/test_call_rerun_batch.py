"""Unit tests for batched call rerun reset (clear_calls_for_rerun_batch)."""

from __future__ import annotations

import ast
import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_SIMULATE_DIR = Path(__file__).resolve().parents[1]
_CALL_RERUN_PATH = _SIMULATE_DIR / "services" / "call_rerun.py"
_HOSTED_HARNESS_PATH = _SIMULATE_DIR / "services" / "hosted_harness.py"
_MODELS_PATH = _SIMULATE_DIR / "models" / "test_execution.py"


def _load_batch_namespace(stubs: dict[str, Any]) -> dict[str, Any]:
    """Extract and execute _RERUN_RESET_BATCH_SIZE, _CALL_RERUN_BULK_UPDATE_FIELDS,
    and clear_calls_for_rerun_batch with injected ORM stubs (zero Django DB needed)."""
    src = _CALL_RERUN_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    wanted = {
        "_RERUN_RESET_BATCH_SIZE",
        "_CALL_RERUN_BULK_UPDATE_FIELDS",
        "clear_calls_for_rerun_batch",
    }
    selected: list[ast.stmt] = [
        ast.ImportFrom(
            module="__future__",
            names=[ast.alias(name="annotations", asname=None)],
            level=0,
        )
    ]
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            # Strip lazy Django/tracer imports inside the function so stubs are used.
            cleaned = ast.FunctionDef(
                name=node.name,
                args=node.args,
                body=[
                    stmt for stmt in node.body if not isinstance(stmt, ast.ImportFrom)
                ],
                decorator_list=node.decorator_list,
                returns=node.returns,
                type_comment=node.type_comment,
                type_params=getattr(node, "type_params", []),
            )
            ast.fix_missing_locations(cleaned)
            selected.append(cleaned)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in wanted:
                    selected.append(node)
    mod = ast.Module(body=selected, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns: dict[str, Any] = dict(stubs)
    exec(compile(mod, str(_CALL_RERUN_PATH), "exec"), ns)  # noqa: S102
    return ns


def test_clear_calls_for_rerun_batch_uses_bulk_ops_and_deterministic_lock_order() -> (
    None
):
    recorded: dict[str, list[Any]] = {
        "locked_chunks": [],
        "bulk_created": [],
        "transcript_deletes": [],
        "chat_deletes": [],
        "retired": [],
        "hidden_logs": [],
        "bulk_updated": [],
    }
    snap_counter = 0

    class FakeCallManager:
        def select_for_update(self) -> FakeCallManager:
            return self

        def filter(self, *, pk__in: list[str]) -> FakeCallManager:
            self._pks = list(pk__in)
            return self

        def order_by(self, field: str) -> FakeCallManager:
            assert field == "pk"
            recorded["locked_chunks"].append(list(self._pks))
            return self

        def values_list(self, *_fields: str) -> list[tuple[str, dict[str, Any]]]:
            return [(pk, {"locked": pk}) for pk in self._pks]

        def bulk_update(self, objs: list[Any], fields: tuple[str, ...]) -> None:
            recorded["bulk_updated"].append(([o.pk for o in objs], fields))

    class FakeSnapManager:
        def bulk_create(self, snaps: list[Any]) -> list[Any]:
            nonlocal snap_counter
            created = []
            for s in snaps:
                snap_counter += 1
                s.id = f"snap-{snap_counter}"
                created.append(s)
            recorded["bulk_created"].append(len(created))
            return created

    def _delete_manager(bucket: str) -> Any:
        class _Mgr:
            def filter(self, *, call_execution_id__in: list[str]) -> Any:
                ids = list(call_execution_id__in)

                def _delete() -> tuple[int, dict[str, Any]]:
                    recorded[bucket].append(ids)
                    return (len(ids), {})

                return SimpleNamespace(delete=_delete)

        return _Mgr()

    stubs: dict[str, Any] = {
        "Sequence": Any,
        "Any": Any,
        "transaction": SimpleNamespace(atomic=contextlib.nullcontext),
        "timezone": SimpleNamespace(now=lambda: "2026-12-18T00:00:00Z"),
        "CallExecution": SimpleNamespace(objects=FakeCallManager()),
        "CallExecutionSnapshot": SimpleNamespace(objects=FakeSnapManager()),
        "CallTranscript": SimpleNamespace(
            objects=_delete_manager("transcript_deletes")
        ),
        "SDKPromptChatSend": SimpleNamespace(objects=_delete_manager("chat_deletes")),
        "attempt_end": lambda call: f"end-{call.pk}",
        "_strip_recordings_if_needed": lambda call, memo: (False, frozenset()),
        "_build_call_snapshot": lambda call, **kw: SimpleNamespace(
            call_pk=call.pk, id=None
        ),
        "retire_call_investigations": lambda ids: recorded["retired"].append(list(ids)),
        "hide_earlier_call_logs": lambda ids: recorded["hidden_logs"].append(list(ids)),
        "closed_attempt_metadata": lambda meta, **kw: {
            "prev": meta,
            "snapshot_id": kw["snapshot_id"],
            "keep": kw["keep_metadata_keys"],
        },
    }

    ns = _load_batch_namespace(stubs)
    batch_fn = ns["clear_calls_for_rerun_batch"]

    def _make_call(pk: str) -> Any:
        c = SimpleNamespace(
            pk=pk,
            id=pk,
            call_metadata={"orig": pk},
            updated_at=None,
            was_reset=False,
        )
        c.reset_to_default = lambda save=True: setattr(c, "was_reset", not save)
        return c

    # Deliberately pass unsorted PKs across 5 calls with chunk_size=2 -> 3 chunks (2, 2, 1).
    calls = [_make_call(pk) for pk in ("c-5", "c-2", "c-4", "c-1", "c-3")]
    count = batch_fn(calls, keep_metadata_keys=("row_data",), chunk_size=2)

    assert count == 5
    # Each chunk is sorted deterministically by PK before locking.
    assert recorded["locked_chunks"] == [["c-2", "c-5"], ["c-1", "c-4"], ["c-3"]]
    assert recorded["bulk_created"] == [2, 2, 1]
    assert recorded["transcript_deletes"] == [["c-2", "c-5"], ["c-1", "c-4"], ["c-3"]]
    assert recorded["chat_deletes"] == [["c-2", "c-5"], ["c-1", "c-4"], ["c-3"]]
    assert recorded["retired"] == [["c-2", "c-5"], ["c-1", "c-4"], ["c-3"]]
    assert recorded["hidden_logs"] == [["c-2", "c-5"], ["c-1", "c-4"], ["c-3"]]
    assert [pks for pks, _ in recorded["bulk_updated"]] == [
        ["c-2", "c-5"],
        ["c-1", "c-4"],
        ["c-3"],
    ]
    for call in calls:
        assert call.was_reset is True
        assert call.call_metadata["prev"] == {"locked": call.pk}
        assert call.call_metadata["snapshot_id"].startswith("snap-")
        assert call.updated_at == "2026-12-18T00:00:00Z"


def test_clear_calls_for_rerun_batch_returns_zero_on_empty_input() -> None:
    stubs: dict[str, Any] = {
        "Sequence": Any,
        "Any": Any,
        "transaction": SimpleNamespace(atomic=contextlib.nullcontext),
        "CallExecution": None,
        "CallExecutionSnapshot": None,
    }
    ns = _load_batch_namespace(stubs)
    assert ns["clear_calls_for_rerun_batch"]([]) == 0


def test_hosted_harness_rerun_paths_use_clear_calls_for_rerun_batch() -> None:
    src = _HOSTED_HARNESS_PATH.read_text(encoding="utf-8")
    assert "clear_calls_for_rerun_batch(" in src
    assert (
        "for allocation in allocations:\n            clear_call_for_rerun(" not in src
    )


def test_bulk_update_fields_cover_every_reset_to_default_attribute() -> None:
    call_rerun_tree = ast.parse(_CALL_RERUN_PATH.read_text(encoding="utf-8"))
    bulk_fields: set[str] = set()
    for node in call_rerun_tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "_CALL_RERUN_BULK_UPDATE_FIELDS"
                    and isinstance(node.value, ast.Tuple)
                ):
                    for elt in node.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            bulk_fields.add(elt.value)

    models_tree = ast.parse(_MODELS_PATH.read_text(encoding="utf-8"))
    reset_attrs: set[str] = set()
    for model_node in ast.walk(models_tree):
        if (
            isinstance(model_node, ast.FunctionDef)
            and model_node.name == "reset_to_default"
        ):
            for child in ast.walk(model_node):
                if isinstance(child, ast.Assign):
                    for target in child.targets:
                        if (
                            isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name)
                            and target.value.id == "self"
                        ):
                            reset_attrs.add(target.attr)
            break

    assert reset_attrs, "reset_to_default not found"
    missing = reset_attrs - bulk_fields
    assert not missing, f"reset_to_default fields missing from bulk_update: {missing}"
    assert "updated_at" in bulk_fields
