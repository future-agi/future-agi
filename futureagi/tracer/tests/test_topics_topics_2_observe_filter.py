"""The topic filter behind the Sessions and Trace lists (CONTRACT §2.2.11):
the parameter, the id-list filter and its cap, the list's window, the meta
the page shows, and the list filter's gates (switch, tenancy)."""

from __future__ import annotations

import types
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone
from rest_framework.response import Response

from tracer.models.topics import TopicConfig, TopicConfigStatus, TopicStatus
from tracer.services.topics import observe_filter, store
from tracer.tests import _topics

NOW = timezone.now()
TOPIC_ID = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e"


# ─── Parsing ─────────────────────────────────────────────────────────────────
def test_parse_topic_param():
    assert observe_filter.parse_topic_param(f"want:{TOPIC_ID}") == ("want", TOPIC_ID)
    assert observe_filter.parse_topic_param(f"team:billing:{TOPIC_ID.upper()}") == (
        "team:billing",
        TOPIC_ID,
    )
    for bad in (
        None,
        "",
        "want",
        f":{TOPIC_ID}",
        "want:nope",
        f"{'x' * 65}:{TOPIC_ID}",
        f"want:{TOPIC_ID.replace('-', '')}",
    ):
        assert observe_filter.parse_topic_param(bad) is None


def test_parse_topic_slice():
    narrowing = ";outcome=unresolved;signal=reasked;attr.prompt_version=v2.4"
    param = f"want:{TOPIC_ID}{narrowing}"
    assert observe_filter.parse_topic_param(param) == ("want", TOPIC_ID)
    assert observe_filter.parse_topic_slice(param) == {
        "outcome": "unresolved",
        "signal": "reasked",
        "attrs": {"prompt_version": "v2.4"},
    }
    # Close the loop's "N with errors" opens the units that logged one.
    errored = observe_filter.parse_topic_slice(f"want:{TOPIC_ID};errors=yes")
    assert errored == {"errors": True}
    # Anything else in a slice is left out.
    bad = f"want:{TOPIC_ID};outcome=sideways;signal=x;attr.a__in=1;attr.=2;model"
    assert observe_filter.parse_topic_slice(bad) == {}
    assert observe_filter.parse_topic_slice(f"want:{TOPIC_ID};errors=no") == {}
    # A key whose values are never read back is never matched on.
    reserved = f"want:{TOPIC_ID};attr.fi.skill=x;attr.fi.skill.files_read.path=y"
    assert observe_filter.parse_topic_slice(reserved) == {}
    assert observe_filter.parse_topic_slice(f"want:{TOPIC_ID}") == {}


