"""Evaluating topic alerts (tracer.services.topics.alerts.process_topic_monitor)
and the hook in tracer.utils.monitor.

The hourly Observe sweep hands topic monitors to process_topic_monitor; no
ClickHouse builder runs for them. A condition fires at most once a day per
monitor, needs at least 30 units in the window, and measure_above fires only
on a below → above change; measure_below on a measure where higher is worse
fires only on an above → below change. A rate is past its line once it is
further from it than chance moves that many units, or past it and changed by
more than chance since the alert was made. volume_jump compares the last day
with the daily average of the week before and needs 20 units a day there.
new_topic names topics that appeared since its cursor and moves the cursor
on. A hidden, merged or missing topic mutes its alert with a log entry.
Topics not live is a no-op. A sender that raises after the log is written is
swallowed.

Store reads (unit counts and measure values) are stubbed per window; the
senders are stubbed.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
from tracer.models.topics import TopicReviewItem, TopicSessionFact, TopicStatus
from tracer.services.topics import alerts, night
from tracer.tests._topics import live, topic
from tracer.utils import monitor as monitor_utils

pytestmark = pytest.mark.django_db

NOW = timezone.now().replace(microsecond=0)


class Store:
    """Counts and values by window: the last day ("day"), the week before
    ("base"), or the last 3, 7 or 14 days ("3d", "7d", "14d"; as the last day
    where a test names none)."""

    # When the sweep looks: a window that ends then is of the last days.
    now = NOW

    def __init__(
        self,
        monkeypatch,
        *,
        day=100,
        base=700,
        value=0.61,
        before=0.9,
        measured=None,
        **wider,
    ):
        Store.now = NOW
        self.counts = {"day": day, "base": base, **wider}
        self.values = {"day": value, "base": before}
        # The units with a reading of the measure, where not all have one.
        self.measured = measured or {}
        monkeypatch.setattr(alerts, "unit_count", self.count)
        monkeypatch.setattr(alerts, "current_reading", self.reading)

    @staticmethod
    def which(window):
        span = window[1] - window[0]
        if span <= timedelta(hours=24):
            return "day"
        if window[1] < Store.now:
            return "base"
        return f"{span.days}d"

    def count(self, project, topic_id, lens, window):
        return self.counts.get(self.which(window), self.counts["day"])

    def reading(self, project, topic_id, lens, measure_id, window):
        span = self.which(window)
        span = "day" if span not in self.counts else span
        return self.values.get(span, self.values["day"]), self.measured.get(
            span, self.counts[span]
        )


class Senders:
    def __init__(self, monkeypatch):
        self.sent = []
        self.raises = False
        for name in ("_send_alert_email", "_send_slack_notification"):
            monkeypatch.setattr(monitor_utils, name, self.recorder(name))
        monkeypatch.setattr(
            monitor_utils, "_send_webhook_notification", self.recorder("webhook")
        )

    def recorder(self, name):
        def send(monitor, message, alert_type, *args, **kwargs):
            self.sent.append((name, message))
            if self.raises:
                raise RuntimeError("slack down")

        return send

    @property
    def messages(self):
        return [m for name, m in self.sent if name == "_send_slack_notification"]


@pytest.fixture
def senders(monkeypatch):
    return Senders(monkeypatch)


def monitor_for(
    project,
    topic_obj,
    kind,
    threshold,
    *,
    logs=None,
    lens="want",
    measure="resolution_rate",
):
    return UserAlertMonitor.objects.create(
        name=f"Topic alert {kind}",
        metric_type=alerts.KIND_TO_METRIC[kind],
        metric=str(topic_obj.id) if topic_obj is not None else "",
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        filters={"lens": lens, "measure": measure, "kind": kind},
        threshold_type="static",
        threshold_operator=alerts.KIND_TO_OPERATOR[kind],
        critical_threshold_value=threshold,
        alert_frequency=60,
        slack_webhook_url="https://hooks.slack.com/services/T000/B000/topics-fixture",
        notification_emails=[],
        logs=logs or [],
    )


def run(monitor, now=NOW):
    Store.now = now
    monitor = UserAlertMonitor.objects.get(id=monitor.id)
    alerts.process_topic_monitor(monitor, now)
    return UserAlertMonitor.objects.get(id=monitor.id)


def fired(monitor) -> int:
    return UserAlertMonitorLog.objects.filter(alert=monitor).count()


def _stamp(at) -> str:
    """A time as a page's address says it."""
    return f"{at:%Y-%m-%dT%H:%M:%SZ}"


def test_measure_below_fires_once_a_day(
    observe_project, monkeypatch, senders, settings
):
    # As settings.py leaves them: APP_URL is a bare host, FRONTEND_BASE_URL is not.
    settings.APP_URL = "app.example.com"
    settings.FRONTEND_BASE_URL = "https://app.example.com"
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.61)
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)

    run(watch)
    run(watch, NOW + timedelta(hours=1))

    assert fired(watch) == 1
    [message] = senders.messages
    assert message.startswith(
        "Refund status: resolution rate is 61% over the last 24 hours (alert below 85%). "
        "100 sessions."
    )
    assert message.splitlines()[-1] == (
        f"https://app.example.com/dashboard/topics/{observe_project.id}"
        f"/topic/want/{refunds.id}?source=live"
        f"&start={_stamp(NOW - timedelta(days=1))}&end={_stamp(NOW)}"
    )

    # A day later it may fire again.
    run(watch, NOW + timedelta(hours=25))
    assert fired(watch) == 2


def test_measure_below_does_not_fire_above_the_threshold(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.9)
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)

    run(watch)

    assert fired(watch) == 0
    assert senders.sent == []


