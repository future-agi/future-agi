"""Pytest plugin to run futureagi-sdk platform live tests in parallel under xdist.

futureagi-sdk's ``python/tests/platform/conftest.py`` records every catalog
operation called during the session in an in-process ``CALLED`` dict and checks
completeness at the end of ``test_all_operations_live.py`` via
``test_every_operation_was_called`` and ``test_context_catalog_operations_succeeded``.
Additionally, ``test_context_sets_live.py`` snapshots the workspace's published
skills library, so it must not run concurrently with other tests that publish
skills or contexts in the same workspace.

This plugin bridges both invariants across ``pytest -n <N> --dist=loadgroup``:

- ``FI_SDK_CALLS_MODE=record``: assigns shared-library skills/context tests to
  one ``xdist_group`` (serialized on one worker) and writes each worker's
  ``conftest.CALLED`` snapshot atomically to ``FI_SDK_CALLS_DIR/<worker>.json``.
- ``FI_SDK_CALLS_MODE=verify``: merges every worker snapshot back into
  ``conftest.CALLED`` before the two completeness tests run in a single process,
  failing closed if no worker snapshots or no recorded calls exist.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

SKILLS_LIBRARY_GROUP = "skills_library"
_SKILLS_LIBRARY_NAME_TOKENS = ("skills", "context_catalog", "scoped_consumption")


def is_skills_library_item(path_str: str, node_name: str) -> bool:
    """Return True if a test mutates or snapshots the shared skills library."""
    if Path(path_str).name == "test_context_sets_live.py":
        return True
    lowered = node_name.lower()
    return any(token in lowered for token in _SKILLS_LIBRARY_NAME_TOKENS)


def find_called_dict(config: Any) -> dict[str, list[str]] | None:
    """Locate conftest.CALLED loaded by pytest for python/tests/platform."""
    for plugin in config.pluginmanager.get_plugins():
        plugin_file = getattr(plugin, "__file__", None)
        called = getattr(plugin, "CALLED", None)
        if not plugin_file or not isinstance(called, dict):
            continue
        if Path(plugin_file).name == "conftest.py":
            return called
    return None


def merge_call_records(calls_dir: Path) -> dict[str, list[str]]:
    """Read and merge every worker JSON record from calls_dir, failing closed."""
    if not calls_dir.is_dir():
        raise ValueError(f"FI_SDK_CALLS_DIR does not exist: {calls_dir}")
    files = sorted(calls_dir.glob("*.json"))
    if not files:
        raise ValueError(f"FI_SDK_CALLS_DIR contains no worker call records: {calls_dir}")
    merged: dict[str, list[str]] = {}
    for record_file in files:
        payload = json.loads(record_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"Worker call record is not a JSON object: {record_file}")
        for op_id, outcomes in payload.items():
            if not isinstance(op_id, str) or not isinstance(outcomes, list):
                raise ValueError(f"Malformed call record entry for {op_id!r} in {record_file}")
            merged.setdefault(op_id, []).extend(str(outcome) for outcome in outcomes)
    if not merged:
        raise ValueError(f"Merged worker call records are empty in {calls_dir}")
    return merged


def write_call_record(calls_dir: Path, worker_id: str, called: dict[str, list[str]]) -> Path:
    """Atomically persist one worker's CALLED dict."""
    calls_dir.mkdir(parents=True, exist_ok=True)
    target = calls_dir / f"{worker_id}.json"
    tmp = calls_dir / f".{worker_id}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(called, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)
    return target


def pytest_collection_modifyitems(session: Any, config: Any, items: list[Any]) -> None:
    import pytest

    mode = os.environ.get("FI_SDK_CALLS_MODE", "")
    if mode == "record":
        group_marker = pytest.mark.xdist_group(name=SKILLS_LIBRARY_GROUP)
        for item in items:
            item_path = str(getattr(item, "path", getattr(item, "fspath", "")))
            if is_skills_library_item(item_path, item.name):
                item.add_marker(group_marker)
    elif mode == "verify":
        calls_dir_raw = os.environ.get("FI_SDK_CALLS_DIR", "")
        if not calls_dir_raw:
            raise pytest.UsageError("FI_SDK_CALLS_DIR must be set when FI_SDK_CALLS_MODE=verify")
        called = find_called_dict(config)
        if called is None:
            raise pytest.UsageError("Could not locate conftest.CALLED during verify phase")
        try:
            merged = merge_call_records(Path(calls_dir_raw))
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc
        for op_id, outcomes in merged.items():
            called.setdefault(op_id, []).extend(outcomes)


def pytest_configure(config: Any) -> None:
    config.addinivalue_line(
        "markers",
        "xdist_group(name): serialize tests sharing a named xdist loadgroup",
    )


pytest_collection_modifyitems.tryfirst = True  # type: ignore[attr-defined]


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    if os.environ.get("FI_SDK_CALLS_MODE", "") != "record":
        return
    calls_dir_raw = os.environ.get("FI_SDK_CALLS_DIR", "")
    if not calls_dir_raw:
        return
    workerinput = getattr(session.config, "workerinput", None)
    if workerinput is not None:
        worker_id = str(workerinput.get("workerid", f"pid-{os.getpid()}"))
    else:
        # On the xdist controller process, individual workers write their own records.
        numprocesses = session.config.getoption("numprocesses", default=None)
        if numprocesses:
            return
        worker_id = "main"
    called = find_called_dict(session.config)
    if called is None:
        return
    write_call_record(Path(calls_dir_raw), worker_id, called)
