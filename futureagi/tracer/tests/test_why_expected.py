"""Marking the change an explanation found as expected: the marker it records
(named after the change, at the change's time), repeats, who may mark, the
switch, the hourly limit, the explanation's read-back, and that the Agent
lane, the marker list and the Compare lookup leave expected markers out.

Signed-in callers sign in for real, as in test_why_markers.py.
"""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from django.db import connection, connections, transaction
from django.utils import timezone
from rest_framework import status

from accounts.authentication import APIKeyAuthentication
from accounts.models.workspace import WorkspaceMembership
from tfc.temporal.why import client as why_client
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401
from tracer.models.why import (
    COMPLETED,
    EXPECTED,
    MARKER_NAME_MAX,
    RELEASE,
    RUNNING,
    SOURCE_UI,
    ChangeMarker,
    WhyExplanation,
    validate_marker_name,
)
from tracer.services.why import events, lanes
from tracer.services.why.collectors import agent
from tracer.tests.test_why_markers import (
    EDITOR,
    NO_SEAT_REFUSED,
    VIEWER,
    WRITE_REFUSED,
    _key,
    _key_client,
    _marker,
    _member,
    _other_organization,
    _other_workspace,
    _project_in,
    _recent,
    _session,
    _window,
)
from tracer.views import why as why_views

pytestmark = pytest.mark.django_db

EXPLANATIONS = "/tracer/why/explanations/"
MARKERS = "/tracer/why/markers/"


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    allowed = {"insights"}
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id in allowed, feature_id=feature_id
        ),
    )
    return allowed


