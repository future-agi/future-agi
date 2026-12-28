"""The facts' size in the fact window index (tracer 0171): the enable fallback
stores fact numbers (never the unit text's source ids), and every fact write
keeps metrics and signals within the index row."""

from __future__ import annotations

import json
import os
import random
import uuid
from datetime import timedelta
from string import ascii_letters, digits

import pytest
from django.db import connection
from django.utils import timezone
from structlog.testing import capture_logs

from tfc.temporal.topics.enable import _fact_metrics
from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.services.topics import store

COVER = "topic_fact_window_cover_idx"


def _trace_ids(n: int) -> list[str]:
    return [str(uuid.uuid4()) for _ in range(n)]


# ─── The enable fallback's numbers ───────────────────────────────────────────
def test_fact_metrics_keeps_the_units_numbers():
    numbers = {"cost_usd": 0.2, "error_count": 1, "duration_ms": 900}
    assert _fact_metrics(numbers, {"source_trace_ids": ["t"]}) == numbers


def test_fact_metrics_maps_the_unit_text_and_drops_its_source_ids():
    text = {
        "cost": 0.03,
        "errors": 2,
        "duration_s": 1.5,
        "latency_ms": 700,
        "tokens": 1200,
        "traces": 1600,
        "turns": 1600,
        "source_trace_ids": _trace_ids(1600),
        "source_session_ids": ["s-1"],
        "source_created_at": "2026-12-01T00:00:00",
    }
    assert _fact_metrics({}, text) == {
        "cost_usd": 0.03,
        "latency_ms": 700,
        "tokens": 1200,
        "error_count": 2,
        "traces": 1600,
        "turns": 1600,
        "duration_ms": 1500.0,
    }
    assert _fact_metrics(None, {"duration_s": "soon"})["duration_ms"] is None
    assert set(_fact_metrics(None, None)) == {
        "cost_usd",
        "latency_ms",
        "tokens",
        "error_count",
        "traces",
        "turns",
        "duration_ms",
    }


@pytest.mark.django_db
def test_an_enable_fact_ends_where_its_unit_did_for_the_sweep_and_the_drain(
    observe_project, monkeypatch
):
    """A fallback fact, of however long a session, is stored with its numbers
    alone, and its last_seen_at is its unit's last activity (the start plus
    the text's duration), as the drain stores it: the sweep leaves a unit
    read with its activity in the window, and the drain reads a unit again
    only for activity after its reading."""
    from types import SimpleNamespace

    from ee.agenthub.topics import drain
    from tfc.temporal.topics import enable
    from tracer.services.topics import session_source, sweep

    now = timezone.now()
    config = TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        readiness_s=600,
        last_swept_at=now - timedelta(hours=2),
        max_rereads=3,
    )
    started = config.last_swept_at - timedelta(minutes=30)
    ended = started + timedelta(minutes=40)  # inside the sweep window
    readings = {
        "into-window": {
            "started_at": started.isoformat(),
            "metrics": {
                "turns": 1600,
                "duration_s": 2400.0,
                "source_trace_ids": _trace_ids(1600),
            },
        },
        "before-window": {
            "started_at": started.isoformat(),
            "metrics": {"duration_s": 1200.0},
        },
    }
    monkeypatch.setattr(store, "assign", lambda *args, **kwargs: None)
    assert (
        enable._write_facts(
            observe_project,
            "sessions",
            readings,
            {},
            ["lens"],
            {},
            None,
            "",
            merge_only=False,
            source_data=({}, {}, {}),
            held={},
        )
        == 2
    )
    facts = {
        fact.unit_id: fact
        for fact in store.facts(
            observe_project, unit="sessions", unit_ids=set(readings)
        )
    }
    fact = facts["into-window"]
    assert set(fact.metrics) == store.FACT_READ_KEYS["metrics"]
    assert (fact.metrics["turns"], fact.metrics["duration_ms"]) == (1600, 2_400_000)
    assert fact.last_seen_at == ended
    assert facts["before-window"].last_seen_at == started + timedelta(minutes=20)

    # The drain stores the same end from the unit's numbers.
    numbers = {"started_at": started.isoformat(), "last_seen_at": ended.isoformat()}
    unit_text = SimpleNamespace(content="", metrics={}, user_id="", time=None)
    stored = drain.fact_fields(
        {},
        "model",
        unit_text,
        [],
        unit="sessions",
        numbers=numbers,
        attrs={},
        evals={},
        vectors={},
        embed_model="",
        now=now,
    )
    assert stored["last_seen_at"] == fact.last_seen_at

    # The sweep (sweep.py, ``last_seen > lo``): the unit read with its
    # activity in the window is left, the one whose reading ended before is read.
    rows = [("into-window", 1), ("before-window", 2)]
    monkeypatch.setattr(
        session_source,
        "pick_rows",
        lambda project_id, unit, filters, *, n, after: [
            row for row in rows if after is None or row[1] > after
        ][:n],
    )
    assert sweep.candidates(config, now) == ["before-window"]

    # The drain (``_ready``): read again only for activity after the reading.
    # Where the text's end falls short of the spans' last end, the unit is
    # read once more.
    def ready(last_seen) -> bool:
        return drain._ready(
            "into-window",
            {"last_seen_at": last_seen.isoformat()},
            {"into-window": fact},
            config,
            now,
            drain.LIVE,
        )

    assert ready(ended) is False
    assert ready(ended - timedelta(seconds=1)) is False
    assert ready(ended + timedelta(seconds=1)) is True