@pytest.mark.django_db
def test_a_slice_keeps_the_topics_units_in_it(observe_project):
    """Explore opens a topic's sessions that ended unresolved, that showed a
    behaviour, or of one group: the list holds those, and says which."""
    TopicConfig.objects.create(project=observe_project, status=TopicConfigStatus.LIVE)
    refunds = _topics.topic(observe_project, "Refunds")
    readings = [
        ("unresolved", {"reasked": 1}, "v2.4", {"failure_present": True}),
        ("abandoned", {}, "v2.3", {}),
        ("resolved", {"reasked": 1}, "v2.4", {"metrics": {"error_count": 2}}),
    ]
    for index, (outcome, signals, version, errors) in enumerate(readings):
        reading = store.upsert_fact(
            observe_project,
            "sessions",
            f"r-{index}",
            started_at=NOW - timedelta(hours=index + 1),
            outcome=outcome,
            signals=signals,
            **errors,
            # "in" is also a lookup's name: read as a key all the same.
            attrs={"prompt_version": version, "in": "yes" if index == 0 else "no"},
        )
        store.assign(
            observe_project,
            "want",
            reading,
            str(refunds.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    window = observe_filter.window_from_filters([])

    def listed(narrowing):
        entries, meta = observe_filter.topic_filter_entries(
            str(observe_project.id),
            f"want:{refunds.id};{narrowing}",
            "sessions",
            window,
        )
        return entries[0]["filter_config"]["filter_value"], meta["topic_filter"]

    # Abandoned reads as unresolved, as everywhere in Topics.
    ids, meta = listed("outcome=unresolved")
    assert ids == ["r-0", "r-1"]
    assert meta["matched"] == 2
    assert meta["slice"] == {"outcome": "unresolved"}
    assert listed("signal=reasked")[0] == ["r-0", "r-2"]
    assert listed("attr.prompt_version=v2.4")[0] == ["r-0", "r-2"]
    assert listed("outcome=resolved;attr.prompt_version=v2.4")[0] == ["r-2"]
    assert listed("attr.in=yes")[0] == ["r-0"]
    # Logged an error: a failed step or an error count, as the page counts.
    ids, meta = listed("errors=yes")
    assert ids == ["r-0", "r-2"]
    assert meta["slice"] == {"errors": True}
    assert listed("errors=yes;outcome=resolved")[0] == ["r-2"]
    # A slice nothing is in matches nothing.
    none, meta = listed("attr.prompt_version=v9")
    assert none == [observe_filter.NIL_ID]
    assert meta["matched"] == 0


def test_window_from_filters():
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)

    def item(op, value, column="created_at"):
        return {
            "column_id": column,
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": op,
                "filter_value": value,
            },
        }

    assert observe_filter.window_from_filters([], now) == (
        now - timedelta(days=30),
        now,
    )
    lo, hi = observe_filter.window_from_filters(
        [item("between", ["2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z"])], now
    )
    assert lo == datetime(2026, 12, 1, tzinfo=UTC) and hi == datetime(
        2026, 12, 8, tzinfo=UTC
    )
    lo, hi = observe_filter.window_from_filters(
        [item("greater_than", "2026-12-05T00:00:00Z", "start_time")], now
    )
    assert lo == datetime(2026, 12, 5, tzinfo=UTC) and hi == now
    lo, hi = observe_filter.window_from_filters(
        [item("less_than", "2026-12-05T00:00:00Z")], now
    )
    assert hi == datetime(2026, 12, 5, tzinfo=UTC) and lo == hi - timedelta(days=30)
    # A date-only end covers that whole day.
    lo, hi = observe_filter.window_from_filters(
        [item("between", ["2026-12-01", "2026-12-02"])], now
    )
    assert hi == datetime(2026, 12, 3, tzinfo=UTC)


def test_attach_topic_meta_only_on_a_dict_200():
    meta = {"topic_filter": {"name": "Refunds"}}
    ok = Response(
        {"status": True, "result": {"metadata": {"total_rows": 3}, "table": []}}
    )
    observe_filter.attach_topic_meta(ok, meta)
    assert ok.data["result"]["metadata"] == {
        "total_rows": 3,
        "topic_filter": {"name": "Refunds"},
    }
    created = Response({"status": True, "result": {}})
    observe_filter.attach_topic_meta(created, meta)
    assert created.data["result"] == {"metadata": {"topic_filter": {"name": "Refunds"}}}
    failed = Response({"status": False, "result": "bad"}, status=400)
    observe_filter.attach_topic_meta(failed, meta)
    assert failed.data == {"status": False, "result": "bad"}
    untouched = Response({"status": True, "result": {}})
    observe_filter.attach_topic_meta(untouched, {})
    assert untouched.data["result"] == {}


# ─── Entries and meta ────────────────────────────────────────────────────────
def _sorted_into(project, topic, count, *, hours_ago=1, unit="sessions"):
    for index in range(count):
        reading = store.upsert_fact(
            project,
            unit,
            f"{topic.name}-{index}",
            started_at=NOW - timedelta(hours=hours_ago + index),
        )
        store.assign(
            project,
            topic.lens,
            reading,
            str(topic.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )


@pytest.mark.django_db
def test_unknown_or_empty_topics_leave_the_list_alone(observe_project):
    window = observe_filter.window_from_filters([])
    pid = str(observe_project.id)
    assert observe_filter.topic_filter_entries(pid, None, "sessions", window) == (
        [],
        {},
    )
    assert observe_filter.topic_filter_entries(
        pid, f"want:{TOPIC_ID}", "sessions", window
    ) == ([], {})
    refunds = _topics.topic(observe_project, "Refunds")
    # Another lens's id is not this topic.
    assert observe_filter.topic_filter_entries(
        pid, f"short:{refunds.id}", "sessions", window
    ) == ([], {})


@pytest.mark.django_db
def test_entries_and_meta(observe_project, monkeypatch):
    TopicConfig.objects.create(project=observe_project, status=TopicConfigStatus.LIVE)
    refunds = _topics.topic(observe_project, "Refunds")
    other = _topics.topic(observe_project, "Promos")
    _sorted_into(observe_project, refunds, 3)
    _sorted_into(observe_project, other, 1)
    entries, meta = observe_filter.topic_filter_entries(
        str(observe_project.id),
        f"want:{refunds.id}",
        "sessions",
        observe_filter.window_from_filters([]),
    )
    assert entries == [
        {
            "column_id": "session_id",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["Refunds-0", "Refunds-1", "Refunds-2"],
            },
        }
    ]
    assert meta == {
        "topic_filter": {
            "topic_id": str(refunds.id),
            "lens": "want",
            "name": "Refunds",
            "matched": 3,
            "truncated": False,
            "sorting": False,
            "share": 0.75,
            "total_sorted": 4,
            "unit_label": {"one": "session", "many": "sessions"},
        }
    }