@pytest.fixture
def explainer_on(settings):
    """A self-hosted install with the explainer switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


@pytest.fixture
def explainer_off(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = False


@pytest.fixture
def started(monkeypatch):
    """Explanation workflow starts, without Temporal."""
    calls: list[str] = []

    def start(explanation_id):
        calls.append(explanation_id)
        return why_client.workflow_id_for(explanation_id)

    monkeypatch.setattr(why_client, "start_why_explanation", start)
    return calls


def _change(label, at, kind="eval", event_id=None):
    return {
        "id": event_id or f"{kind}:{uuid.uuid4().hex[:12]}",
        "kind": kind,
        "at": at.isoformat(),
        "label": label,
        "ramp": None,
        "origin": "from Evals",
        "ref": "",
        "diff": None,
    }


def _explained(
    project, label="Tone v4", at=None, lead="cause", event_id=None, **fields
):
    """A completed explanation whose change is ``label`` at ``at``: its cause,
    or with ``lead="part"`` only the largest measured part."""
    change = _change(label, at or _recent(2), event_id=event_id)
    steps = [
        {"kind": "start", "value": 90.0},
        {"kind": "step", "event_id": change["id"], "value": -6.0},
    ]
    result = {
        "family": "measurement",
        "verdict": {"kind": "cause", "headline": "9 of 10 points"},
        "cause_event_id": change["id"] if lead == "cause" else None,
        "events": [change],
        "waterfall": steps if lead == "part" else [],
    }
    values = {
        "project": project,
        "organization_id": project.organization_id,
        "workspace_id": project.workspace_id,
        "status": COMPLETED,
        "request": {"label": "Tone"},
        "result": result,
        "snapshot_at": timezone.now(),
        **fields,
    }
    return WhyExplanation.no_workspace_objects.create(**values)


def _mark(client, explanation):
    return client.post(f"{EXPLANATIONS}{explanation.id}/expected/", format="json")


def _detail(client, explanation):
    response = client.get(f"{EXPLANATIONS}{explanation.id}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _expected(project):
    return ChangeMarker.no_workspace_objects.filter(project=project, kind=EXPECTED)


# ─── Marking ─────────────────────────────────────────────────────────────────
def test_an_editor_marks_the_change_once_and_the_explanation_reads_it_back(
    organization, workspace, observe_project, licensed, explainer_on
):
    editor = _member(organization, workspace, **EDITOR)
    client = _session(editor, organization, workspace)
    at = _recent(3)
    explanation = _explained(observe_project, at=at)
    assert _detail(client, explanation)["marked_expected"] is False

    created = _mark(client, explanation)
    assert created.status_code == status.HTTP_201_CREATED, created.content
    shown = created.json()["result"]
    assert (shown["kind"], shown["name"], shown["source"]) == (
        EXPECTED,
        "Tone v4",
        SOURCE_UI,
    )
    row = ChangeMarker.no_workspace_objects.get(id=shown["id"])
    assert (row.kind, row.name, row.at) == (EXPECTED, "Tone v4", at)
    assert row.created_by_id == editor.id and row.api_key_id is None
    assert row.organization_id == observe_project.organization_id
    assert row.workspace_id == observe_project.workspace_id
    assert shown["metadata"] == {"explanation_id": str(explanation.id)}
    assert _detail(client, explanation)["marked_expected"] is True

    # Marking it again is the same marker.
    again = _mark(client, explanation)
    assert again.status_code == status.HTTP_200_OK, again.content
    assert again.json()["result"]["id"] == shown["id"]
    # So is marking the same change from another explanation, which then
    # reads it back as marked too.
    other = _explained(
        observe_project,
        at=at,
        label="Renamed eval v4",
        event_id=explanation.result["cause_event_id"],
    )
    assert _detail(client, other)["marked_expected"] is True
    same = _mark(client, other)
    assert same.status_code == status.HTTP_200_OK, same.content
    assert same.json()["result"]["id"] == shown["id"]
    assert _detail(client, other)["marked_expected"] is True
    assert _expected(observe_project).count() == 1

    # Once removed, the change reads unmarked and can be marked again.
    row.delete()
    assert _detail(client, explanation)["marked_expected"] is False
    renewed = _mark(client, explanation)
    assert renewed.status_code == status.HTTP_201_CREATED, renewed.content
    assert renewed.json()["result"]["id"] != shown["id"]


def test_a_snapshot_only_mark_keeps_its_identity(
    organization, workspace, user, observe_project, licensed, explainer_on, monkeypatch
):
    client = _session(user, organization, workspace)
    at = _recent(3)
    origin = _explained(observe_project, at=at, lead="part")
    event_id = origin.result["waterfall"][1]["event_id"]
    renamed = _explained(observe_project, at=at, label="New label", event_id=event_id)
    other = _explained(observe_project, at=at)
    original = _marker(
        observe_project,
        name="Tone v4",
        at=at,
        kind=EXPECTED,
        metadata={"explanation_id": str(origin.id)},
    )
    monkeypatch.setattr(why_views, "MARKERS_PER_HOUR", 0)
    assert _detail(client, origin)["marked_expected"] is True
    assert _detail(client, renamed)["marked_expected"] is True
    assert _detail(client, other)["marked_expected"] is False
    for explanation in (renamed, origin):
        repeated = _mark(client, explanation)
        assert repeated.status_code == status.HTTP_200_OK, repeated.content
        assert repeated.json()["result"]["id"] == str(original.id)
    assert _expected(observe_project).count() == 1
    assert why_views.cache.get(f"why-marker:{observe_project.pk}") is None


def test_changes_with_the_same_time_and_display_name_are_marked_separately(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    at = _recent(3)
    prefix = "x" * MARKER_NAME_MAX
    first = _explained(observe_project, label=prefix + "a", at=at)
    second = _explained(observe_project, label=prefix + "b", at=at)
    one = _mark(client, first)
    assert one.status_code == status.HTTP_201_CREATED
    assert _detail(client, second)["marked_expected"] is False
    two = _mark(client, second)
    assert two.status_code == status.HTTP_201_CREATED
    assert one.json()["result"]["name"] == two.json()["result"]["name"] == prefix
    assert one.json()["result"]["id"] != two.json()["result"]["id"]
    assert _detail(client, first)["marked_expected"] is True
    assert _detail(client, second)["marked_expected"] is True


def test_without_a_cause_the_largest_measured_part_is_marked(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    at = _recent(5)
    explanation = _explained(observe_project, label="Cache rule", at=at, lead="part")

    created = _mark(client, explanation)
    assert created.status_code == status.HTTP_201_CREATED, created.content
    row = _expected(observe_project).get()
    assert (row.name, row.at) == ("Cache rule", at)


def test_a_change_older_than_thirty_days_can_still_be_marked(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    """The time is the snapshot's, not one typed in, so the window a release
    must be recorded in does not apply."""
    client = _session(user, organization, workspace)
    at = _recent(24 * 40)
    created = _mark(client, _explained(observe_project, at=at))
    assert created.status_code == status.HTTP_201_CREATED, created.content
    assert _expected(observe_project).get().at == at


def test_the_name_is_one_printable_line_of_at_most_128_characters():
    for label, name in (
        ("Tone v4", "Tone v4"),
        ("  Tone\n  v4\t", "Tone v4"),
        ("Tone\x00v4", "Tone v4"),
        ("Tone \ud800v4", "Tone v4"),
        ("x" * 300, "x" * MARKER_NAME_MAX),
        ("x" * (MARKER_NAME_MAX - 1) + " y", "x" * (MARKER_NAME_MAX - 1)),
    ):
        assert why_views._marker_name(label) == name, repr(label)
        validate_marker_name(name)
    for label in ("", "   ", "\x00\x01", None):
        assert why_views._marker_name(label) == ""


def test_an_explanation_with_no_change_to_mark_is_refused(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    nothing = {"cause_event_id": None, "events": [], "waterfall": []}
    missing = {
        "cause_event_id": "eval:gone",
        "events": [_change("Tone v4", _recent(2))],
        "waterfall": [],
    }
    for explanation in (
        _explained(observe_project, status=RUNNING),
        _explained(observe_project, result=nothing),
        _explained(observe_project, result=missing),
        # A label with nothing printable in it names nothing.
        _explained(observe_project, label="\N{ZERO WIDTH SPACE}\N{LINE SEPARATOR}"),
    ):
        response = _mark(client, explanation)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        # Nothing to mark, so nothing is read back either.
        assert "marked_expected" not in _detail(client, explanation)
    assert not _expected(observe_project).exists()


def test_an_explanation_outside_the_callers_scope_answers_404(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    _, theirs = _other_organization()
    elsewhere = _project_in(organization, _other_workspace(organization, user))
    editor = _member(organization, workspace, **EDITOR)
    client = _session(editor, organization, workspace)
    allowed = _mark(client, _explained(observe_project))
    assert allowed.status_code == status.HTTP_201_CREATED
    hidden_ids = (_explained(theirs).id, _explained(elsewhere).id, uuid.uuid4())
    for explanation_id in hidden_ids:
        response = client.post(
            f"{EXPLANATIONS}{explanation_id}/expected/", format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not _expected(theirs).exists()
    assert not _expected(elsewhere).exists()


def test_workspace_members_need_a_resolved_workspace_to_read_the_mark(
    organization, workspace, user, observe_project, licensed, explainer_on, monkeypatch
):
    member = _member(organization, workspace, **EDITOR)
    editor = _session(member, organization, workspace)
    owner = _session(user, organization, workspace)
    explanation = _explained(observe_project)
    assert _mark(owner, explanation).status_code == status.HTTP_201_CREATED
    # No workspace resolves for either caller; below Admin that leaves the
    # member with no seat, which is refused before the view runs.
    WorkspaceMembership.no_workspace_objects.filter(user=member).update(is_active=False)
    for method in ("_get_requested_workspace", "_get_user_default_workspace"):
        monkeypatch.setattr(APIKeyAuthentication, method, lambda *_, **__: None)
    assert _detail(owner, explanation)["marked_expected"] is True
    read = editor.get(f"{EXPLANATIONS}{explanation.id}/")
    assert read.status_code == status.HTTP_403_FORBIDDEN, read.content
    assert read.json()["code"] == NO_SEAT_REFUSED, read.content
    assert b"marked_expected" not in read.content
    marked = _mark(editor, explanation)
    assert marked.status_code == status.HTTP_403_FORBIDDEN, marked.content
    assert marked.json()["code"] == NO_SEAT_REFUSED, marked.content
    assert _expected(observe_project).count() == 1


def test_a_viewer_reads_the_explanation_but_cannot_mark_it(
    organization, workspace, observe_project, licensed, explainer_on
):
    person = _member(organization, workspace, **VIEWER)
    viewer = _session(person, organization, workspace)
    explanation = _explained(observe_project)

    refused = _mark(viewer, explanation)
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert WRITE_REFUSED in str(refused.data)
    assert not _expected(observe_project).exists()
    assert _detail(viewer, explanation)["marked_expected"] is False


def test_an_api_key_cannot_mark(organization, observe_project, licensed, explainer_on):
    client = _key_client(_key(organization))
    refused = _mark(client, _explained(observe_project))
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert not _expected(observe_project).exists()


def test_marking_answers_404_and_nothing_is_read_back_while_the_explainer_is_off(
    organization, workspace, user, observe_project, licensed, explainer_off
):
    client = _session(user, organization, workspace)
    explanation = _explained(observe_project)
    response = _mark(client, explanation)
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert not _expected(observe_project).exists()
    assert "marked_expected" not in _detail(client, explanation)


def test_marking_is_refused_without_insights(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    explanation = _explained(observe_project)
    licensed.clear()
    response = _mark(client, explanation)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert not _expected(observe_project).exists()


def _ask_answer_request():
    """What an explanation of an Ask answer's share was asked about."""
    metric = {
        "type": "ask_answer",
        "task_id": str(uuid.uuid4()),
        "config_id": str(uuid.uuid4()),
        "label": "No",
    }
    return {"metric": metric, "label": "“No” answers"}


