"""Unit tests verifying scan_clustering defers embedding_manager import and feed baseline fails open."""

from __future__ import annotations

import importlib
import importlib.abc
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock


class _BlockingFinder(importlib.abc.MetaPathFinder):
    def __init__(self, blocked: str) -> None:
        self._blocked = blocked

    def find_spec(self, fullname: str, path=None, target=None):
        if fullname == self._blocked or fullname.startswith(f"{self._blocked}."):
            raise ImportError(f"blocked optional dependency: {fullname}")
        return None


def _stub_scan_clustering_deps() -> dict[str, types.ModuleType | None]:
    stub_names = [
        "django",
        "django.db",
        "django.utils",
        "agentic_eval",
        "agentic_eval.core",
        "agentic_eval.core.database",
        "agentic_eval.core.database.ch_vector",
        "tracer.models",
        "tracer.models.trace_error_analysis",
        "tracer.models.trace_scan",
        "tracer.services",
        "tracer.services.clickhouse",
        "tracer.services.clickhouse.clustering_tables",
        "tracer.services.clickhouse.v2",
        "tracer.services.clickhouse.v2.trajectory_hydration",
        "tracer.services.grouping",
        "tracer.services.grouping.human_edits",
        "tracer.types",
        "tracer.types.scan_types",
        "tracer.utils",
        "tracer.utils.semantic_conventions",
    ]
    saved: dict[str, types.ModuleType | None] = {}
    for name in stub_names:
        saved[name] = sys.modules.get(name)
        mod = types.ModuleType(name)
        mod.__getattr__ = lambda _attr: MagicMock()  # type: ignore[method-assign]
        sys.modules[name] = mod
    return saved


def _restore_modules(saved: dict[str, types.ModuleType | None]) -> None:
    for name, prev in saved.items():
        if prev is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prev


def test_importing_scan_clustering_does_not_eagerly_import_embedding_manager() -> None:
    target = "tracer.queries.scan_clustering"
    blocked = "agentic_eval.core.embeddings"
    saved = _stub_scan_clustering_deps()
    saved[target] = sys.modules.pop(target, None)
    for key in list(sys.modules):
        if key == blocked or key.startswith(f"{blocked}."):
            saved[key] = sys.modules.pop(key)

    finder = _BlockingFinder(blocked)
    sys.meta_path.insert(0, finder)
    try:
        mod = importlib.import_module(target)
        assert callable(mod.find_success_trace_baseline)
        assert callable(mod.get_cluster_trace_embeddings)
    finally:
        sys.meta_path.remove(finder)
        _restore_modules(saved)


def test_embed_texts_lazily_imports_model_manager() -> None:
    target = "tracer.queries.scan_clustering"
    em_name = "agentic_eval.core.embeddings.embedding_manager"
    saved = _stub_scan_clustering_deps()
    saved[target] = sys.modules.pop(target, None)
    for name in ("agentic_eval.core.embeddings", em_name):
        saved[name] = sys.modules.get(name)

    calls: list[str] = []

    def _fake_embed(text: str) -> list[float]:
        calls.append(text)
        return [float(len(text))]

    em_pkg = types.ModuleType("agentic_eval.core.embeddings")
    em_mod = types.ModuleType(em_name)
    em_mod.model_manager = SimpleNamespace(  # type: ignore[attr-defined]
        text_model=_fake_embed
    )
    sys.modules["agentic_eval.core.embeddings"] = em_pkg
    sys.modules[em_name] = em_mod
    try:
        mod = importlib.import_module(target)
        assert mod.embed_texts(["hi", "hello"]) == [[2.0], [5.0]]
        assert calls == ["hi", "hello"]
    finally:
        _restore_modules(saved)


def test_passing_baseline_trace_ids_degrades_gracefully_on_import_error() -> None:
    import ast
    from pathlib import Path

    feed_path = Path(__file__).resolve().parents[1] / "queries" / "feed.py"
    tree = ast.parse(feed_path.read_text(encoding="utf-8"), filename=str(feed_path))
    fn_nodes: list[ast.stmt] = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_passing_baseline_trace_ids"
    ]
    assert len(fn_nodes) == 1

    warnings: list[tuple[str, dict[str, object]]] = []
    ns: dict[str, object] = {
        "_baseline_cache_key": lambda cid, pid, k: f"k:{cid}:{pid}:{k}",
        "cache": SimpleNamespace(get=lambda _k: None, set=lambda *_a: None),
        "logger": SimpleNamespace(warning=lambda msg, **kw: warnings.append((msg, kw))),
        "_BASELINE_CACHE_TTL": 300,
    }
    exec(
        compile(ast.Module(body=fn_nodes, type_ignores=[]), str(feed_path), "exec"), ns
    )

    saved_sc = sys.modules.pop("tracer.queries.scan_clustering", None)
    finder = _BlockingFinder("tracer.queries.scan_clustering")
    sys.meta_path.insert(0, finder)
    try:
        fn = ns["_passing_baseline_trace_ids"]
        assert callable(fn)
        assert fn("cluster-1", "proj-1", ["t-1"]) == []
        assert len(warnings) == 1
    finally:
        sys.meta_path.remove(finder)
        if saved_sc is not None:
            sys.modules["tracer.queries.scan_clustering"] = saved_sc
