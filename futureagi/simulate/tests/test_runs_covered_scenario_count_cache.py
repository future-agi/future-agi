"""Unit tests for watermark-keyed caching in _covered_scenario_count."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.views import run_test as run_test_views


class _InMemoryCache:
    def __init__(self) -> None:
        self.store: dict[str, int] = {}
        self.get_calls: list[str] = []
        self.set_calls: list[tuple[str, int, int | None]] = []

    def get(self, key: str):
        self.get_calls.append(key)
        return self.store.get(key)

    def set(self, key: str, value: int, timeout: int | None = None) -> None:
        self.set_calls.append((key, value, timeout))
        self.store[key] = value


class _FakeQuerySet:
    def __init__(self, watermark: dict, rows: list[tuple]) -> None:
        self._watermark = watermark
        self._rows = rows
        self.aggregate_calls = 0
        self.values_list_calls = 0

    def filter(self, **_kwargs):
        return self

    def aggregate(self, **_kwargs):
        self.aggregate_calls += 1
        return dict(self._watermark)

    def values_list(self, *_args, **_kwargs):
        self.values_list_calls += 1
        return list(self._rows)


def test_covered_scenario_count_hits_cache_and_skips_metadata_scan_when_unchanged() -> (
    None
):
    fake_cache = _InMemoryCache()
    ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
    qs = _FakeQuerySet(
        watermark={
            "execution_count": 2,
            "max_id": "exec-2",
            "max_created_at": ts,
            "max_updated_at": ts,
        },
        rows=[
            (["native-1"], ["k1", "k2"]),
            (["native-1"], ["k2", "k3"]),
        ],
    )
    run_test = SimpleNamespace(id="rt-1")

    with (
        patch.object(run_test_views, "user_executions", return_value=qs),
        patch.object(run_test_views, "cache", fake_cache),
    ):
        first = run_test_views._covered_scenario_count(run_test)
        second = run_test_views._covered_scenario_count(run_test)

    assert first == 3
    assert second == 3
    assert qs.aggregate_calls == 2
    assert qs.values_list_calls == 1
    assert len(fake_cache.set_calls) == 1


def test_covered_scenario_count_recomputes_when_execution_watermark_changes() -> None:
    fake_cache = _InMemoryCache()
    ts1 = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
    ts2 = datetime(2026, 12, 18, 6, 5, 0, tzinfo=UTC)
    qs1 = _FakeQuerySet(
        watermark={
            "execution_count": 1,
            "max_id": "exec-1",
            "max_created_at": ts1,
            "max_updated_at": ts1,
        },
        rows=[(["s1", "s2"], None)],
    )
    qs2 = _FakeQuerySet(
        watermark={
            "execution_count": 2,
            "max_id": "exec-2",
            "max_created_at": ts2,
            "max_updated_at": ts2,
        },
        rows=[(["s1", "s2"], None), (["s2", "s3", "s4"], None)],
    )
    run_test = SimpleNamespace(id="rt-2")

    with patch.object(run_test_views, "cache", fake_cache):
        with patch.object(run_test_views, "user_executions", return_value=qs1):
            first = run_test_views._covered_scenario_count(run_test)
        with patch.object(run_test_views, "user_executions", return_value=qs2):
            second = run_test_views._covered_scenario_count(run_test)

    assert first == 2
    assert second == 4
    assert qs1.values_list_calls == 1
    assert qs2.values_list_calls == 1
    assert len(fake_cache.set_calls) == 2
    assert fake_cache.set_calls[0][0] != fake_cache.set_calls[1][0]


def test_covered_scenario_count_fails_open_when_cache_backend_errors() -> None:
    failing_cache = MagicMock()
    failing_cache.get.side_effect = RuntimeError("redis unavailable")
    failing_cache.set.side_effect = RuntimeError("redis unavailable")
    ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
    qs = _FakeQuerySet(
        watermark={
            "execution_count": 1,
            "max_id": "exec-1",
            "max_created_at": ts,
            "max_updated_at": ts,
        },
        rows=[(["native-1"], ["k1", "k2"])],
    )
    run_test = SimpleNamespace(id="rt-3")

    with (
        patch.object(run_test_views, "user_executions", return_value=qs),
        patch.object(run_test_views, "cache", failing_cache),
    ):
        result = run_test_views._covered_scenario_count(run_test)

    assert result == 2
    assert qs.values_list_calls == 1


def test_covered_scenario_count_returns_zero_for_empty_executions_without_scanning() -> (
    None
):
    fake_cache = _InMemoryCache()
    qs = _FakeQuerySet(
        watermark={
            "execution_count": 0,
            "max_id": None,
            "max_created_at": None,
            "max_updated_at": None,
        },
        rows=[],
    )
    run_test = SimpleNamespace(id="rt-empty")

    with (
        patch.object(run_test_views, "user_executions", return_value=qs),
        patch.object(run_test_views, "cache", fake_cache),
    ):
        result = run_test_views._covered_scenario_count(run_test)

    assert result == 0
    assert qs.aggregate_calls == 1
    assert qs.values_list_calls == 0
    assert fake_cache.get_calls == []
    assert fake_cache.set_calls == []


def test_covered_scenario_count_query_count_is_constant_for_one_vs_many_runs() -> None:
    fake_cache = _InMemoryCache()
    ts1 = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
    ts5 = datetime(2026, 12, 18, 6, 5, 0, tzinfo=UTC)
    qs_one = _FakeQuerySet(
        watermark={
            "execution_count": 1,
            "max_id": "exec-1",
            "max_created_at": ts1,
            "max_updated_at": ts1,
        },
        rows=[(["s1"], ["k1"])],
    )
    qs_many = _FakeQuerySet(
        watermark={
            "execution_count": 5,
            "max_id": "exec-5",
            "max_created_at": ts5,
            "max_updated_at": ts5,
        },
        rows=[(["s1"], [f"k{i}"]) for i in range(1, 6)],
    )
    run_test = SimpleNamespace(id="rt-const")

    with patch.object(run_test_views, "cache", fake_cache):
        with patch.object(run_test_views, "user_executions", return_value=qs_one):
            assert run_test_views._covered_scenario_count(run_test) == 1
            assert run_test_views._covered_scenario_count(run_test) == 1
        with patch.object(run_test_views, "user_executions", return_value=qs_many):
            assert run_test_views._covered_scenario_count(run_test) == 5
            assert run_test_views._covered_scenario_count(run_test) == 5

    # Both 1-run and 5-run querysets execute identical constant DB calls:
    # 2 aggregate calls (cold + warm) and 1 values_list scan (cold only).
    assert qs_one.aggregate_calls == qs_many.aggregate_calls == 2
    assert qs_one.values_list_calls == qs_many.values_list_calls == 1


def test_covered_scenario_count_invalidates_when_total_scenarios_changes_in_place_without_updated_at() -> (
    None
):
    fake_cache = _InMemoryCache()
    ts = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
    qs_before = _FakeQuerySet(
        watermark={
            "execution_count": 1,
            "max_id": "exec-1",
            "max_created_at": ts,
            "max_updated_at": ts,
            "total_scenarios_sum": 1,
        },
        rows=[(["s1"], None)],
    )
    qs_after = _FakeQuerySet(
        watermark={
            "execution_count": 1,
            "max_id": "exec-1",
            "max_created_at": ts,
            "max_updated_at": ts,
            "total_scenarios_sum": 3,
        },
        rows=[(["s1", "s2", "s3"], None)],
    )
    run_test = SimpleNamespace(id="rt-inplace")

    with patch.object(run_test_views, "cache", fake_cache):
        with patch.object(run_test_views, "user_executions", return_value=qs_before):
            assert run_test_views._covered_scenario_count(run_test) == 1
        with patch.object(run_test_views, "user_executions", return_value=qs_after):
            assert run_test_views._covered_scenario_count(run_test) == 3

    assert qs_after.values_list_calls == 1


def test_begin_scenarios_save_includes_updated_at() -> None:
    import ast
    import inspect
    import textwrap

    from simulate.services import hosted_harness

    tree = ast.parse(textwrap.dedent(inspect.getsource(hosted_harness.begin_scenarios)))
    found = False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "save"
        ):
            for kw in node.keywords:
                if kw.arg == "update_fields" and isinstance(kw.value, ast.List):
                    elts = {
                        elt.value
                        for elt in kw.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    }
                    if {
                        "scenario_ids",
                        "total_scenarios",
                        "execution_metadata",
                    }.issubset(elts):
                        assert "updated_at" in elts
                        found = True
    assert found