def test_too_few_units_are_skipped(observe_project, monkeypatch, senders):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, day=29, value=0.1)
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)

    run(watch)

    assert fired(watch) == 0
    # The alert's own row says why it stays quiet.
    row = alerts.alert_row(UserAlertMonitor.objects.get(id=watch.id), now=NOW)
    level = row["level"]
    assert (level["judged"], level["units"], level["needed"]) == (False, 29, 30)
    assert (level["days"], level["judged_from"]) == (14, None)
    assert (row["last_value"], row["fires_now"]) == (None, False)


@pytest.mark.parametrize(
    "counts, days, over",
    [
        ({"day": 30}, 1, "24 hours"),
        ({"day": 12, "3d": 34}, 3, "3 days"),
        ({"day": 5, "3d": 15, "7d": 31}, 7, "7 days"),
        ({"day": 2, "3d": 8, "7d": 16, "14d": 33}, 14, "14 days"),
    ],
)
def test_a_small_topic_is_judged_on_more_days(
    observe_project, monkeypatch, senders, counts, days, over
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.5, **counts)
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)

    # What the alert's row shows is what the sweep judges.
    row = alerts.alert_row(watch, now=NOW)
    assert row["level"]["judged"] is True
    assert (row["level"]["days"], row["fires_now"]) == (days, True)

    run(watch)

    assert fired(watch) == 1
    assert f"is 50% over the last {over} (" in senders.messages[0]
    since = _stamp(NOW - timedelta(days=days))
    assert senders.messages[0].endswith(f"&start={since}&end={_stamp(NOW)}")


def test_the_same_days_are_not_sent_about_twice(observe_project, monkeypatch, senders):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.5, **{"day": 12, "3d": 34})
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)

    run(watch)
    run(watch, NOW + timedelta(days=2))
    assert fired(watch) == 1

    run(watch, NOW + timedelta(days=3, hours=1))
    assert fired(watch) == 2


@pytest.mark.parametrize(
    "kind, threshold, measured, sent",
    [
        ("measure_below", 0.85, {"day": 29}, 0),
        ("measure_below", 0.85, {"day": 30}, 1),
        ("measure_drop_points", 0.1, {"day": 29, "base": 200}, 0),
        ("measure_drop_points", 0.1, {"day": 30, "base": 29}, 0),
        ("measure_drop_points", 0.1, {"day": 30, "base": 30}, 1),
    ],
)
def test_too_few_units_with_a_reading_are_skipped(
    observe_project, monkeypatch, senders, kind, threshold, measured, sent
):
    """A hundred sessions of which a few voted say nothing of the votes."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, measured=measured)
    watch = monitor_for(observe_project, refunds, kind, threshold)

    run(watch)

    assert fired(watch) == sent


def test_measure_above_fires_only_on_the_change_to_above(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=0.9)
    watch = monitor_for(observe_project, refunds, "measure_above", 0.75)

    # First look: above, but nothing to compare with. Only recorded.
    watch = run(watch)
    assert fired(watch) == 0
    assert watch.logs[-1]["state"] == "above"

    store.values["day"] = 0.6
    watch = run(watch, NOW + timedelta(hours=1))
    assert fired(watch) == 0
    assert watch.logs[-1]["state"] == "below"

    store.values["day"] = 0.9
    watch = run(watch, NOW + timedelta(hours=2))
    assert fired(watch) == 1
    assert "back above 75%" in senders.messages[0]


def test_measure_below_on_a_lower_is_better_measure_fires_only_when_back_below(
    observe_project, monkeypatch, senders
):
    """Back below the line is good news, told once and not every day after."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=0.2, day=1000, base=7000)
    watch = monitor_for(
        observe_project, refunds, "measure_below", 0.10, measure="ended_badly"
    )

    watch = run(watch)
    assert fired(watch) == 0
    assert watch.logs[-1]["state"] == "above"

    store.values["day"] = 0.05
    watch = run(watch, NOW + timedelta(hours=1))
    assert fired(watch) == 1
    [message] = senders.messages
    assert message.startswith(
        "Refund status: ended badly is back below 10% at 5% over the last "
        "24 hours. 1,000 sessions."
    )
    assert UserAlertMonitorLog.objects.get(alert=watch).type == "warning"

    # Still below the days after: it already said so.
    for hours, value in ((26, 0.04), (50, 0.05)):
        store.values["day"] = value
        watch = run(watch, NOW + timedelta(hours=hours))
    assert fired(watch) == 1
    assert watch.logs[-1]["state"] == "below"


def test_measure_below_on_a_lower_is_better_measure_created_healthy_does_not_fire(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.05, day=1000, base=7000)
    watch = monitor_for(
        observe_project, refunds, "measure_below", 0.10, measure="ended_badly"
    )

    for hours in (0, 25, 50):
        watch = run(watch, NOW + timedelta(hours=hours))
    assert fired(watch) == 0
    assert watch.logs[-1]["state"] == "below"


@pytest.mark.parametrize(
    "kind, near, past",
    [
        # Of 100 sessions a rate at 40% lies within 15 points of it by chance.
        ("measure_above", 0.54, 0.56),
        ("measure_below", 0.26, 0.24),
    ],
)
def test_a_rate_that_chance_can_bring_past_its_line_is_not_told(
    observe_project, monkeypatch, senders, kind, near, past
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=0.37 if kind == "measure_above" else 0.43)
    watch = monitor_for(observe_project, refunds, kind, 0.4)
    watch = run(watch)

    for hour, value in enumerate((0.42, 0.38, near), start=1):
        store.values["day"] = value
        watch = run(watch, NOW + timedelta(hours=hour))
        assert alerts.alert_row(watch, now=Store.now)["fires_now"] is False
    assert fired(watch) == 0

    store.values["day"] = past
    watch = run(watch, NOW + timedelta(hours=4))
    assert fired(watch) == 1
    row = alerts.alert_row(watch, now=Store.now)
    assert (row["fires_now"], row["last_value"]) == (True, past)
    side = "margin_over" if kind == "measure_above" else "margin_under"
    assert row["level"][side] == 0.147


