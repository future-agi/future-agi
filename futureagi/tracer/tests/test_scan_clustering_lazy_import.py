"""Tests for deferred embedding_manager import in scan_clustering and fail-open baseline lookup."""

from __future__ import annotations

import ast
import importlib
import sys
import types
from importlib.abc import MetaPathFinder
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


class _BlockingFinder(MetaPathFinder):
    """Meta-path finder that raises ImportError for a blocked module prefix."""

    def __init__(self, blocked_prefix: str) -> None:
        self._blocked_prefix = blocked_prefix

    def find_spec(self, fullname: str, path: object = None, target: object = None):
        if fullname == self._blocked_prefix or fullname.startswith(
            f"{self._blocked_prefix}."
        ):
            raise ImportError(f"blocked optional import: {fullname}")
        return None


def _stub_scan_clustering_deps(monkeypatch: pytest.MonkeyPatch) -> None:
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
    if "structlog" not in stub_names:
        stub_names.append("structlog")
    for name in stub_names:
        mod = types.ModuleType(name)
        mod.__getattr__ = lambda _attr: MagicMock()  # type: ignore[method-assign]
        monkeypatch.setitem(sys.modules, name, mod)


def test_importing_scan_clustering_does_not_eagerly_import_embedding_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = "tracer.queries.scan_clustering"
    blocked = "agentic_eval.core.embeddings"
    _stub_scan_clustering_deps(monkeypatch)
    monkeypatch.delitem(sys.modules, target, raising=False)
    for key in list(sys.modules):
        if key == blocked or key.startswith(f"{blocked}."):
            monkeypatch.delitem(sys.modules, key, raising=False)

    finder = _BlockingFinder(blocked)
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    mod = importlib.import_module(target)
    assert callable(mod.find_success_trace_baseline)
    assert callable(mod.get_cluster_trace_embeddings)


def test_embed_texts_lazily_imports_model_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = "tracer.queries.scan_clustering"
    em_name = "agentic_eval.core.embeddings.embedding_manager"
    _stub_scan_clustering_deps(monkeypatch)
    monkeypatch.delitem(sys.modules, target, raising=False)

    calls: list[str] = []

    def _fake_embed(text: str) -> list[float]:
        calls.append(text)
        return [float(len(text))]

    em_pkg = types.ModuleType("agentic_eval.core.embeddings")
    em_mod = types.ModuleType(em_name)
    em_mod.model_manager = SimpleNamespace(  # type: ignore[attr-defined]
        text_model=_fake_embed
    )
    monkeypatch.setitem(sys.modules, "agentic_eval.core.embeddings", em_pkg)
    monkeypatch.setitem(sys.modules, em_name, em_mod)

    mod = importlib.import_module(target)
    assert mod.embed_texts(["hi", "hello"]) == [[2.0], [5.0]]
    assert calls == ["hi", "hello"]


def test_passing_baseline_trace_ids_degrades_gracefully_on_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    monkeypatch.delitem(sys.modules, "tracer.queries.scan_clustering", raising=False)
    finder = _BlockingFinder("tracer.queries.scan_clustering")
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    fn = ns["_passing_baseline_trace_ids"]
    assert callable(fn)
    assert fn("cluster-1", "proj-1", ["t-1"]) == []
    assert len(warnings) == 1