# ─── The size guard ──────────────────────────────────────────────────────────
SHAPES = [
    {"cost_usd": 0.01234, "latency_ms": 1834, "tokens": 5120, "error_count": 0},
    {"source_trace_ids": [str(uuid.uuid4()) for _ in range(1600)]},
    {f"k{i}": 1 for i in range(200)},
    {f"k{i}": 123456789.123456789 for i in range(60)},
    {"big": 10**60, "neg": -(10**30), "tiny": 1e-300, "flag": True, "none": None},
    {"text": "äöü€😀" * 200, "nested": {"a": [1, [2, {"b": "c"}]], "d": []}},
    [1, "two", {"three": 3}],
    "a plain string",
]


def _pg_bytes(value) -> int:
    """``value``'s size as jsonb in Postgres."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_column_size(%s::jsonb)", [json.dumps(value)])
        return cursor.fetchone()[0]


@pytest.mark.django_db
@pytest.mark.parametrize("value", SHAPES)
def test_the_size_estimate_bounds_postgres(value):
    assert _pg_bytes(value) <= store._stored_jsonb_bytes(value)


def test_real_numbers_and_signals_fit_with_room():
    metrics = {
        "cost_usd": 0.012345,
        "latency_ms": 18345.5,
        "tokens": 123456,
        "error_count": 3,
        "traces": 40,
        "turns": 40,
        "duration_ms": 9876543.21,
        "started_at": "2026-12-01T10:11:12.123456+00:00",
        "last_seen_at": "2026-12-01T12:11:12.123456+00:00",
    }
    signals = {"reasked": 1, "corrected": 0, "left_mid": 0, "asked_human": 1}
    assert store._stored_jsonb_bytes(metrics) <= store.FACT_JSON_BUDGET["metrics"] / 2
    assert store._stored_jsonb_bytes(signals) <= store.FACT_JSON_BUDGET["signals"]


def test_the_guard_drops_lists_then_the_largest_keys_and_warns():
    numbers = {"cost_usd": 0.1, "turns": 1600}
    small = dict(numbers)
    assert store._within_index_row("metrics", small, 1200) is small
    with capture_logs() as logs:
        kept = store._within_index_row(
            "metrics", {**numbers, "source_trace_ids": _trace_ids(1600)}, 1200
        )
        assert kept == numbers
        assert store._within_index_row("metrics", ["x" * 5000], 1200) == {}
        wide = store._within_index_row(
            "metrics", {"a": "x" * 900, "b": "y" * 600}, 1200
        )
        assert wide == {"b": "y" * 600}
    warnings = [log for log in logs if log["event"] == "topics_fact_json_capped"]
    assert [log["dropped"] for log in warnings] == [["source_trace_ids"], "*", ["a"]]
    assert all("x" * 50 not in str(log) for log in warnings)


def test_the_guard_keeps_the_keys_the_reads_use():
    from ee.agenthub.topics import drain
    from tracer.services.topics import measures

    assert store.FACT_READ_KEYS["signals"] == frozenset(measures.SIGNALS)
    numbers = {
        "cost_usd": 0.012345,
        "error_count": 3,
        "duration_ms": 9876543.21,
        "latency_ms": 18345.5,
        "tokens": 123456,
        "traces": 40,
        "turns": 40,
    }
    assert set(numbers) == store.FACT_READ_KEYS["metrics"]
    # Every number the drain and the enable fallback store is one of them.
    assert set(drain._metrics(None, None)) == set(_fact_metrics(None, None))
    assert set(drain._metrics(None, None)) == store.FACT_READ_KEYS["metrics"]
    junk = {f"extra_{i:03d}": i for i in range(300)}
    with capture_logs():
        kept = store._within_index_row("metrics", {**junk, **numbers}, 1200)
        assert set(numbers) <= set(kept)
        assert store._stored_jsonb_bytes(kept) <= 1200
        assert any(key.startswith("extra_") for key in kept)  # room is still used

        signals = dict.fromkeys(measures.SIGNALS, 1)
        noisy = {**{f"s{i:03d}": "y" * 20 for i in range(40)}, **signals}
        assert signals.items() <= store._within_index_row("signals", noisy, 300).items()

        # A reader key that is itself over the budget still goes.
        wide = store._within_index_row(
            "metrics", {**numbers, "cost_usd": "x" * 5000}, 1200
        )
        assert wide == {key: v for key, v in numbers.items() if key != "cost_usd"}


def _index_is_valid() -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c "
            "ON c.oid = i.indexrelid WHERE c.relname = %s",
            [COVER],
        )
        row = cursor.fetchone()
    return bool(row and row[0])


def _random(kind: str):
    if kind == "int":
        return random.randint(0, 9)
    if kind == "float":
        return random.random() * 10**9
    return os.urandom(4).hex()


def _wide_user() -> str:
    """255 random 4-byte characters (CJK Extension B): the widest user id,
    and one compression can't shrink in the index row."""
    return "".join(chr(random.randint(0x20000, 0x2A6DF)) for _ in range(255))