@pytest.mark.django_db
def test_the_id_list_is_capped_and_says_so(observe_project, monkeypatch):
    monkeypatch.setattr(observe_filter, "MAX_IDS", 2)
    refunds = _topics.topic(observe_project, "Refunds")
    _sorted_into(observe_project, refunds, 3)
    entries, meta = observe_filter.topic_filter_entries(
        str(observe_project.id),
        f"want:{refunds.id}",
        "sessions",
        observe_filter.window_from_filters([]),
    )
    assert entries[0]["filter_config"]["filter_value"] == ["Refunds-0", "Refunds-1"]
    assert meta["topic_filter"]["truncated"] is True
    assert meta["topic_filter"]["matched"] == 3


@pytest.mark.django_db
def test_a_trace_list_holds_its_own_newest_units_and_names_the_cap(observe_project):
    # The Trace lists pass a smaller cap, which their bounded read can page
    # through; the meta says how many units the list holds.
    refunds = _topics.topic(observe_project, "Refunds")
    _sorted_into(observe_project, refunds, 3)
    window = observe_filter.window_from_filters([])
    entries, meta = observe_filter.topic_filter_entries(
        str(observe_project.id), f"want:{refunds.id}", "sessions", window, 2
    )
    assert entries[0]["filter_config"]["filter_value"] == ["Refunds-0", "Refunds-1"]
    assert meta["topic_filter"]["truncated"] is True
    assert meta["topic_filter"]["matched"] == 3
    assert meta["topic_filter"]["cap"] == 2
    # Under the cap, nothing is held back and no cap is named.
    _, meta = observe_filter.topic_filter_entries(
        str(observe_project.id), f"want:{refunds.id}", "sessions", window, 5
    )
    assert meta["topic_filter"]["truncated"] is False
    assert "cap" not in meta["topic_filter"]
    assert observe_filter.TRACE_LIST_MAX_IDS < observe_filter.MAX_IDS


@pytest.mark.django_db
def test_an_empty_topic_matches_nothing_and_a_new_one_reads_as_sorting(observe_project):
    added = _topics.topic(
        observe_project,
        "Brand new",
        sort_progress={"started_at": NOW.isoformat(), "finished_at": None},
    )
    entries, meta = observe_filter.topic_filter_entries(
        str(observe_project.id),
        f"want:{added.id}",
        "traces",
        observe_filter.window_from_filters([]),
    )
    assert entries[0]["column_id"] == "trace_id"
    assert entries[0]["filter_config"]["filter_value"] == [observe_filter.NIL_ID]
    assert meta["topic_filter"]["matched"] == 0
    assert meta["topic_filter"]["sorting"] is True
    assert meta["topic_filter"]["share"] is None
    assert meta["topic_filter"]["unit_label"] == {"one": "run", "many": "runs"}


@pytest.mark.django_db
def test_a_merged_topic_filters_to_its_target_and_a_subtopic_names_its_parent(
    observe_project,
):
    target = _topics.topic(observe_project, "Refunds")
    merged = _topics.topic(
        observe_project, "Old", status=TopicStatus.MERGED, merged_into=target
    )
    sub = _topics.topic(observe_project, "Card", parent=target)
    _sorted_into(observe_project, target, 2)
    window = observe_filter.window_from_filters([])
    _, meta = observe_filter.topic_filter_entries(
        str(observe_project.id), f"want:{merged.id}", "sessions", window
    )
    assert meta["topic_filter"]["topic_id"] == str(target.id)
    assert meta["topic_filter"]["name"] == "Refunds"
    _, meta = observe_filter.topic_filter_entries(
        str(observe_project.id), f"want:{sub.id}", "sessions", window
    )
    assert meta["topic_filter"]["name"] == "Refunds › Card"