def test_marking_an_ask_answers_change_needs_instant_eval(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    """Marking an Ask answer's change needs Instant eval as well as Insights,
    as reading its explanation does, even when the change is already marked.
    In the same organization a system metric's change, which needs Insights
    alone, is still marked."""
    client = _session(user, organization, workspace)
    licensed.add("instant_eval")
    marked = _explained(observe_project, request=_ask_answer_request())
    created = _mark(client, marked)
    assert created.status_code == status.HTTP_201_CREATED, created.content
    unmarked = _explained(
        observe_project, label="Tone v5", request=_ask_answer_request()
    )

    licensed.discard("instant_eval")
    for explanation in (marked, unmarked):
        refused = _mark(client, explanation)
        assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED, explanation
    assert _expected(observe_project).count() == 1
    system = _mark(client, _explained(observe_project, label="Tone v6"))
    assert system.status_code == status.HTTP_201_CREATED, system.content
    assert _expected(observe_project).count() == 2


def test_no_read_serves_a_retired_explanations_quoted_turns(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    """Once a deleted trace retires the explanation whose example pair quotes
    it, the list, the explanation itself and marking its change serve none
    of the pair's text, and the stored row no longer holds it."""
    from tracer.services import analysis_retention as retention

    client = _session(user, organization, workspace)
    text = "private source text"
    quoted = uuid.uuid4()
    pair = {
        side: {
            "label": label,
            "trace_id": trace,
            "turns": [{"role": "assistant", "text": text, "differs": True}],
        }
        for side, label, trace in (
            ("before", "Other versions · pass", str(uuid.uuid4())),
            ("after", "Support v2 · fail", quoted.hex),
        )
    }
    change = _change("Tone v4", _recent(2))
    result = {
        "family": "agent",
        "verdict": {"kind": "cause", "headline": "Tone v4 · 9 of 10 points"},
        "cause_event_id": change["id"],
        "events": [change],
        "waterfall": [],
        "behaviour": {
            "event_id": change["id"],
            "summary": {"example_pair": pair},
            "reason": None,
        },
    }
    explanation = _explained(observe_project, result=result)
    listing = {"project_id": str(observe_project.id)}

    def reads():
        return (
            client.get(EXPLANATIONS, listing),
            client.get(f"{EXPLANATIONS}{explanation.id}/"),
            _mark(client, explanation),
        )

    listed, shown, marked = reads()
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert str(explanation.id) in listed.content.decode()
    assert shown.status_code == status.HTTP_200_OK, shown.content
    assert text in shown.content.decode()
    assert marked.status_code == status.HTTP_201_CREATED, marked.content

    retired = retention.retire_analysis_sources(
        project_id=observe_project.id, trace_ids=[quoted]
    )
    assert retired["why_explanations"] == 1
    listed, shown, marked = reads()
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert str(explanation.id) not in listed.content.decode()
    assert shown.status_code == status.HTTP_404_NOT_FOUND
    assert marked.status_code == status.HTTP_404_NOT_FOUND
    for response in (listed, shown, marked):
        assert text not in response.content.decode()
    stored = WhyExplanation._base_manager.get(pk=explanation.pk)
    assert stored.deleted
    assert text not in json.dumps(stored.result)


def test_marks_and_releases_share_the_projects_hourly_limit(
    organization, workspace, user, observe_project, licensed, explainer_on, monkeypatch
):
    """A repeat of a marked change is not a new marker, so it is still
    answered once the limit is reached."""
    monkeypatch.setattr(why_views, "MARKERS_PER_HOUR", 2)
    client = _session(user, organization, workspace)
    first = _explained(observe_project, label="Tone v4")
    created = _mark(client, first)
    assert created.status_code == status.HTTP_201_CREATED, created.content
    release = {
        "project_id": str(observe_project.id),
        "name": "v1.2.0",
        "at": _recent().isoformat(),
    }
    recorded = client.post(MARKERS, release, format="json")
    assert recorded.status_code == status.HTTP_201_CREATED, recorded.content

    refused = _mark(client, _explained(observe_project, label="Tone v5"))
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    repeat = _mark(client, first)
    assert repeat.status_code == status.HTTP_200_OK, repeat.content
    assert _expected(observe_project).count() == 1


@pytest.mark.django_db(transaction=True)
def test_repeat_and_name_allocation_use_committed_marks(
    organization,
    workspace,
    user,
    observe_project,
    licensed,
    explainer_on,
    lagging_replica,  # noqa: F811
    settings,
    monkeypatch,
):
    settings.READ_REPLICA_OPT_IN = ["ChangeMarker"]
    monkeypatch.setattr(why_views, "MARKERS_PER_HOUR", 2)
    client = _session(user, organization, workspace)
    at = _recent(3)
    first = _explained(observe_project, at=at)
    second = _explained(observe_project, at=at)
    lagging_replica.freeze()
    created = _mark(client, first)
    assert created.status_code == status.HTTP_201_CREATED, created.content
    assert not _expected(observe_project).exists()
    repeated = _mark(client, first)
    assert repeated.status_code == status.HTTP_200_OK, repeated.content
    assert repeated.json()["result"]["id"] == created.json()["result"]["id"]
    assert why_views.cache.get(f"why-marker:{observe_project.pk}") == 1
    distinct = _mark(client, second)
    assert distinct.status_code == status.HTTP_201_CREATED, distinct.content
    assert distinct.json()["result"]["id"] != created.json()["result"]["id"]
    assert _expected(observe_project).using("default").count() == 2


@pytest.mark.django_db(transaction=True)
def test_overlapping_marks_share_the_last_slot(
    organization, workspace, user, observe_project, licensed, explainer_on, monkeypatch
):
    monkeypatch.setattr(why_views, "MARKERS_PER_HOUR", 1)
    first = _session(user, organization, workspace)
    editor = _member(organization, workspace, **EDITOR)
    second = _session(editor, organization, workspace)
    at = _recent(3)
    explanation = _explained(observe_project, at=at)
    other = _explained(
        observe_project,
        at=at,
        event_id=explanation.result["cause_event_id"],
    )
    retry_started = Event()

    def observe_retry(execute, sql, params, many, context):
        # Release the first transaction once the retry is locking its project
        # or has taken its snapshot of the currently committed markers.
        if "FOR NO KEY UPDATE" in sql and '"tracer_why_explanation"' in sql:
            retry_started.set()
        answer = execute(sql, params, many, context)
        if sql.startswith("SELECT") and '"tracer_change_marker"' in sql:
            retry_started.set()
        return answer

    def retry():
        try:
            with connection.execute_wrapper(observe_retry):
                return _mark(second, other)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            created = _mark(first, explanation)
            assert created.status_code == status.HTTP_201_CREATED, created.content
            pending = pool.submit(retry)
            assert retry_started.wait(timeout=10)
        repeated = pending.result(timeout=10)
    assert repeated.status_code == status.HTTP_200_OK, repeated.content
    assert repeated.json()["result"]["id"] == created.json()["result"]["id"]
    assert _expected(observe_project).count() == 1


# ─── Expected markers are not releases ───────────────────────────────────────
def test_the_agent_lane_ignores_expected_markers(observe_project):
    start, end = _window()
    _marker(observe_project, name="Tone v4", kind=EXPECTED, at=start)
    # An expected marker alone does not connect the lane.
    assert agent.collect(observe_project, start, end, None) == ("", [])

    release = _marker(observe_project, name="v1", at=start + timedelta(hours=1))
    _marker(
        observe_project, name="Tone v5", kind=EXPECTED, at=start + timedelta(hours=2)
    )
    origin, found = agent.collect(observe_project, start, end, None)
    assert origin == agent.FROM_MARKERS
    assert [event["ref"] for event in found] == [str(release.id)]

    result = events.collect(observe_project, start, end, run=lambda *_: [])
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["agent"] == lanes.CONNECTED
    labels = [e["label"] for e in result["events"] if e["kind"] == "agent"]
    assert labels == ["v1"]


def test_the_marker_list_and_compare_ignore_expected_markers(
    organization, workspace, user, observe_project, licensed, explainer_on, started
):
    release = _marker(observe_project, name="v1.2.0", at=_recent(2))
    expected = _marker(observe_project, name="Tone v4", kind=EXPECTED, at=_recent(1))
    client = _session(user, organization, workspace)

    for query in ({}, {"recent": "1"}):
        listed = client.get(MARKERS, {"project_id": str(observe_project.id), **query})
        assert listed.status_code == status.HTTP_200_OK, listed.content
        shown = listed.json()["result"]["markers"]
        assert [m["id"] for m in shown] == [str(release.id)], query
        assert {m["kind"] for m in shown} == {RELEASE}

    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    question = {
        "project_id": str(observe_project.id),
        "metric": {"type": "system_metric", "id": "error_rate"},
        "start": (end - timedelta(days=7)).isoformat(),
        "end": end.isoformat(),
        "compare": "before_marker",
    }
    response = client.post(
        EXPLANATIONS, {**question, "marker_id": str(expected.id)}, format="json"
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert started == []
    response = client.post(
        EXPLANATIONS, {**question, "marker_id": str(release.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(started) == 1
