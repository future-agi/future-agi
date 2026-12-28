"""A number that moved is looked up among the changes around it. When those
changes were read without a part of a lane (the model lane's speech models,
over the read's budget), the answer says so, fit or no fit, and is not kept
as long as one that rests on every change."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.serializers.why_entry import WhyRefSerializer
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.why import events, lanes, lookup

NOW = datetime(2026, 12, 22, tzinfo=UTC)
MOVED_AT = NOW - timedelta(days=2)
METRIC = {"type": "system_metric", "id": "error_rate"}


class _Cache:
    """The app cache: keeps each entry and how long it was asked to be kept."""

    def __init__(self):
        self.kept, self.seconds = {}, {}

    def get(self, key):
        return self.kept.get(key)

    def set(self, key, value, seconds):
        self.kept[key], self.seconds[key] = value, seconds

    def get_many(self, keys):
        return {key: self.kept[key] for key in keys if key in self.kept}

    def set_many(self, values, seconds):
        for key, value in values.items():
            self.set(key, value, seconds)

    def ttls(self):
        return [s for key, s in self.seconds.items() if key.startswith("why-lookup:")]

    def lapse(self):
        """The kept answers lapse; what was noted of the project stays."""
        for key in [key for key in self.kept if key.startswith("why-lookup:")]:
            del self.kept[key], self.seconds[key]


@pytest.fixture
def cache(monkeypatch):
    found = _Cache()
    monkeypatch.setattr(lookup, "cache", found)
    return found


@pytest.fixture
def moved(monkeypatch):
    """The number moved two days ago, and no explanation of it is saved."""
    monkeypatch.setattr(lookup, "_saved", lambda *_: [])
    monkeypatch.setattr(lookup, "_topics", lambda *_: {})
    monkeypatch.setattr(
        lookup, "_series", lambda _project, queries, *_: [[]] * len(queries)
    )
    onset = {"t": MOVED_AT, "direction": "up", "bucket": "day"}
    monkeypatch.setattr(lookup, "_onset", lambda *_: dict(onset))


def changes(monkeypatch, *, fits=0, unchecked=(), unread=(), error=None):
    """What the events read answers: ``fits`` changes a day before the move."""
    found = [
        {"id": f"tool:{n}", "kind": "tool", "at": MOVED_AT - timedelta(days=1)}
        for n in range(fits)
    ]

    def collect(*_):
        if error is not None:
            raise error
        sources = lanes.source_states({"model": "spans"}, unavailable=unread)
        return {"events": found, "sources": sources, "unchecked": list(unchecked)}

    monkeypatch.setattr(events, "collect", collect)


def ask(now=NOW):
    project = SimpleNamespace(pk="00000000-0000-4000-8000-0000000000aa")
    query = {
        "key": "n",
        "metric": METRIC,
        "start": NOW - timedelta(days=7),
        "end": NOW,
    }
    return lookup.lookup(project, [query], now=now)["n"]


@pytest.mark.parametrize("fits", [0, 2])
def test_an_answer_names_what_its_changes_were_read_without(
    monkeypatch, cache, moved, fits
):
    changes(monkeypatch, fits=fits, unchecked=("speech",))
    ref = ask()
    assert ref["unchecked"] == ["speech"]
    assert (ref["fits"], ref["clickable"]) == (fits, bool(fits))
    assert WhyRefSerializer(data=ref).is_valid(raise_exception=True)
    assert cache.ttls() == [lookup.UNCHECKED_CACHE_S]
    # The kept answer says it too.
    assert ask()["unchecked"] == ["speech"]


def test_an_answer_from_every_change_is_kept_whole(monkeypatch, cache, moved):
    changes(monkeypatch, fits=1)
    ref = ask()
    assert (ref["fits"], ref["unchecked"]) == (1, [])
    assert cache.ttls() == [lookup.LOOKUP_CACHE_S]
    # Nothing is noted against the project.
    assert set(cache.kept) == {key for key in cache.kept if "why-lookup" in key}


def test_a_project_never_read_whole_is_kept_as_long_as_one_that_is(
    monkeypatch, cache, moved
):
    changes(monkeypatch, unchecked=("speech",))
    ask()
    cache.lapse()
    ask(NOW + timedelta(seconds=lookup.UNCHECKED_CACHE_S + 1))
    assert cache.ttls() == [lookup.LOOKUP_CACHE_S]


def test_a_read_that_could_not_answer_now_is_tried_again_soon(
    monkeypatch, cache, moved
):
    # Two tool changes fit, and prompt changes were never read: it says so.
    changes(monkeypatch, fits=2, unread=("prompt",))
    ref = ask()
    assert (ref["fits"], ref["clickable"]) == (2, True)
    assert (ref["unread"], ref["unchecked"]) == (["prompt"], [])
    assert WhyRefSerializer(data=ref).is_valid(raise_exception=True)
    assert cache.ttls() == [lookup.UNCHECKED_CACHE_S]
    # The kept answer says it too.
    assert ask()["unread"] == ["prompt"]
    cache.kept.clear()
    cache.seconds.clear()
    # A read that failed whole is not "nothing fits": no lane was read.
    changes(monkeypatch, error=ReadDeadlineExceeded("events"))
    ref = ask()
    assert (ref["fits"], ref["clickable"]) == (0, False)
    assert ref["unread"] == list(events.COLLECTORS)
    assert WhyRefSerializer(data=ref).is_valid(raise_exception=True)
    assert cache.ttls() == [lookup.UNCHECKED_CACHE_S]
    # With no analytics cluster there is nothing to try again.
    cache.kept.clear()
    cache.seconds.clear()
    changes(monkeypatch, error=events.NotConnected())
    ref = ask()
    assert (ref["clickable"], ref["unread"]) == (False, [])
    assert cache.ttls() == [lookup.LOOKUP_CACHE_S]


def test_a_lane_unread_again_is_still_tried_again_soon(monkeypatch, cache, moved):
    """An outage an hour of answers apart, or in a project whose speech is
    never checked, is no more lasting than the first."""
    changes(monkeypatch, unchecked=("speech",))
    ask()
    for minutes in (2, 40):
        cache.lapse()
        changes(monkeypatch, unchecked=("speech",), unread=("prompt",))
        ask(NOW + timedelta(minutes=minutes))
        assert cache.ttls() == [lookup.UNCHECKED_CACHE_S]
    # Without the outage, its answers are kept as long as whole ones.
    cache.lapse()
    changes(monkeypatch, unchecked=("speech",))
    ask(NOW + timedelta(minutes=41))
    assert cache.ttls() == [lookup.LOOKUP_CACHE_S]


def test_a_miss_a_whole_read_follows_was_a_passing_one(monkeypatch, cache, moved):
    changes(monkeypatch, unchecked=("speech",))
    ask()
    changes(monkeypatch)
    cache.lapse()
    ask(NOW + timedelta(minutes=5))
    assert cache.ttls() == [lookup.LOOKUP_CACHE_S]
    # Missed again within the hour: the first of its own.
    changes(monkeypatch, unchecked=("speech",))
    cache.lapse()
    ask(NOW + timedelta(minutes=40))
    assert cache.ttls() == [lookup.UNCHECKED_CACHE_S]


def test_a_number_that_held_rests_on_no_change(monkeypatch, cache, moved):
    monkeypatch.setattr(lookup, "_onset", lambda *_: None)
    changes(monkeypatch, unchecked=("speech",))
    assert ask()["unchecked"] == []
    assert cache.ttls() == [lookup.LOOKUP_CACHE_S]


def test_each_project_is_noted_on_its_own(cache):
    one, other = SimpleNamespace(pk=uuid4()), SimpleNamespace(pk=uuid4())
    missed = lookup._Read(("speech",), (), timedelta(days=7))
    late = NOW + timedelta(minutes=5)
    assert lookup._kept_s(one, missed, 600, NOW) == lookup.UNCHECKED_CACHE_S
    assert lookup._kept_s(one, missed, 600, late) == 600
    assert lookup._kept_s(other, missed, 600, late) == lookup.UNCHECKED_CACHE_S


def test_a_shorter_read_that_fits_the_cap_forgets_no_longer_one(cache):
    """The week is over the read's cap every time, and three days of it are
    not: the days read whole in between do not send the week's read back to
    once a minute."""
    project = SimpleNamespace(pk=uuid4())
    week = lookup._Read(("speech",), (), timedelta(days=7))
    days = lookup._Read(span=timedelta(days=3))
    kept = []
    for minute in range(0, 12, 2):
        now = NOW + timedelta(minutes=minute)
        kept.append(lookup._kept_s(project, week, 300, now))
        assert lookup._kept_s(project, days, 300, now) == 300
    assert kept == [lookup.UNCHECKED_CACHE_S] + [300] * 5