@pytest.mark.parametrize(
    "kind, line, was, near, past",
    [
        # 60 sessions at the line of 40% go up to 59% by chance; those of a
        # topic that is at 18% still, to 45%.
        ("measure_above", 0.4, 0.18, 0.44, 0.46),
        ("measure_below", 0.6, 0.82, 0.56, 0.54),
    ],
)
def test_a_rate_that_changed_is_told_sooner(
    observe_project, monkeypatch, senders, kind, line, was, near, past
):
    """Past its line, and further from what it was when the alert was made than
    chance brings a topic where nothing changed."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    few = {"day": 4, "3d": 12, "7d": 28, "14d": 60}
    store = Store(monkeypatch, value=was, **few)
    watch = monitor_for(observe_project, refunds, kind, line)
    side = "margin_over" if kind == "measure_above" else "margin_under"
    # Before it is saved and after its first look: from which rate it tells.
    assert alerts.alert_row(watch, now=NOW)["level"][side] == 0.0483
    watch = run(watch)
    assert alerts.alert_row(watch, now=NOW)["level"][side] == 0.0483

    # It is weighed against what it was then, not against the last hour.
    for hour, value in enumerate((was, line, near), start=1):
        store.values["day"] = value
        watch = run(watch, NOW + timedelta(hours=hour))
        assert alerts.alert_row(watch, now=Store.now)["fires_now"] is False
    assert fired(watch) == 0

    store.values["day"] = past
    watch = run(watch, NOW + timedelta(hours=4))
    assert fired(watch) == 1
    assert "over the last 14 days" in senders.messages[0]


def test_the_rate_an_alert_waits_at_is_kept_however_often_it_looks(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    few = {"day": 4, "3d": 12, "7d": 28, "14d": 60}
    store = Store(monkeypatch, value=0.18, **few)
    watch = run(monitor_for(observe_project, refunds, "measure_above", 0.4))
    store.values["day"] = 0.3
    for hour in range(1, alerts.LOG_KEEP + 5):
        watch = run(watch, NOW + timedelta(hours=hour))
    assert len(watch.logs) == alerts.LOG_KEEP
    since = (NOW - timedelta(days=14)).isoformat()
    assert watch.logs[-1]["start"] == {"value": 0.18, "units": 60, "since": since}


def test_days_from_before_a_rise_do_not_undo_it(observe_project, monkeypatch, senders):
    """One rise is told once: a longer look back holds the days it rose from."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=0.08, day=90, **{"3d": 270, "7d": 630})
    store.counts["14d"] = 1260
    watch = run(monitor_for(observe_project, refunds, "measure_above", 0.2))

    store.values.update({"day": 0.34, "3d": 0.15, "7d": 0.11, "14d": 0.09})
    watch = run(watch, NOW + timedelta(hours=1))
    assert fired(watch) == 1
    store.values["day"] = 0.3
    for hours in (26, 48):
        watch = run(watch, NOW + timedelta(hours=hours))
        assert watch.logs[-1]["state"] == "above"
    assert alerts.alert_row(watch, now=Store.now)["level"]["days"] == 1

    # Once those days are past, a longer look says what it is since.
    store.values.update({"3d": 0.1, "7d": 0.1})
    watch = run(watch, NOW + timedelta(days=4))
    assert (watch.logs[-1]["state"], fired(watch)) == ("below", 1)


@pytest.mark.parametrize("seen, first, told", [(0.45, "below", 1), (0.8, "above", 0)])
def test_a_first_look_over_the_line_by_chance_is_not_past_it(
    observe_project, monkeypatch, senders, seen, first, told
):
    """An alert made while its rate is about at the line still tells of the
    rise; one made while the rate is clearly over it waits for the next."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=seen)
    watch = run(monitor_for(observe_project, refunds, "measure_above", 0.4))
    assert (watch.logs[-1]["state"], fired(watch)) == (first, 0)

    store.values["day"] = 0.9
    watch = run(watch, NOW + timedelta(hours=1))
    assert fired(watch) == told


@pytest.mark.parametrize("seen, first, told", [(0.45, "below", 1), (0.8, "above", 0)])
def test_an_alert_kept_over_its_line_without_its_rate_looks_anew(
    observe_project, monkeypatch, senders, seen, first, told
):
    """Before its rate was kept, a first look by chance counted as over."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=seen)
    logs = [{"state": "above", "value": seen, "at": NOW.isoformat()}]
    watch = run(monitor_for(observe_project, refunds, "measure_above", 0.4, logs=logs))
    assert (watch.logs[-1]["state"], fired(watch)) == (first, 0)

    store.values["day"] = 0.9
    watch = run(watch, NOW + timedelta(hours=1))
    assert fired(watch) == told


def test_a_changed_line_is_looked_at_anew(observe_project, monkeypatch, senders):
    """What the alert knew of its old line says nothing of the new one."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=0.5)
    watch = run(monitor_for(observe_project, refunds, "measure_above", 0.2))
    assert watch.logs[-1]["state"] == "above"

    alerts.update_alert(watch, {"threshold": 0.55}, topic=refunds)
    watch = run(watch, NOW + timedelta(hours=1))
    assert watch.logs[-1]["state"] == "below"

    store.values["day"] = 0.9
    watch = run(watch, NOW + timedelta(hours=2))
    assert fired(watch) == 1


def test_a_drop_is_told_again_while_it_stays_below(
    observe_project, monkeypatch, senders
):
    """Also one that only its change told from chance; and a new one once the
    rate was back."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=0.9, day=60)
    watch = run(monitor_for(observe_project, refunds, "measure_below", 0.6))
    store.values["day"] = 0.5
    for day, told in ((1, 1), (2, 2)):
        watch = run(watch, NOW + timedelta(days=day))
        assert fired(watch) == told

    # Over its line again, if not clearly: nothing to tell.
    store.values["day"] = 0.62
    watch = run(watch, NOW + timedelta(days=4))
    assert (fired(watch), watch.logs[-1]["state"]) == (2, "below")
    store.values["day"] = 0.95
    watch = run(watch, NOW + timedelta(days=5))
    assert (fired(watch), watch.logs[-1]["state"]) == (2, "above")
    store.values["day"] = 0.5
    watch = run(watch, NOW + timedelta(days=6))
    assert fired(watch) == 3


