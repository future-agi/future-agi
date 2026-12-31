"""Which units the live drain reads next (CONTRACT §2.2.13): the sweep
window, the coverage share by the list's hash, units already read or read
too often, the day's allowance, a project over it, the scope and environment,
and the watermark."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone

from tracer.models.topics import TopicConfig, TopicConfigStatus, TopicSessionFact
from tracer.services import instant_eval_rows
from tracer.services.topics import session_source, store, sweep

pytestmark = pytest.mark.django_db

NOW = timezone.now()
HALF = 2**63


class Rows:
    """pick_rows over a fixed hash-ordered list, recording each call."""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda row: row[1])
        self.calls = []

    def __call__(self, project_id, unit, filters, *, n, after):
        self.calls.append({"unit": unit, "filters": filters, "n": n, "after": after})
        rest = [row for row in self.rows if after is None or row[1] > after]
        return rest[:n]


def _config(project, **fields):
    defaults = {
        "enabled": True,
        "status": TopicConfigStatus.LIVE,
        "readiness_s": 600,
        "last_swept_at": NOW - timedelta(hours=2),
    }
    return TopicConfig.objects.create(project=project, **{**defaults, **fields})


def _read(project, unit_id, *, last_seen, reads=1, read_at=None):
    fact = store.upsert_fact(
        project, "sessions", unit_id, started_at=last_seen, last_seen_at=last_seen
    )
    TopicSessionFact.objects.filter(pk=fact.pk).update(
        reads=reads, read_at=read_at or NOW - timedelta(days=2)
    )


def test_nothing_while_the_window_is_shut(observe_project, monkeypatch):
    config = _config(observe_project, last_swept_at=NOW - timedelta(minutes=5))
    rows = Rows([("s1", 1)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.candidates(config, NOW) == []
    assert rows.calls == []


def test_the_window_scope_and_environment_go_to_the_list(observe_project, monkeypatch):
    dated = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["a", "b"],
        },
    }
    model = {
        "column_id": "model",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "x",
        },
    }
    config = _config(
        observe_project, scope_filters=[dated, model], environment="production"
    )
    rows = Rows([("s1", 1)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.candidates(config, NOW) == ["s1"]
    filters = rows.calls[0]["filters"]
    assert model in filters
    assert dated not in filters
    assert {
        "column_id": "deployment.environment",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "production",
            "col_type": "SPAN_ATTRIBUTE",
        },
    } in filters
    window = filters[-1]["filter_config"]["filter_value"]
    assert window == [
        config.last_swept_at.isoformat(),
        (NOW - timedelta(seconds=600)).isoformat(),
    ]
    assert rows.calls[0]["unit"] == "sessions"


def test_environment_scope():
    assert sweep.environment_scope("") == []
    assert sweep.environment_scope(None) == []
    assert (
        sweep.environment_scope(" staging ")[0]["filter_config"]["filter_value"]
        == "staging"
    )


def test_read_scope_adds_the_saved_environment_to_the_scope(observe_project):
    model = {
        "column_id": "model",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "x",
        },
    }
    given = {**model, "column_id": "status"}
    production = sweep.environment_scope("production")
    config = _config(observe_project, scope_filters=[model], environment="production")

    assert sweep.read_scope(config) == [model, *production]
    # A scope given instead of the config's own still gets the environment.
    assert sweep.read_scope(config, [given]) == [given, *production]
    assert sweep.read_scope(config, []) == production
    # Without a config, the scope as it is.
    assert sweep.read_scope(None, [given]) == [given]
    assert sweep.read_scope(None) == []
    # Every environment: nothing added.
    config.environment = ""
    assert sweep.read_scope(config) == [model]


def test_the_coverage_share_follows_the_hash(observe_project, monkeypatch):
    config = _config(observe_project, coverage_rate=0.5)
    rows = Rows([("in-1", 10), ("in-2", HALF - 1), ("out", HALF + 5)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.candidates(config, NOW) == ["in-1", "in-2"]


def test_units_read_since_the_window_opened_or_too_often_are_left(
    observe_project, monkeypatch
):
    config = _config(observe_project, max_rereads=2)
    lo = config.last_swept_at
    _read(observe_project, "fresh", last_seen=lo + timedelta(minutes=10))
    _read(observe_project, "resumed", last_seen=lo - timedelta(minutes=10))
    _read(observe_project, "tired", last_seen=lo - timedelta(minutes=10), reads=2)
    rows = Rows([("new", 1), ("fresh", 2), ("resumed", 3), ("tired", 4)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.candidates(config, NOW) == ["new", "resumed"]


def test_ids_are_canonical(observe_project, monkeypatch):
    config = _config(observe_project)
    rows = Rows([("0B5C3A1E7D2F4C8A9E613F2A1B0C9D8E", 1)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.candidates(config, NOW) == ["0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e"]


def test_the_days_allowance_cuts_the_list(observe_project, monkeypatch, settings):
    settings.TOPICS_MAX_UNITS_PER_DAY = 3
    config = _config(observe_project)
    _read(observe_project, "today", last_seen=NOW - timedelta(days=3), read_at=NOW)
    rows = Rows([("a", 1), ("b", 2), ("c", 3)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    picked, complete = sweep.scan(config, NOW)
    assert picked == ["a", "b"]
    assert complete is False
    settings.TOPICS_MAX_UNITS_PER_DAY = 1
    assert sweep.scan(config, NOW) == ([], False)


def test_a_scan_cut_short_is_not_complete(observe_project, monkeypatch):
    config = _config(observe_project)
    rows = Rows([("a", 1), ("b", 2), ("c", 3)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.scan(config, NOW, limit=2) == (["a", "b"], False)
    assert sweep.scan(config, NOW, limit=3) == (["a", "b", "c"], True)


def test_pages_go_on_past_units_already_read(observe_project, monkeypatch):
    monkeypatch.setattr(sweep, "PAGE", 2)
    config = _config(observe_project)
    lo = config.last_swept_at
    for unit_id in ("r1", "r2", "r3", "r4"):
        _read(observe_project, unit_id, last_seen=lo + timedelta(minutes=1))
    rows = Rows([("r1", 1), ("r2", 2), ("r3", 3), ("r4", 4), ("new", 5)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.scan(config, NOW) == (["new"], True)
    assert [call["after"] for call in rows.calls] == [None, 2, 4]


def test_a_new_unit_on_an_early_page_does_not_end_the_scan(
    observe_project, monkeypatch
):
    """New units arrive on every page: the ones behind the pages already read
    are found in the same scan."""
    monkeypatch.setattr(sweep, "PAGE", 2)
    config = _config(observe_project)
    known = [f"r{index}" for index in range(2, 14)]
    for unit_id in known:
        _read(observe_project, unit_id, last_seen=NOW - timedelta(hours=1))
    rows = Rows(
        [("new", 1)]
        + [(unit_id, index) for index, unit_id in enumerate(known, start=2)]
        + [("far", 14)]
    )
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.scan(config, NOW) == (["new", "far"], True)


def test_a_scan_passes_a_whole_page_of_units_read(observe_project, monkeypatch):
    """At the real page size: 12,000 units read, and an unread one behind."""
    config = _config(observe_project)
    TopicSessionFact.objects.bulk_create(
        [
            TopicSessionFact(
                project=observe_project,
                unit="sessions",
                unit_id=f"r{index}",
                last_seen_at=NOW - timedelta(hours=1),
                read_at=NOW - timedelta(days=2),
                reads=1,
            )
            for index in range(12_000)
        ],
        batch_size=2000,
    )
    rows = Rows([(f"r{index}", index) for index in range(12_000)] + [("new", 12_000)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.scan(config, NOW) == (["new"], True)
    assert [call["n"] for call in rows.calls] == [10_000, 10_000]


def test_units_without_text_are_not_offered_again(observe_project, monkeypatch):
    config = _config(observe_project)
    sweep.note_no_text(observe_project.id, "empty", NOW - timedelta(hours=1))
    # Its last activity was before the window: it went on since.
    sweep.note_no_text(observe_project.id, "went-on", NOW - timedelta(hours=3))
    rows = Rows([("empty", 1), ("went-on", 2), ("readable", 3)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.scan(config, NOW, limit=1) == (["went-on"], False)
    assert sweep.scan(config, NOW) == (["went-on", "readable"], True)


def test_after_a_long_pause_the_window_is_the_last_two_days(
    observe_project, monkeypatch
):
    config = _config(observe_project, last_swept_at=NOW - timedelta(days=10))
    rows = Rows([("waited", 1)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    assert sweep.scan(config, NOW) == (["waited"], True)
    window = rows.calls[0]["filters"][-1]["filter_config"]["filter_value"]
    assert window[0] == (NOW - timedelta(days=2)).isoformat()


class Traffic:
    """Units that arrive evenly from ``start`` on, in a hash order unrelated
    to their time, listed as pick_rows lists them."""

    def __init__(self, start, per_day):
        self.start, self.every = start, timedelta(days=1) / per_day
        self.pages, self.opened = 0, None

    def came(self, unit_id):
        return self.start + int(unit_id) * self.every

    def __call__(self, project_id, unit, filters, *, n, after):
        self.pages += 1
        lo, hi = (
            datetime.fromisoformat(value)
            for value in filters[-1]["filter_config"]["filter_value"]
        )
        self.opened = lo
        found = []
        for index in range(max(0, int((lo - self.start) / self.every)), 10**6):
            when = self.came(index)
            if when >= hi:
                break
            digest = hashlib.sha256(str(index).encode()).digest()
            hashed = int.from_bytes(digest[:8], "big")
            if when >= lo and (after is None or hashed > after):
                found.append((str(index), hashed))
        return sorted(found, key=lambda row: row[1])[:n]


def test_a_project_over_its_daily_limit_reads_the_limit_every_day(
    observe_project, monkeypatch, settings
):
    """100 units a day come in and 40 may be read. Every day 40 are, none
    older than two days, and once they are nothing more is asked of
    ClickHouse that day."""
    settings.TOPICS_MAX_UNITS_PER_DAY = 40
    monkeypatch.setattr(sweep, "PAGE", 10)
    start = datetime(2026, 11, 2, tzinfo=UTC)
    config = _config(observe_project, last_swept_at=start)
    traffic = Traffic(start, per_day=100)
    monkeypatch.setattr(session_source, "pick_rows", traffic)
    read_on, late_pages = {}, 0
    for hour in range(1, 7 * 24):
        now = start + timedelta(hours=hour)
        day = (now - start).days
        traffic.pages = 0
        picked, complete = sweep.scan(config, now, limit=10)
        for unit_id in picked:
            when = traffic.came(unit_id)
            _read(observe_project, unit_id, last_seen=when, read_at=now)
            if day >= 3:
                assert when >= now - timedelta(days=2)
        read_on[day] = read_on.get(day, 0) + len(picked)
        if complete:
            sweep.advance_watermark(config, now - timedelta(seconds=600))
        if day >= 3 and traffic.pages:
            assert traffic.opened == now - timedelta(days=2)
            late_pages += traffic.pages
    assert read_on == dict.fromkeys(range(7), 40)
    # Four passes a day use the 40 up, over at most 12 pages of units read.
    assert late_pages <= 4 * 4 * 14


def test_an_unreadable_scope_reads_nothing(observe_project, monkeypatch):
    config = _config(observe_project)

    def refuse(*args, **kwargs):
        raise instant_eval_rows.PopulationUnavailable("nope")

    monkeypatch.setattr(session_source, "pick_rows", refuse)
    assert sweep.scan(config, NOW) == ([], False)


def test_the_first_sweep_starts_when_topics_turned_on(observe_project, monkeypatch):
    config = _config(
        observe_project, last_swept_at=None, enabled_at=NOW - timedelta(hours=3)
    )
    rows = Rows([("a", 1)])
    monkeypatch.setattr(session_source, "pick_rows", rows)
    sweep.candidates(config, NOW)
    window = rows.calls[0]["filters"][-1]["filter_config"]["filter_value"]
    assert window[0] == config.enabled_at.isoformat()


def test_advance_watermark(observe_project):
    config = _config(observe_project)
    sweep.advance_watermark(config, NOW)
    config.refresh_from_db()
    assert config.last_swept_at == NOW
