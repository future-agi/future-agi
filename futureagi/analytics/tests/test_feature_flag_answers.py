"""Feature flag answers from PostHog: used again for a short while, and kept
for a little longer when PostHog gives none, so a fault there neither slows
every request nor ends a running job."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from analytics import posthog_util
from analytics.posthog_util import FLAG_FRESH_S, FLAG_KEPT_S, FLAG_RETRY_S

GROUPS = {"organization": "org-1"}


class Client:
    """``feature_enabled`` answers True or False, None when PostHog can't be
    reached or has no such flag, or raises."""

    def __init__(self, answer):
        self.answer = answer
        self.asked = []

    def feature_enabled(self, flag, distinct_id, *, groups):
        self.asked.append((flag, distinct_id, groups))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(posthog_util.time, "monotonic", lambda: clock.now)
    return clock


@pytest.fixture
def flags(monkeypatch, clock):
    from tfc.deployment_telemetry import config

    monkeypatch.setattr(config, "is_self_hosted_deployment", lambda: False)
    monkeypatch.delenv("POSTHOG_API_KEY", raising=False)

    def start(answer):
        tracker = posthog_util.PostHogTracker()
        tracker.client = Client(answer)

        def ask(person="user-1", groups=GROUPS):
            return tracker.is_feature_enabled("topicsLive", person, groups=groups)

        return ask, tracker.client

    return start


def test_an_answer_is_used_again_for_a_while(flags, clock):
    ask, client = flags(True)
    assert [ask() for _ in range(5)] == [True] * 5
    assert client.asked == [("topicsLive", "user-1", GROUPS)]
    clock.now += FLAG_FRESH_S
    client.answer = False
    assert ask() is False
    assert len(client.asked) == 2


def test_every_person_and_organization_has_its_own_answer(flags):
    ask, client = flags(True)
    assert ask() is True
    client.answer = False
    assert ask(person="user-2") is False
    assert ask(groups={"organization": "org-2"}) is False
    assert ask() is True


@pytest.mark.parametrize("fault", [None, RuntimeError("unreachable")])
def test_the_last_answer_stands_while_posthog_gives_none(flags, clock, fault):
    ask, client = flags(True)
    assert ask() is True
    client.answer = fault
    clock.now += FLAG_FRESH_S
    assert ask() is True
    # A fault is not waited out on every request.
    asked = len(client.asked)
    assert ask() is True
    assert len(client.asked) == asked
    clock.now += FLAG_KEPT_S - FLAG_FRESH_S
    assert ask() is False


@pytest.mark.parametrize("fault", [None, RuntimeError("unreachable")])
def test_without_an_earlier_answer_it_is_off_and_asked_again_soon(flags, clock, fault):
    ask, client = flags(fault)
    assert ask() is False
    client.answer = True
    assert ask() is False
    clock.now += FLAG_RETRY_S
    assert ask() is True


def test_what_is_held_stays_bounded(flags, monkeypatch):
    monkeypatch.setattr(posthog_util, "FLAGS_HELD", 3)
    ask, client = flags(True)
    assert all(ask(person=f"user-{i}") for i in range(10))
    assert len(client.asked) == 10