def test_a_rate_near_its_line_is_judged_on_more_days(
    observe_project, monkeypatch, senders
):
    """A small change is told too, once enough sessions say it: 45% is past 40%
    in 1,400 sessions, not in 100. The message names those days."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, value=0.37, **{"3d": 300, "7d": 700, "14d": 1400})
    watch = monitor_for(observe_project, refunds, "measure_above", 0.4)
    watch = run(watch)
    row = alerts.alert_row(watch, now=NOW)
    assert (row["last_value"], row["level"]["days"]) == (0.37, 14)

    store.values.update({"day": 0.45, "3d": 0.45, "7d": 0.44, "14d": 0.45})
    run(watch, NOW + timedelta(hours=1))
    assert fired(watch) == 1
    assert "back above 40% at 45% over the last 14 days." in senders.messages[0]


def test_a_measure_that_is_no_rate_is_held_against_its_line_as_it_is(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=1.21)
    logs = [{"state": "below", "value": 1.1, "at": NOW.isoformat()}]
    watch = monitor_for(observe_project, refunds, "measure_above", 1.2, logs=logs)
    watch.filters = {**watch.filters, "measure": "cost_per_session"}
    watch.save()

    watch = run(watch)

    assert fired(watch) == 1
    assert alerts.alert_row(watch, now=NOW)["level"]["margin_over"] is None


def traffic(monkeypatch, daily, usual=None, *, began=NOW - timedelta(days=60)):
    """The project's units a day, in the days that end now and before them, from
    the day its traffic began."""
    rate = {"now": daily, "usual": daily if usual is None else usual}

    def units(project, config, window):
        days = (window[1] - max(window[0], began)) / timedelta(days=1)
        a_day = rate["now" if window[1] == Store.now else "usual"]
        return round(a_day * max(0, days))

    monkeypatch.setattr(alerts, "all_units", units)
    monkeypatch.setattr(alerts, "traffic_began", lambda project, config: began)
    return rate


def test_volume_below_fires_once_the_count_stayed_under_for_a_day(
    observe_project, monkeypatch, senders
):
    # A falls-short topic's goal is fewer units a day: tell me when it is
    # back under 640 a day.
    live(observe_project)
    tool = topic(observe_project, "Said it was done but the tool failed")
    store = Store(monkeypatch, day=1268)
    traffic(monkeypatch, 5000)
    watch = monitor_for(observe_project, tool, "volume_below", 640, lens="short")

    # First look: over, and nothing to compare with. Only recorded.
    watch = run(watch)
    assert fired(watch) == 0
    assert watch.logs[-1] == {"state": "over", "value": 1268, "at": NOW.isoformat()}

    # Under for a night and over again: nothing came to an end.
    store.counts["day"] = 600
    watch = run(watch, NOW + timedelta(hours=1))
    watch = run(watch, NOW + timedelta(hours=9))
    store.counts["day"] = 700
    watch = run(watch, NOW + timedelta(hours=10))
    assert fired(watch) == 0

    # Under at every look of a whole day: that is what it waits for.
    store.counts["day"] = 600
    for hour in range(11, 35):
        watch = run(watch, NOW + timedelta(hours=hour))
    assert fired(watch) == 0
    watch = run(watch, NOW + timedelta(hours=35))
    assert fired(watch) == 1
    [message] = senders.messages
    assert message.startswith(
        "Said it was done but the tool failed is back under 640 sessions a day: "
        "600 a day over the last 24 hours.\n"
    )

    # Still under the days after: it already said so.
    store.counts["day"] = 590
    for hour in (60, 90, 120):
        watch = run(watch, NOW + timedelta(hours=hour))
    assert fired(watch) == 1


def test_volume_below_waits_while_the_project_reads_nothing(
    observe_project, monkeypatch, senders
):
    """A project that stopped sending has no failure, and nothing to report."""
    live(observe_project)
    tool = topic(observe_project, "Said it was done but the tool failed")
    store = Store(monkeypatch, day=900)
    rate = traffic(monkeypatch, 5000)
    watch = monitor_for(observe_project, tool, "volume_below", 640, lens="short")
    run(watch)

    store.counts["day"] = rate["now"] = 0
    watch = run(watch, NOW + timedelta(hours=1))
    watch = run(watch, NOW + timedelta(hours=30))
    assert fired(watch) == 0
    assert watch.logs[-1]["state"] == "over"

    # Traffic is back and the failure is not: that is what it waits for.
    store.counts["day"], rate["now"] = 3, 800
    watch = run(watch, NOW + timedelta(hours=31))
    run(watch, NOW + timedelta(hours=55))
    assert fired(watch) == 1
    assert "3 a day over the last 24 hours, all sessions −84%." in senders.messages[0]


def test_volume_below_says_nothing_of_days_quiet_for_every_topic(
    observe_project, monkeypatch, senders
):
    """Half the project's sessions bring half of every topic's: the count is
    under its line, and nothing about the topic got better."""
    live(observe_project)
    tool = topic(observe_project, "Said it was done but the tool failed")
    store = Store(monkeypatch, day=1000)
    rate = traffic(monkeypatch, 5000)
    watch = monitor_for(observe_project, tool, "volume_below", 640, lens="short")
    run(watch)

    store.counts["day"], rate["now"] = 500, 2500
    for hour in (1, 13, 25, 37):
        watch = run(watch, NOW + timedelta(hours=hour))

    assert fired(watch) == 0
    assert watch.logs[-1]["state"] == "over"
    row = alerts.alert_row(watch, now=Store.now)
    assert row["fires_now"] is False
    # The row says what it was held against: half its line.
    assert (row["threshold"], row["level"]["line"]) == (640, 320)


def test_volume_below_waits_for_a_full_week_to_compare_with(
    observe_project, monkeypatch, senders
):
    """Traffic that began five days ago says nothing of a usual week: quiet
    days of the whole project would pass for a topic that got better."""
    live(observe_project)
    tool = topic(observe_project, "Said it was done but the tool failed")
    store = Store(monkeypatch, day=1000)
    began = NOW - timedelta(days=5)
    rate = traffic(monkeypatch, 5000, began=began)
    watch = monitor_for(observe_project, tool, "volume_below", 640, lens="short")
    run(watch)

    store.counts["day"], rate["now"] = 500, 2500
    for hour in (1, 13, 25, 37):
        watch = run(watch, NOW + timedelta(hours=hour))
    assert fired(watch) == 0
    # Nothing was judged, and the row says from when it is.
    assert watch.logs == []
    level = alerts.alert_row(watch, now=Store.now)["level"]
    assert level["judged"] is False
    assert level["judged_from"] == (began + timedelta(days=8)).isoformat()

    # With a week before the day it reads, it compares: half of everything.
    for hour in (80, 92, 105):
        watch = run(watch, NOW + timedelta(hours=hour))
    assert fired(watch) == 0
    assert watch.logs[-1]["state"] == "over"


def test_a_projects_traffic_begins_with_its_thirtieth_unit(observe_project):
    """A few sessions sent to try it out are no traffic yet."""
    config = live(observe_project)
    assert alerts.traffic_began(observe_project, config) is None
    first = NOW - timedelta(days=20)
    TopicSessionFact.objects.bulk_create(
        TopicSessionFact(
            project=observe_project,
            unit="sessions",
            unit_id=f"s{n}",
            started_at=first if n < 5 else first + timedelta(days=n),
        )
        for n in range(34)
    )
    began = alerts.traffic_began(observe_project, config)
    assert began == first + timedelta(days=29)


@pytest.mark.parametrize(
    "line, counts, level, value",
    [
        # 10 a day make 30 in 3 days, 5 a day in 7; 2 a day never do.
        (10, {"day": 1, "3d": 21}, (True, 3), 7.0),
        (5, {"day": 0, "3d": 4, "7d": 14}, (True, 7), 2.0),
        (2, {"day": 0, "3d": 1, "7d": 9, "14d": 25}, (False, 14), None),
    ],
)
def test_volume_below_is_judged_on_enough_days_or_not_at_all(
    observe_project, monkeypatch, senders, line, counts, level, value
):
    live(observe_project)
    tool = topic(observe_project, "Said it was done but the tool failed")
    Store(monkeypatch, **counts)
    traffic(monkeypatch, 60)
    over = [{"state": "over", "value": 20.0, "at": NOW.isoformat()}]
    watch = monitor_for(
        observe_project, tool, "volume_below", line, lens="short", logs=over
    )

    # What the alert's row shows is what the sweep judges.
    Store.now = NOW
    row = alerts.alert_row(watch, now=NOW, topic=tool, topic_known=True)
    assert (row["level"]["judged"], row["level"]["days"]) == level
    watch.logs = []
    assert alerts.alert_row(watch, now=NOW)["last_value"] == value

    for hour in (0, 12, 24):
        run(watch, NOW + timedelta(hours=hour))
    assert fired(watch) == (1 if value is not None else 0)


@pytest.mark.parametrize(
    "kind, measure, threshold, was, value, good",
    [
        ("measure_above", "resolution_rate", 0.45, "below", 0.61, True),
        ("measure_above", "ended_badly", 0.45, "below", 0.61, False),
        ("measure_below", "resolution_rate", 0.85, None, 0.61, False),
    ],
)
def test_an_alert_leads_to_its_topic_and_good_news_is_no_alarm(
    observe_project,
    monkeypatch,
    settings,
    mailoutbox,
    kind,
    measure,
    threshold,
    was,
    value,
    good,
):
    settings.APP_URL = "app.example.test"
    settings.FRONTEND_BASE_URL = "https://app.example.test"
    slack = []
    monkeypatch.setattr(
        monitor_utils, "post_webhook", lambda url, json, **_: slack.append(json)
    )
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=value)
    logs = [{"state": was, "value": 0.5, "at": NOW.isoformat()}] if was else []
    watch = monitor_for(observe_project, refunds, kind, threshold, logs=logs)
    watch.filters = {**watch.filters, "measure": measure}
    watch.notification_emails = ["owner@example.com"]
    watch.save()

    run(watch)

    # The page opens on the days that were judged, whenever that is.
    page = (
        f"https://app.example.test/dashboard/topics/{observe_project.id}"
        f"/topic/want/{refunds.id}?source=live"
        f"&start={_stamp(NOW - timedelta(days=1))}&end={_stamp(NOW)}"
    )
    [mail] = mailoutbox
    [(html, _)] = [part for part in mail.alternatives if part[1] == "text/html"]
    assert f'href="{page.replace("&", "&amp;")}"' in html
    assert "Open topic" in html
    assert "Open monitor" not in html
    [message] = slack
    header = message["blocks"][0]["text"]["text"]
    # Slack takes its text escaped, and gives the address back as it is.
    assert page.replace("&", "&amp;") in message["blocks"][1]["text"]["text"]
    log = UserAlertMonitorLog.objects.get(alert=watch)
    if good:
        said = "Refund status: resolution rate is back above 45%"
        assert mail.subject == said
        assert header == f":white_check_mark: {said}"
        assert "Good news" in html
        assert log.type == "warning"
    else:
        assert mail.subject.startswith("[CRITICAL] Alert Triggered: ")
        assert header.startswith(":bell: [CRITICAL] Alert Triggered: ")
        assert "Good news" not in html
        assert log.type == "critical"


def test_volume_below_names_and_bounds_its_count():
    assert (
        alerts.alert_name("volume_below", topic_name="Refusals", threshold=1)
        == "Topic · Refusals · back under 1 session a day"
    )
    assert (
        alerts.alert_name(
            "volume_below", topic_name="Tool failed", threshold=640, unit_many="calls"
        )
        == "Topic · Tool failed · back under 640 calls a day"
    )
    problem = alerts.threshold_problem("volume_below", 0.5)
    assert problem == "A count a day is at least 1."
    assert alerts.threshold_problem("volume_below", 640) is None
    assert alerts.fires_now("volume_below", 600, 640)
    assert not alerts.fires_now("volume_below", 700, 640)
    assert "volume_below" in alerts.TOPIC_ONLY_KINDS


def test_measure_drop_points_compares_with_the_week_before(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.7, before=0.9)
    watch = monitor_for(observe_project, refunds, "measure_drop_points", 0.1)

    run(watch)

    assert fired(watch) == 1
    assert "fell 20 points" in senders.messages[0]


def _marked(project, metric, at):
    """A change marked as expected from an explanation of ``metric``, at
    ``at``, as marking one from the why page records it."""
    from tracer.models.why import EXPECTED, ChangeMarker, WhyExplanation

    explanation = WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        status="completed",
        request={"metric": metric},
    )
    return ChangeMarker.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        kind=EXPECTED,
        name=f"Tone v4 {at:%H%M%S%f}",
        at=at,
        metadata={"explanation_id": str(explanation.id)},
    )


def test_a_drop_alert_skips_a_step_marked_as_expected(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.7, before=0.9)
    watch = monitor_for(observe_project, refunds, "measure_drop_points", 0.1)
    same = {
        "type": "topic_measure",
        "id": "resolution_rate",
        "topic_id": str(refunds.id).upper(),
        "lens": "want",
    }
    _marked(observe_project, same, NOW - timedelta(days=2))

    run(watch)

    assert fired(watch) == 0
    assert senders.sent == []
    # Once the step has left the days the drop compares, it fires again.
    run(watch, NOW + timedelta(days=7))
    assert fired(watch) == 1


@pytest.mark.parametrize(
    "metric,days_ago",
    [
        # Another topic's measure, or another measure of this topic.
        ({"type": "topic_measure", "id": "resolution_rate", "topic_id": "x"}, 2),
        ({"type": "topic_measure", "id": "escalation_rate", "topic_id": None}, 2),
        # The same number, marked before the days the drop compares.
        ({"type": "topic_measure", "id": "resolution_rate", "topic_id": None}, 9),
    ],
)
def test_a_drop_alert_still_fires_past_another_marked_change(
    observe_project, monkeypatch, senders, metric, days_ago
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.7, before=0.9)
    watch = monitor_for(observe_project, refunds, "measure_drop_points", 0.1)
    if metric["topic_id"] is None:
        metric = {**metric, "topic_id": str(refunds.id)}
    _marked(observe_project, metric, NOW - timedelta(days=days_ago))

    run(watch)

    assert fired(watch) == 1


def test_an_eval_measure_skips_the_evals_own_marked_change(observe_project):
    """An eval's change marked as expected is a step on every chart of that
    eval, so a topic alert on the eval's measure skips it too."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    tone = "7d9f3c1e-0000-4000-8000-000000000001"
    since, until = NOW - timedelta(days=8), NOW
    _marked(
        observe_project, {"type": "eval_metric", "id": tone}, NOW - timedelta(days=1)
    )
    assert alerts.expected_step(
        observe_project, str(refunds.id), f"eval:{tone}", since, until
    )
    other = "eval:7d9f3c1e-0000-4000-8000-000000000002"
    assert not alerts.expected_step(
        observe_project, str(refunds.id), other, since, until
    )
    assert not alerts.expected_step(
        observe_project, str(refunds.id), "resolution_rate", since, until
    )