def _at_budget(budget: int, kind: str) -> dict:
    """Random short keys, or one random string, up to the budget, so neither
    the heap nor the index row can compress them."""
    if kind == "one string":
        room = budget - store._stored_jsonb_bytes({"k": ""})
        return {"k": "".join(random.choices(ascii_letters + digits, k=room))}
    out: dict = {}
    while True:
        key = os.urandom(2).hex()
        out[key] = _random(kind)
        if store._stored_jsonb_bytes(out) > budget:
            out.pop(key)
            return out


@pytest.mark.django_db
def test_upsert_fact_never_fails_on_oversized_metrics_or_signals(observe_project):
    assert _index_is_valid()
    user = _wide_user()
    oversized = {
        "cost_usd": 0.5,
        "source_trace_ids": _trace_ids(1600),
        "blob": os.urandom(3000).hex(),
        **{f"n{i}": 1 for i in range(300)},
    }
    loud = {f"s{i}": 1 for i in range(400)}
    with capture_logs() as logs:
        fact = store.upsert_fact(
            observe_project,
            "sessions",
            str(uuid.uuid4()),
            user_id=user,
            outcome="partially_resolved",
            feeling="disappointed",
            reading_mode="basic",
            sentiment=-2,
            metrics=oversized,
            signals=loud,
        )
        again = store.upsert_fact(
            observe_project,
            "sessions",
            fact.unit_id,
            metrics={**oversized, "turns": 2},
            signals=loud,
        )
    assert again.pk == fact.pk
    again.refresh_from_db()
    assert again.user_id == user
    assert "source_trace_ids" not in again.metrics
    assert (again.metrics["cost_usd"], again.metrics["turns"]) == (0.5, 2)
    assert store._stored_jsonb_bytes(again.metrics) <= store.FACT_JSON_BUDGET["metrics"]
    assert store._stored_jsonb_bytes(again.signals) <= store.FACT_JSON_BUDGET["signals"]
    capped = [log for log in logs if log["event"] == "topics_fact_json_capped"]
    assert {log["field"] for log in capped} == {"metrics", "signals"}
    # Each warning names the fact it is about.
    assert {(log["project_id"], log["unit"], log["unit_id"]) for log in capped} == {
        (str(observe_project.pk), "sessions", fact.unit_id)
    }


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["int", "float", "str", "one string"])
def test_metrics_and_signals_at_the_budget_fit_the_index_row(observe_project, kind):
    """The rows the guard lets through: every other included column at its
    longest, and metrics and signals right up to the budget. Of short keys the
    estimate is well over the stored size; of one string it is within 3 bytes,
    so that kind is the widest row."""
    assert _index_is_valid()
    metrics = _at_budget(store.FACT_JSON_BUDGET["metrics"], kind)
    signals = _at_budget(store.FACT_JSON_BUDGET["signals"], kind)
    if kind == "one string":
        for value in (metrics, signals):
            assert store._stored_jsonb_bytes(value) - _pg_bytes(value) <= 3
    user = _wide_user()
    fact = store.upsert_fact(
        observe_project,
        "sessions",
        str(uuid.uuid4()),
        user_id=user,
        outcome="partially_resolved",
        feeling="disappointed",
        reading_mode="basic",
        sentiment=-2,
        metrics=metrics,
        signals=signals,
    )
    fact.refresh_from_db()
    assert fact.user_id == user
    assert fact.metrics == metrics
    assert fact.signals == signals