# ─── In a list action ────────────────────────────────────────────────────────
class _View:
    """Calls the filter as the list actions do: first in the body, then the
    meta onto the response."""

    def __init__(self):
        self.seen = None

    def list(self, request, *args, **kwargs):
        meta = observe_filter.apply_topic_filter(
            request, observe_filter.project_of_query
        )
        self.seen = {
            "filters": list(request.validated_query_data.get("filters") or []),
            "data": dict(request.validated_query_data),
            "kwargs": kwargs,
        }
        response = Response(
            {"status": True, "result": {"metadata": {"total_rows": 0}, "table": []}}
        )
        return observe_filter.attach_topic_meta(response, meta)


def _request(data, query=None):
    return types.SimpleNamespace(
        validated_query_data=data,
        query_params=query or {},
        user=None,
    )


@pytest.mark.django_db
def test_the_list_filter_appends_the_entry_and_the_meta(observe_project, monkeypatch):
    refunds = _topics.topic(observe_project, "Refunds")
    _sorted_into(observe_project, refunds, 1)
    monkeypatch.setattr(
        "tracer.services.topics.gate.topics_enabled", lambda request: True
    )
    monkeypatch.setattr(
        "tracer.views.topics._common.scoped_project",
        lambda request, pid: observe_project,
    )
    view = _View()
    data = {
        "project_id": observe_project.id,
        "filters": [{"column_id": "x"}],
        "topic": f"want:{refunds.id}",
    }
    response = view.list(_request(data), read_deadline="d")
    assert "topic" not in view.seen["data"]
    assert view.seen["filters"][0] == {"column_id": "x"}
    assert view.seen["filters"][1]["column_id"] == "session_id"
    assert view.seen["kwargs"] == {"read_deadline": "d"}
    assert response.data["result"]["metadata"]["topic_filter"]["name"] == "Refunds"


@pytest.mark.django_db
def test_the_list_filter_reads_the_url_when_the_serializer_has_no_field(
    observe_project, monkeypatch
):
    refunds = _topics.topic(observe_project, "Refunds")
    monkeypatch.setattr(
        "tracer.services.topics.gate.topics_enabled", lambda request: True
    )
    monkeypatch.setattr(
        "tracer.views.topics._common.scoped_project",
        lambda request, pid: observe_project,
    )
    view = _View()
    response = view.list(
        _request(
            {"project_id": observe_project.id, "filters": []},
            {"topic": f"want:{refunds.id}"},
        )
    )
    assert view.seen["filters"][0]["filter_config"]["filter_value"] == [
        observe_filter.NIL_ID
    ]
    assert response.data["result"]["metadata"]["topic_filter"]["matched"] == 0


@pytest.mark.django_db
def test_topics_off_or_another_tenant_leaves_the_list_alone(
    observe_project, monkeypatch
):
    refunds = _topics.topic(observe_project, "Refunds")
    param = f"want:{refunds.id}"
    monkeypatch.setattr(
        "tracer.services.topics.gate.topics_enabled", lambda request: False
    )
    view = _View()
    response = view.list(
        _request({"project_id": observe_project.id, "filters": [], "topic": param})
    )
    assert view.seen["filters"] == []
    assert "topic_filter" not in response.data["result"]["metadata"]

    monkeypatch.setattr(
        "tracer.services.topics.gate.topics_enabled", lambda request: True
    )
    monkeypatch.setattr(
        "tracer.views.topics._common.scoped_project", lambda request, pid: None
    )
    response = view.list(
        _request({"project_id": observe_project.id, "filters": [], "topic": param})
    )
    assert view.seen["filters"] == []
    assert "topic_filter" not in response.data["result"]["metadata"]


def test_without_a_topic_the_list_is_untouched():
    view = _View()
    data = {"project_id": "p1", "filters": [{"column_id": "x"}]}
    view.list(_request(data))
    assert view.seen["filters"] == [{"column_id": "x"}]


@pytest.mark.django_db
def test_a_failure_never_breaks_the_list(observe_project, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("store down")

    monkeypatch.setattr(
        "tracer.services.topics.gate.topics_enabled", lambda request: True
    )
    monkeypatch.setattr(
        "tracer.views.topics._common.scoped_project",
        lambda request, pid: observe_project,
    )
    monkeypatch.setattr(observe_filter, "topic_filter_entries", boom)
    view = _View()
    response = view.list(
        _request(
            {
                "project_id": observe_project.id,
                "filters": [],
                "topic": f"want:{TOPIC_ID}",
            }
        )
    )
    assert response.status_code == 200
    assert view.seen["filters"] == []
