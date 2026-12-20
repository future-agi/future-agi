"""Pytest plugin to run futureagi-sdk platform live tests in parallel under xdist.

futureagi-sdk's ``python/tests/platform/conftest.py`` records every catalog
operation called during the session in an in-process ``CALLED`` dict and checks
completeness at the end of ``test_all_operations_live.py`` via
``test_every_operation_was_called`` and ``test_context_catalog_operations_succeeded``.
Additionally, three subsets share mutable state that cannot run concurrently or
split across workers:

- ``skills_library``: ``test_context_sets_live.py`` snapshots the workspace's
  published skills library and must not overlap with tests that publish skills
  or contexts in the same workspace.
- ``sql_queries``: the backend enforces one active SQL query job per workspace
  (returning 429 on overlap), so sync and async SQL tests must run serially.
- ``sdk_generator``: ``test_generator.py`` mutates module-level ``CONTRACT``
  across tests, so all tests in that file must run in order on one worker.

This plugin bridges these invariants across ``pytest -n <N> --dist=loadgroup``:

- ``FI_SDK_CALLS_MODE=record``: assigns each conflicting subset to its own
  ``xdist_group`` (serialized on one worker while running in parallel with all
  other tests) and writes each worker's ``conftest.CALLED`` snapshot atomically
  to ``FI_SDK_CALLS_DIR/<worker>.json``.
- ``FI_SDK_CALLS_MODE=verify``: merges every worker snapshot into a read-only
  ``conftest.CALLED`` before the two completeness tests run in a single process,
  failing closed if no worker snapshots exist or if verify-phase code mutates
  ``CALLED``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

try:
    import pytest as _pytest
except ImportError:  # Unit tests run under stdlib python3 -I without pytest.
    _pytest = None  # type: ignore[assignment]

SKILLS_LIBRARY_GROUP = "skills_library"
SQL_QUERIES_GROUP = "sql_queries"
SDK_GENERATOR_GROUP = "sdk_generator"
_SKILLS_LIBRARY_NAME_TOKENS = ("skill", "context_catalog", "scoped_consumption")


def _hookimpl(**kwargs: Any) -> Any:
    if _pytest is not None:
        return _pytest.hookimpl(**kwargs)
    return lambda fn: fn


class _FrozenOutcomeList(list[str]):
    """Read-only list of recorded call outcomes during verify mode."""

    def _reject(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            "conftest.CALLED is read-only during FI_SDK_CALLS_MODE=verify"
        )

    append = _reject
    clear = _reject
    extend = _reject
    insert = _reject
    pop = _reject
    remove = _reject
    __delitem__ = _reject
    __iadd__ = _reject
    __imul__ = _reject
    __setitem__ = _reject


class _FrozenCalledDict(dict[str, list[str]]):
    """Read-only dict of merged worker CALLED records during verify mode."""

    def __init__(self, merged: dict[str, list[str]]) -> None:
        super().__init__(
            (op_id, _FrozenOutcomeList(outcomes)) for op_id, outcomes in merged.items()
        )

    def _reject(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            "conftest.CALLED is read-only during FI_SDK_CALLS_MODE=verify"
        )

    clear = _reject
    pop = _reject
    popitem = _reject
    setdefault = _reject
    update = _reject
    __delitem__ = _reject
    __ior__ = _reject
    __setitem__ = _reject


def xdist_group_for_item(path_str: str, node_name: str) -> str | None:
    """Return the xdist_group name for tests sharing mutable workspace or module state."""
    file_name = Path(path_str).name.lower()
    if file_name == "test_generator.py":
        return SDK_GENERATOR_GROUP
    lowered_name = node_name.lower()
    if file_name == "test_context_sets_live.py" or any(
        token in file_name or token in lowered_name
        for token in _SKILLS_LIBRARY_NAME_TOKENS
    ):
        return SKILLS_LIBRARY_GROUP
    if "sql" in file_name or "sql" in lowered_name:
        return SQL_QUERIES_GROUP
    return None


def find_conftest_plugin(config: Any) -> Any | None:
    """Locate the python/tests/platform conftest plugin owning CALLED."""
    for plugin in config.pluginmanager.get_plugins():
        plugin_file = getattr(plugin, "__file__", None)
        called = getattr(plugin, "CALLED", None)
        if not plugin_file or not isinstance(called, dict):
            continue
        if Path(plugin_file).name == "conftest.py":
            return plugin
    return None


def merge_call_records(calls_dir: Path) -> dict[str, list[str]]:
    """Read and merge every worker JSON record from calls_dir, failing closed."""
    if not calls_dir.is_dir():
        raise ValueError(f"FI_SDK_CALLS_DIR does not exist: {calls_dir}")
    files = sorted(calls_dir.glob("*.json"))
    if not files:
        raise ValueError(
            f"FI_SDK_CALLS_DIR contains no worker call records: {calls_dir}"
        )
    merged: dict[str, list[str]] = {}
    for record_file in files:
        payload = json.loads(record_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"Worker call record is not a JSON object: {record_file}")
        for op_id, outcomes in payload.items():
            if not isinstance(op_id, str) or not isinstance(outcomes, list):
                raise ValueError(
                    f"Malformed call record entry for {op_id!r} in {record_file}"
                )
            merged.setdefault(op_id, []).extend(str(outcome) for outcome in outcomes)
    if not merged:
        raise ValueError(f"Merged worker call records are empty in {calls_dir}")
    return merged


def write_call_record(
    calls_dir: Path, worker_id: str, called: dict[str, list[str]]
) -> Path:
    """Atomically persist one worker's CALLED dict."""
    calls_dir.mkdir(parents=True, exist_ok=True)
    target = calls_dir / f"{worker_id}.json"
    tmp = calls_dir / f".{worker_id}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(called, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)
    return target


@_hookimpl(tryfirst=True)
def pytest_collection_modifyitems(session: Any, config: Any, items: list[Any]) -> None:
    import pytest

    mode = os.environ.get("FI_SDK_CALLS_MODE", "")
    if mode == "record":
        group_markers = {
            SKILLS_LIBRARY_GROUP: pytest.mark.xdist_group(name=SKILLS_LIBRARY_GROUP),
            SQL_QUERIES_GROUP: pytest.mark.xdist_group(name=SQL_QUERIES_GROUP),
            SDK_GENERATOR_GROUP: pytest.mark.xdist_group(name=SDK_GENERATOR_GROUP),
        }
        for item in items:
            item_path = str(getattr(item, "path", getattr(item, "fspath", "")))
            group = xdist_group_for_item(item_path, item.name)
            if group is not None:
                item.add_marker(group_markers[group])
    elif mode == "verify":
        calls_dir_raw = os.environ.get("FI_SDK_CALLS_DIR", "")
        if not calls_dir_raw:
            raise pytest.UsageError(
                "FI_SDK_CALLS_DIR must be set when FI_SDK_CALLS_MODE=verify"
            )
        conftest_plugin = find_conftest_plugin(config)
        if conftest_plugin is None:
            raise pytest.UsageError(
                "Could not locate conftest.CALLED during verify phase"
            )
        try:
            merged = merge_call_records(Path(calls_dir_raw))
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc
        conftest_plugin.CALLED = _FrozenCalledDict(merged)


def pytest_configure(config: Any) -> None:
    config.addinivalue_line(
        "markers",
        "xdist_group(name): serialize tests sharing a named xdist loadgroup",
    )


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
    conftest_plugin = find_conftest_plugin(session.config)
    if conftest_plugin is None:
        return
    write_call_record(Path(calls_dir_raw), worker_id, conftest_plugin.CALLED)