def _same_topic(topic_obj):
    return {
        "type": "topic_measure",
        "id": "resolution_rate",
        "topic_id": str(topic_obj.id),
        "lens": "want",
    }


def test_a_below_alert_reads_the_level_whatever_was_marked(
    observe_project, monkeypatch, senders
):
    """A static threshold reads a level, not a step: a change marked as
    expected does not mute it (it would never fire again)."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.61)
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)
    _marked(observe_project, _same_topic(refunds), NOW - timedelta(days=2))

    run(watch)

    assert fired(watch) == 1


def _eval_monitor(project, eval_id, threshold_type="percentage_change"):
    return UserAlertMonitor.objects.create(
        name="Tone",
        metric_type="evaluation_metrics",
        metric=eval_id,
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        threshold_type=threshold_type,
        threshold_operator="less_than",
        critical_threshold_value=0.8,
        alert_frequency=60,
        auto_threshold_time_window=7 * 24 * 60,
        notification_emails=[],
    )


def test_an_eval_monitor_skips_its_evals_marked_change(observe_project, monkeypatch):
    """Observe's percentage-change eval monitors skip the eval's own change
    marked as expected while it is in the days they compare, before reading
    anything from ClickHouse."""
    tone = "7d9f3c1e-0000-4000-8000-000000000001"
    watch = _eval_monitor(observe_project, tone)
    _marked(
        observe_project, {"type": "eval_metric", "id": tone}, NOW - timedelta(days=2)
    )

    def builder(monitor):
        raise AssertionError("a marked step reads nothing")

    monkeypatch.setattr(monitor_utils, "build_monitor_ch_builder", builder)
    monitor_utils._process_monitor(watch, NOW)
    assert monitor_utils._eval_step_marked_expected(
        watch, NOW - timedelta(hours=1), NOW
    )
    # Past the days the check compares, or another eval's change: it runs.
    later = NOW + timedelta(days=10)
    assert not monitor_utils._eval_step_marked_expected(
        watch, later - timedelta(hours=1), later
    )
    other = _eval_monitor(observe_project, "7d9f3c1e-0000-4000-8000-000000000002")
    assert not monitor_utils._eval_step_marked_expected(
        other, NOW - timedelta(hours=1), NOW
    )


def test_a_static_eval_monitor_reads_the_level_whatever_was_marked(observe_project):
    tone = "7d9f3c1e-0000-4000-8000-000000000001"
    watch = _eval_monitor(observe_project, tone, "static")
    _marked(
        observe_project, {"type": "eval_metric", "id": tone}, NOW - timedelta(days=2)
    )
    assert not monitor_utils._eval_step_marked_expected(
        watch, NOW - timedelta(hours=1), NOW
    )


def test_a_mark_that_cannot_be_read_never_stops_an_eval_check(
    observe_project, monkeypatch
):
    tone = "7d9f3c1e-0000-4000-8000-000000000001"
    watch = _eval_monitor(observe_project, tone)

    def broken(*args, **kwargs):
        raise RuntimeError("marks unreadable")

    monkeypatch.setattr(alerts, "eval_expected_step", broken)
    assert not monitor_utils._eval_step_marked_expected(watch, NOW, NOW)


def test_volume_jump_uses_the_daily_average_of_the_week_before(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, day=160, base=700)
    watch = monitor_for(observe_project, refunds, "volume_jump", 50)

    run(watch)
    assert fired(watch) == 1
    assert "up 60%" in senders.messages[0]

    # Under the threshold.
    store.counts["day"] = 140
    quiet = monitor_for(observe_project, refunds, "volume_jump", 50)
    run(quiet)
    assert fired(quiet) == 0


def test_volume_jump_is_also_set_against_the_other_sessions(
    observe_project, monkeypatch, senders
):
    """A day busier for every topic is no growth of this one's: the alert
    waits until the topic is up by its threshold against the others too."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, day=180, base=700)
    all_units = {"day": 1650, "base": 7000}
    monkeypatch.setattr(
        alerts,
        "all_units",
        lambda project, config, window: all_units[Store.which(window)],
    )

    # Up 80%, the others 63%: 10% more than those.
    watch = monitor_for(observe_project, refunds, "volume_jump", 50)
    run(watch)
    assert fired(watch) == 0
    row = alerts.alert_row(watch, now=NOW)
    assert row["fires_now"] is False
    assert row["last_value"] == pytest.approx(10.2, abs=0.01)

    # Three times as many: twice as many as the others.
    store.counts["day"] = 300
    run(watch)
    assert fired(watch) == 1
    said = senders.messages[0]
    assert "up 200%" in said
    assert "the week before, all sessions +65% (alert above 50%)" in said

    # A day quiet for the others is no growth either: as many as before.
    store.counts["day"], all_units["day"] = 100, 400
    quiet = monitor_for(observe_project, refunds, "volume_jump", 50)
    run(quiet)
    assert fired(quiet) == 0


@pytest.mark.parametrize(
    "others, up",
    [
        # 60% of a day's sessions, and all of them.
        ({"day": 400, "base": 2800}, 100),
        ({"day": 0, "base": 0}, 100),
        # They doubled too: no growth of this topic's.
        ({"day": 800, "base": 2800}, 0),
    ],
)
def test_volume_jump_is_sent_for_a_topic_that_is_most_of_the_sessions(
    observe_project, monkeypatch, senders, others, up
):
    """600 sessions a day, then 1,200: set against the others its own do not
    hold it back, so an alert can be sent at any threshold."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    store = Store(monkeypatch, day=1200, base=4200)

    def all_units(project, config, window):
        span = Store.which(window)
        return store.counts[span] + others[span]

    monkeypatch.setattr(alerts, "all_units", all_units)
    watch = monitor_for(observe_project, refunds, "volume_jump", 50)
    assert alerts.alert_row(watch, now=NOW)["last_value"] == pytest.approx(up)
    run(watch)
    assert fired(watch) == (1 if up else 0)


def test_volume_jump_skips_a_small_base(observe_project, monkeypatch, senders):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, day=100, base=7 * 19)
    watch = monitor_for(observe_project, refunds, "volume_jump", 50)

    run(watch)

    assert fired(watch) == 0


def test_new_topic_names_what_appeared_and_moves_its_cursor(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    watch = monitor_for(observe_project, None, "new_topic", 0)
    UserAlertMonitor.objects.filter(id=watch.id).update(
        created_at=NOW - timedelta(days=2)
    )
    topic(observe_project, "Coupon codes")
    topic(observe_project, "Typed by me", origin="user")
    topic(observe_project, "Hidden one", status=TopicStatus.HIDDEN)
    topic(observe_project, "Other lens", lens="short")
    TopicReviewItem.objects.create(
        project=observe_project, lens="want", proposed_name="Gift cards", sessions=40
    )
    first = timezone.now() + timedelta(seconds=1)

    watch = run(watch, first)

    assert fired(watch) == 1
    message = senders.messages[0]
    assert message.startswith("New in What users want: Coupon codes, Gift cards.")
    assert watch.logs[-1]["cursor"] == first.isoformat()

    # Nothing new since the cursor: no message, the cursor still moves.
    later = first + timedelta(days=2)
    watch = run(watch, later)
    assert fired(watch) == 1
    assert watch.logs[-1]["cursor"] == later.isoformat()


def _found_tonight(project, name):
    return topic(
        project,
        name,
        status=TopicStatus.HIDDEN,
        origin_ref=dict(night.OUT_OF_SIGHT),
    )


@pytest.mark.django_db(transaction=True)
def test_what_a_nightly_run_finds_is_named_once_it_is_over(observe_project, senders):
    """The hourly look may fall inside the run, or between its last step's
    writes: the topics are to be seen only later than they were made."""
    live(observe_project)
    watch = monitor_for(observe_project, None, "new_topic", 0)
    topic(observe_project, "Coupon codes")
    run(watch, timezone.now())
    assert len(senders.messages) == 1
    # The day's message was sent, and is not what holds the next one back.
    UserAlertMonitorLog.objects.all().delete()

    night.begin(observe_project)
    _found_tonight(observe_project, "Shipping")
    TopicReviewItem.objects.create(
        project=observe_project, lens="want", proposed_name="Gift cards", sessions=40
    )
    topic(observe_project, "Accepted meanwhile", origin="review")
    run(watch, timezone.now())
    assert night.settle(observe_project)
    run(watch, timezone.now())
    assert len(senders.messages) == 1
    night.end(observe_project)

    run(watch, timezone.now())

    message = senders.messages[1]
    assert message.startswith("New in What users want: ")
    named = message.partition(": ")[2].partition(".")[0].split(", ")
    assert sorted(named) == ["Accepted meanwhile", "Gift cards", "Shipping"]
    UserAlertMonitorLog.objects.all().delete()
    run(watch, timezone.now())
    assert len(senders.messages) == 2


@pytest.mark.django_db(transaction=True)
def test_a_topic_is_named_though_the_run_that_made_it_was_forgotten(
    observe_project, senders
):
    """A run that died is ended by the sweep: its mark may be gone by then."""
    live(observe_project)
    watch = monitor_for(observe_project, None, "new_topic", 0)
    _found_tonight(observe_project, "Shipping")
    run(watch, timezone.now())
    assert senders.messages == []

    night.settle(observe_project)
    night.end(observe_project)

    run(watch, timezone.now())
    (message,) = senders.messages
    assert message.startswith("New in What users want: Shipping.")


def test_the_topics_of_a_first_sort_are_not_new(observe_project, monkeypatch, senders):
    """A project that was erased and sorted again since the last look."""
    ended = NOW - timedelta(hours=5)
    live(observe_project, enabled_at=ended)
    looked = {"cursor": (NOW - timedelta(days=2)).isoformat()}
    watch = monitor_for(observe_project, None, "new_topic", 0, logs=[looked])
    for name, at in (("Refunds", -1), ("Coupon codes", 1)):
        made = topic(observe_project, name)
        created_at = ended + timedelta(hours=at)
        type(made).objects.filter(id=made.id).update(created_at=created_at)

    run(watch)

    (message,) = senders.messages
    assert message.startswith("New in What users want: Coupon codes.")


@pytest.mark.parametrize(
    ("change", "reason"),
    [("hidden", "topic_hidden"), ("merged", "topic_merged"), ("deleted", "topic_gone")],
)
def test_a_closed_topic_mutes_its_alert(
    observe_project, monkeypatch, senders, change, reason
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.1)
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)
    if change == "hidden":
        refunds.status = TopicStatus.HIDDEN
        refunds.save()
    elif change == "merged":
        refunds.status = TopicStatus.MERGED
        refunds.merged_into = topic(observe_project, "Refunds")
        refunds.save()
    else:
        refunds.delete()

    watch = run(watch)

    assert watch.is_mute is True
    assert watch.logs[-1]["event"] == reason
    assert fired(watch) == 0
    assert senders.sent == []


def test_topics_off_is_a_no_op(observe_project, monkeypatch, senders):
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.1)
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)

    watch = run(watch)

    assert fired(watch) == 0
    assert watch.is_mute is False


def test_a_sender_that_raises_after_the_log_is_swallowed(
    observe_project, monkeypatch, senders
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    Store(monkeypatch, value=0.1)
    senders.raises = True
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)

    run(watch)

    assert fired(watch) == 1


def test_an_unknown_condition_is_a_config_error(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    watch = monitor_for(observe_project, refunds, "measure_below", 0.85)
    UserAlertMonitor.objects.filter(id=watch.id).update(filters={"kind": "nope"})

    with pytest.raises(monitor_utils.MonitorConfigError):
        run(watch)


def test_process_monitor_routes_topic_types_away_from_clickhouse(
    observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    seen = []

    def builder(monitor):
        raise AssertionError("no ClickHouse builder for a topic monitor")

    monkeypatch.setattr(monitor_utils, "build_monitor_ch_builder", builder)
    monkeypatch.setattr(
        alerts, "process_topic_monitor", lambda monitor, now: seen.append(monitor.id)
    )
    for kind in ("measure_below", "volume_jump", "new_topic"):
        watch = monitor_for(
            observe_project,
            refunds if kind != "new_topic" else None,
            kind,
            50 if kind == "volume_jump" else 0.5,
        )
        monitor_utils._process_monitor(watch, NOW)
        assert seen[-1] == watch.id
    assert len(seen) == 3


@pytest.mark.parametrize("metric_type", ["topic_measure", "topic_volume", "topic_new"])
def test_no_clickhouse_builder_is_built_for_a_topic_monitor(
    observe_project, metric_type
):
    watch = UserAlertMonitor(
        name="x",
        metric_type=metric_type,
        project=observe_project,
        organization=observe_project.organization,
        threshold_operator="less_than",
    )
    with pytest.raises(monitor_utils.MonitorConfigError):
        monitor_utils.build_monitor_ch_builder(watch)


def test_the_metric_type_labels():
    from tracer.models.monitor import MonitorMetricTypeChoices

    assert MonitorMetricTypeChoices.TOPIC_MEASURE.label == "Topic measure"
    assert MonitorMetricTypeChoices.TOPIC_VOLUME.label == "Topic volume"
    assert MonitorMetricTypeChoices.TOPIC_NEW.label == "New topic"
    assert set(monitor_utils.TOPIC_METRIC_TYPES) == set(alerts.TOPIC_METRIC_TYPES)
