"""Starting an explanation of one topic's measure, as the Why page's topic
menus and "Explain a number" start one: which measures a live topic takes,
what the saved request keeps, and asking a filtered topic again through
``filters_from``, which copies the filters on the server so the page never
holds their values.
"""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.topics import Topic, TopicAssignment, TopicSessionFact
from tracer.models.why import RELEASE, WhyExplanation
from tracer.services.why import (
    change_journey,
    events,
    explanations,
    lanes,
    lookup,
    topic_series,
)
from tracer.services.why.collectors import agent as agent_lane
from tracer.tests._topics import live, topic
from tracer.tests.test_why_markers import (
    VIEWER,
    WRITE_REFUSED,
    _marker,
    _member,
    _project_in,
    _session,
)
from tracer.tests.test_why_topic_series import URL, _request
from tracer.tests.test_why_topic_series import enabled as enabled

pytestmark = pytest.mark.django_db

SESSION = "11111111-0000-4000-8000-000000000001"


def _session_filter(value=SESSION):
    """One shared session filter, as the topic page sends it."""
    return [
        {
            "column_id": "session_id",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": value,
            },
        }
    ]


@pytest.fixture
def subject(observe_project):
    live(observe_project)
    return topic(observe_project, "Refund status")


def _start(client, body):
    return client.post(URL, body, format="json")


def _row(response) -> WhyExplanation:
    assert response.status_code == 200, response.content
    return WhyExplanation.no_workspace_objects.get(pk=response.json()["result"]["id"])


def _count(project) -> int:
    return WhyExplanation.no_workspace_objects.filter(project=project).count()


def _with_measure(body, measure):
    return {**body, "metric": {**body["metric"], "id": measure}}


def _saved(project, request):
    """An explanation of ``project`` asked as ``request``, made directly."""
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        request=request,
    )


# ─── Which measures a live topic takes ───────────────────────────────────────
def test_a_live_topic_starts_on_its_own_measures_and_keeps_its_scope(
    auth_client, observe_project, subject, eval_template
):
    eval_template.config = {"output": "Pass/Fail"}
    eval_template.save(update_fields=["config"])
    check = CustomEvalConfig.objects.create(
        name="Was it saved?", project=observe_project, eval_template=eval_template
    )
    body = _request(observe_project, subject.pk)
    for measure in ("resolution_rate", "escalation_rate", f"eval:{check.pk}"):
        row = _row(_start(auth_client, _with_measure(body, measure)))
        assert row.request["metric"]["id"] == measure
        assert row.request["scope"] == {
            "topic_id": str(subject.pk),
            "lens": "want",
            "name": "Refund status",
        }
        assert row.request["window"]["bucket"] == "day"
    assert _count(observe_project) == 3


def test_the_same_topic_question_again_is_the_same_explanation(
    auth_client, observe_project, subject
):
    body = _request(observe_project, subject.pk)
    first = _row(_start(auth_client, body))
    again = _row(_start(auth_client, body))
    assert again.pk == first.pk
    assert _count(observe_project) == 1


@pytest.mark.parametrize("measure", ["thumbs_down_rate", "attr:plan_tier"])
def test_a_measure_a_topic_cannot_explain_answers_404(
    auth_client, observe_project, subject, measure
):
    body = _with_measure(_request(observe_project, subject.pk), measure)
    assert _start(auth_client, body).status_code == 404
    assert _count(observe_project) == 0


def test_an_inactive_topic_or_another_lens_answers_404(
    auth_client, observe_project, subject
):
    body = _request(observe_project, subject.pk)
    wrong_lens = {**body, "metric": {**body["metric"], "lens": "short"}}
    assert _start(auth_client, wrong_lens).status_code == 404
    Topic.no_workspace_objects.filter(pk=subject.pk).update(status="hidden")
    assert _start(auth_client, body).status_code == 404
    assert _count(observe_project) == 0


def test_a_live_topic_compares_around_a_release(auth_client, observe_project, subject):
    at = (timezone.now() - timedelta(days=3)).replace(microsecond=0)
    release = _marker(observe_project, name="v1.4.2", at=at)
    assert release.kind == RELEASE
    body = {
        **_request(observe_project, subject.pk),
        "compare": "before_marker",
        "marker_id": str(release.pk),
    }
    row = _row(_start(auth_client, body))
    assert row.request["compare"]["mode"] == "before_marker"
    assert row.request["compare"]["marker_id"] == str(release.pk)
    assert row.request["scope"]["topic_id"] == str(subject.pk)


# ─── Asking a filtered topic again ───────────────────────────────────────────
def test_filters_from_copies_the_source_explanations_filters(
    auth_client, observe_project, subject
):
    body = _request(observe_project, subject.pk)
    source = _row(_start(auth_client, {**body, "topic_filters": _session_filter()}))
    kept = source.request["scope"]["topic_filters"]
    assert kept[0]["filter_config"]["filter_value"] == SESSION

    # Another measure of the same topic, with the filters copied, not sent.
    again = {**_with_measure(body, "escalation_rate"), "filters_from": str(source.pk)}
    row = _row(_start(auth_client, again))
    assert row.pk != source.pk
    assert row.request["scope"]["topic_filters"] == kept
    assert row.request["metric"]["id"] == "escalation_rate"
    # The page still reads only how many there are.
    detail = auth_client.get(f"{URL}{row.pk}/").json()["result"]
    assert detail["request"]["scope"]["filter_count"] == 1
    assert SESSION not in json.dumps(detail)

    # Asked again the same way, it is the same explanation.
    assert _row(_start(auth_client, again)).pk == row.pk
    assert _count(observe_project) == 2


def test_filters_from_an_unfiltered_explanation_asks_the_whole_topic(
    auth_client, observe_project, subject
):
    body = _request(observe_project, subject.pk)
    source = _row(_start(auth_client, body))
    again = {**_with_measure(body, "escalation_rate"), "filters_from": str(source.pk)}
    row = _row(_start(auth_client, again))
    assert "topic_filters" not in row.request["scope"]


@pytest.mark.parametrize(
    "case", ["run_id", "before_marker", "topic_filters", "system_metric"]
)
def test_filters_from_is_refused_where_filters_do_not_apply(
    auth_client, observe_project, subject, case
):
    body = _request(observe_project, subject.pk)
    source = _row(_start(auth_client, {**body, "topic_filters": _session_filter()}))
    asked = {**_with_measure(body, "escalation_rate"), "filters_from": str(source.pk)}
    if case == "run_id":
        asked["metric"] = {**asked["metric"], "run_id": str(uuid4())}
    elif case == "before_marker":
        asked.update(compare="before_marker", marker_id=str(uuid4()))
    elif case == "topic_filters":
        asked["topic_filters"] = _session_filter()
    else:
        asked["metric"] = {"type": "system_metric", "id": "error_rate"}
    response = _start(auth_client, asked)
    assert response.status_code == 400, response.content
    assert "filters_from" in response.content.decode()
    assert _count(observe_project) == 1


def test_filters_from_another_project_or_an_unknown_one_answers_404(
    auth_client, observe_project, organization, workspace, subject
):
    elsewhere = _project_in(organization, workspace, "Next door")
    theirs = _saved(elsewhere, {"scope": {"topic_filters": _session_filter()}})
    body = _request(observe_project, subject.pk)
    for source_id in (theirs.pk, uuid4()):
        response = _start(auth_client, {**body, "filters_from": str(source_id)})
        assert response.status_code == 404, response.content
    assert _count(observe_project) == 0


def test_filters_from_refuses_filters_that_no_longer_validate(
    auth_client, observe_project, subject
):
    unreadable = {"scope": {"topic_filters": [{"column_id": "session_id"}]}}
    source = _saved(observe_project, unreadable)
    body = {**_request(observe_project, subject.pk), "filters_from": str(source.pk)}
    response = _start(auth_client, body)
    assert response.status_code == 400, response.content
    assert _count(observe_project) == 1


# ─── The change a topic's page shows ─────────────────────────────────────────
def _asked_across(client, project, subject, *, days, now):
    """Asks what set the last ``days`` apart from as many days before them, as
    the topic page's Explain this change does; returns the saved run."""
    start = now - timedelta(days=2 * days)
    body = {
        **_request(project, subject.pk),
        "start": start.isoformat(),
        "end": now.isoformat(),
        "split_at": (now - timedelta(days=days)).isoformat(),
    }
    return _row(_start(client, body))


def _explained(row, monkeypatch, found=()):
    """Runs the stages over ``row`` with ``found`` as the changes read."""
    seen = []

    def collect(project, since, until, *args, **kwargs):
        seen.append((since, until))
        origins = {event["kind"]: event["origin"] for event in found}
        return {
            "events": [dict(event) for event in found],
            "sources": lanes.source_states(
                {"model": "from span attribute model", **origins}
            ),
        }

    monkeypatch.setattr(events, "collect", collect)
    return _decided(row), seen


def _decided(row) -> dict:
    """Runs the stages over ``row`` up to its verdict; what it then keeps."""
    for stage in (
        explanations.read_series,
        explanations.collect_events,
        explanations.compare_candidates,
        explanations.split_change,
        explanations.decide,
    ):
        stage(str(row.pk))
    row.refresh_from_db()
    kept: dict = row.result
    return kept


def _seeded(project, subject, now, sides, model=None, release=None, prompt=None):
    """``sides``: ``(days ago, sessions, resolved)`` each."""
    facts = []
    for ago, sessions, resolved in sides:
        for i in range(sessions):
            at = now - timedelta(days=ago) + timedelta(minutes=i)
            attrs = {"model": model(at)} if model else {}
            if release:
                attrs["service_version"] = release
            if prompt:
                attrs["prompt_version"] = prompt
            facts.append(
                TopicSessionFact(
                    project=project,
                    unit_id=str(uuid4()),
                    started_at=at,
                    outcome="resolved" if i < resolved else "unresolved",
                    attrs=attrs,
                )
            )
    TopicSessionFact.no_workspace_objects.bulk_create(facts)
    TopicAssignment.no_workspace_objects.bulk_create(
        TopicAssignment(
            project=project,
            lens="want",
            fact=fact,
            unit_id=fact.unit_id,
            started_at=fact.started_at,
            topic=subject,
        )
        for fact in facts
    )


def _on_the_page(project, subject, now, days):
    """The topic page's own reading of the same days."""
    from tracer.services.topics import topic_detail

    found = topic_detail.detail(
        project,
        subject,
        window=(now - timedelta(days=days), now),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    return next(
        m for m in found["metrics"] if m["id"] in ("measure", "resolution_rate")
    )


def test_the_change_explained_is_the_one_the_page_shows(
    auth_client, observe_project, subject, monkeypatch
):
    """This week against the one before: the levels are the page's own, over
    every session of each week, so a day of two sessions weighs two sessions;
    and a model that came in anywhere in the two weeks is what is named."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    switched = now - timedelta(days=9)
    model = lambda at: "new" if at >= switched else "old"  # noqa: E731
    sides = [(13, 2, 2), (12, 60, 18), (8, 40, 14), (5, 60, 40), (1, 3, 0)]
    _seeded(observe_project, subject, now, sides, model)
    arrival = lanes.event(
        "model",
        "new",
        switched,
        "new",
        "from span attribute model",
        "new",
        ramp=[{"t": switched, "share": 1.0}],
    )

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, seen = _explained(row, monkeypatch, [arrival])

    before, after = result["change"]["segments"]
    assert (before["n"], after["n"]) == (102, 63)
    assert before["mean"] == pytest.approx(100 * 34 / 102)
    assert after["mean"] == pytest.approx(100 * 40 / 63)
    shown = _on_the_page(observe_project, subject, now, 7)
    assert shown["value"] == pytest.approx(after["mean"] / 100, abs=1e-4)
    assert shown["previous"] == pytest.approx(before["mean"] / 100, abs=1e-4)
    assert shown["significant"] is True
    onset = result["change"]["onset"]
    assert onset["t"] == row.request["split_at"]
    assert onset["delta"] == pytest.approx(after["mean"] - before["mean"])
    # Both weeks are read for changes, and one days before the split fits.
    assert seen[0] == (now - timedelta(days=14), now)
    assert arrival["id"] in result["comparisons"]
    assert "just before" not in result["verdict"]["sentence"]
    assert "new" in result["verdict"]["sentence"]


def test_failure_and_recovery_starts_from_the_levels_of_the_title(
    auth_client, observe_project, subject, monkeypatch
):
    """Two weeks of a topic split inside a day: the change's own section gives
    the two levels of the title, over every session of each week, the hours of
    the split day included."""
    now = (timezone.now() - timedelta(days=1)).replace(
        hour=15, minute=0, second=0, microsecond=0
    )
    before = [(14, 20, 18), (10, 60, 54), (7.2, 20, 2)]
    after = [(6.9, 40, 4), (4, 60, 30), (0.2, 20, 10)]
    # The same first and last days, outside the two weeks.
    outside = [(14.1, 7, 0), (-0.1, 7, 7)]
    split = now - timedelta(days=7)
    _seeded(
        observe_project,
        subject,
        now,
        [*before, *after, *outside],
        lambda at: "new" if at >= split else "old",
    )

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch)
    explanations.save(str(row.pk))
    row.refresh_from_db()

    was, moved_to = result["change"]["segments"]
    assert (was["mean"], was["n"]) == (pytest.approx(74), 100)
    assert (moved_to["mean"], moved_to["n"]) == (pytest.approx(100 * 44 / 120), 120)
    [step] = row.result["change_journey"]["transitions"]
    for side, level in (("before", was), ("after", moved_to)):
        assert step[side]["value"] == level["mean"]
        assert step[side]["n"] == level["n"]
        assert step[side]["start"] == level["start"]
    assert step["before"]["end"] == step["after"]["start"] == row.request["split_at"]
    # The versions come from the whole days either side of the split day, and
    # from the window's own part of its first and last one.
    assert step["quality"] == "observed"
    assert step["read"] == {"before": 80, "after": 80}
    models = [change for change in step["changes"] if change["key"] == "model"]
    assert [(m["before"]["label"], m["after"]["label"]) for m in models] == [
        ("old", "new")
    ]


def test_the_split_reads_the_days_the_headline_reads(
    auth_client, observe_project, subject, monkeypatch
):
    """The day still filling counts in both, so Where it dropped gives the
    page's own change, over all its sessions."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    _seeded(
        observe_project,
        subject,
        now,
        [(10, 80, 64), (5, 60, 30), (0.02, 20, 0)],
        # Two values, so there is a split.
        lambda at: "old" if at.minute % 2 else "new",
    )

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch)

    before, after = result["change"]["segments"]
    split = result["decompose"]["split"]
    assert (before["n"], after["n"]) == (80, 80)
    for side, level in (("0", before), ("1", after)):
        assert sum(part[f"n{side}"] for part in split["segments"]) == level["n"]
    assert split["delta"] == pytest.approx(after["mean"] - before["mean"])
    # The versions' own rates beside it are of the same sessions.
    (models,) = [item for item in result["topic_evidence"] if item["key"] == "model"]
    assert sum(group["n"] for group in models["groups"]) == 160


def test_too_few_sessions_say_so_with_both_levels(
    auth_client, observe_project, subject, monkeypatch
):
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    _seeded(observe_project, subject, now, [(10, 60, 21), (3, 27, 16)])

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch)

    assert result["verdict"]["headline"] == "Too few to tell"
    assert result["verdict"]["sentence"] == (
        "The Refund status resolution rate went from 35% (60 sessions) to 59% "
        "(27 sessions). With fewer than 30 sessions on a side, a gap like this "
        "can be chance."
    )
    assert result["family"] is None and result["odds"] is None
    assert _on_the_page(observe_project, subject, now, 7)["significant"] is False


def test_a_gap_that_can_be_chance_is_no_change(
    auth_client, observe_project, subject, monkeypatch
):
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    _seeded(observe_project, subject, now, [(10, 60, 30), (3, 60, 33)])

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch)

    assert result["change"]["is_noise"] is True
    assert result["verdict"]["headline"] == "Not a real change"
    sentence = result["verdict"]["sentence"]
    assert "went from 50% (60 sessions) to 55% (60 sessions)." in sentence
    assert "comes up by chance about 1 in 2 times." in sentence
    assert result["family"] == "noise"


def _beside(project, now, n=13):
    """``n`` more topics whose rates held, as the Topics list tests them."""
    for i in range(n):
        held = topic(project, f"Held {i}")
        _seeded(project, held, now, [(10, 20, 10), (3, 20, 10)])


def test_a_fall_the_list_calls_no_change_is_none_here(
    auth_client, observe_project, subject, monkeypatch
):
    """A fall that passes by itself (p 0.09) is one of fourteen topics'
    changes: the list and the topic's page call it none, so the page behind
    "Why it changed" says the same, and keeps both levels and the split."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    fell = [(10, 79, 21), (3, 90, 14)]
    _seeded(observe_project, subject, now, fell, lambda at: str(at.minute % 2))
    _beside(observe_project, now)
    assert _on_the_page(observe_project, subject, now, 7)["significant"] is False

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch)
    explanations.save(str(row.pk))
    row.refresh_from_db()

    change = result["change"]
    assert change["is_noise"] is True and change["onset"] is None
    assert [round(s["mean"], 1) for s in change["segments"]] == [26.6, 15.6]
    assert change["p"] == pytest.approx(0.089, abs=1e-3)
    assert change["among"]["topics"] == 14 and change["among"]["q"] > 0.5
    assert result["family"] == "noise" and result["cause_event_id"] is None
    assert result["verdict"]["headline"] == "Not a real change"
    assert result["verdict"]["sentence"].endswith(
        "went from 27% (79 sessions) to 16% (90 sessions). Set beside the changes "
        "of the 13 other topics tested with it, a gap this size is within what "
        "chance gives."
    )
    # Its odds by itself would read as a real change.
    assert result["odds"] is None
    assert result["decompose"]["split"]["delta"] == pytest.approx(-11.03, abs=0.01)
    assert row.truth_status == "unknown"
    # What changed does not count it as a number that moved.
    assert lookup.moved_numbers(observe_project, now) == 0


def test_the_same_fall_alone_is_a_change(
    auth_client, observe_project, subject, monkeypatch
):
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    _seeded(observe_project, subject, now, [(10, 79, 21), (3, 90, 14)])
    assert _on_the_page(observe_project, subject, now, 7)["significant"] is True

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch)

    assert result["change"]["onset"]["delta"] == pytest.approx(-11.03, abs=0.01)
    assert result["change"]["among"]["topics"] == 1
    assert result["family"] is None


@pytest.mark.parametrize(
    "topic_id, now, sessions, moved",
    [
        ("t", 112, 40, True),
        ("t", 111, 40, False),
        ("t", 200, 29, False),
        # Over every topic, from 8%.
        (None, 108, 40, True),
        (None, 107, 40, False),
    ],
)
def test_a_large_change_of_a_cost_is_explained_though_nothing_tests_it(
    topic_id, now, sessions, moved
):
    """The list and the topic's page call no change of a cost one, as none is
    tested. That is no finding that it held, which the page would say."""
    metric = {"type": topic_series.TYPE, "id": "cost_per_session", "lens": "want"}
    before, after = {"value": 100, "n": 40}, {"value": now, "n": sessions}
    found = topic_series.judged(None, {**metric, "topic_id": topic_id}, before, after)
    assert found == {"moved": moved, "p": None, "among": None}


def test_a_fall_saved_before_it_was_judged_among_the_topics_is_judged_again(
    auth_client, observe_project, subject, monkeypatch
):
    """An explanation that called the fall a change by itself: the next check
    reads it as the list does, once, and keeps what it measured."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    fell = [(10, 79, 21), (3, 90, 14)]
    _seeded(observe_project, subject, now, fell, lambda at: str(at.minute % 2))
    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    saved, _ = _explained(row, monkeypatch)
    explanations.save(str(row.pk))
    del saved["change"]["among"]
    rows = WhyExplanation._base_manager.filter(pk=row.pk)
    rows.update(result=saved)
    row.refresh_from_db()
    assert lookup.moved_numbers(observe_project, now) == 1
    _beside(observe_project, now)

    assert explanations.recheck(row) == "unknown"

    row.refresh_from_db()
    result = row.result
    assert (row.truth_status, result["family"]) == ("unknown", "noise")
    assert result["change"]["onset"] is None
    assert result["change"]["segments"] == saved["change"]["segments"]
    assert "within what chance gives" in result["verdict"]["sentence"]
    assert result["decompose"] == saved["decompose"]
    assert "change_journey" not in result
    assert lookup.moved_numbers(observe_project, now) == 0

    # Once: the next check does not ask again.
    judged = []
    monkeypatch.setattr(topic_series, "judged", lambda *args: judged.append(args) or {})
    assert explanations.recheck(row) == "unknown"
    assert judged == []


@pytest.mark.parametrize("beside", [True, False])
def test_the_look_up_is_told_once_a_saved_change_is_none(
    auth_client,
    observe_project,
    subject,
    monkeypatch,
    django_capture_on_commit_callbacks,
    beside,
):
    """An answer it keeps would go on naming a change that is none."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    _seeded(observe_project, subject, now, [(10, 79, 21), (3, 90, 14)])
    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    saved, _ = _explained(row, monkeypatch)
    explanations.save(str(row.pk))
    del saved["change"]["among"]
    WhyExplanation._base_manager.filter(pk=row.pk).update(result=saved)
    row.refresh_from_db()
    if beside:
        _beside(observe_project, now)
    told = []
    monkeypatch.setattr(lookup, "saved_changed", told.append)

    with django_capture_on_commit_callbacks(execute=True):
        assert explanations.judge_again(row, now) is beside

    assert told == ([observe_project.pk] if beside else [])


def test_a_real_fall_saved_before_keeps_what_it_said(
    auth_client, observe_project, subject, monkeypatch
):
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    _seeded(observe_project, subject, now, [(10, 80, 72), (3, 80, 24)])
    _beside(observe_project, now)
    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    saved, _ = _explained(row, monkeypatch)
    explanations.save(str(row.pk))
    assert saved["change"]["among"]["topics"] == 14
    del saved["change"]["among"]
    WhyExplanation._base_manager.filter(pk=row.pk).update(result=saved)
    row.refresh_from_db()

    assert explanations.judge_again(row, now) is False

    row.refresh_from_db()
    assert row.result["change"].pop("among")["q"] < 0.01
    assert row.result == saved


def test_a_steady_topic_still_names_a_change_inside_its_days(
    auth_client, observe_project, subject, monkeypatch
):
    """Nothing moved, so there is no day to look just before: the changes of
    the whole window are read, and a lane with one never reads unchanged."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = now - timedelta(days=14)
    _seeded(observe_project, subject, now, [(ago, 20, 10) for ago in range(14, 0, -1)])
    body = _request(observe_project, subject.pk)
    body.update(start=start.isoformat(), end=now.isoformat(), bucket="day")
    switch = lanes.event(
        "model",
        "new",
        now - timedelta(days=8),
        "old → new",
        "from span attribute model",
        "new",
        ramp=[{"t": now - timedelta(days=8), "share": 1.0}],
    )

    result, seen = _explained(_row(_start(auth_client, body)), monkeypatch, [switch])

    assert result["change"]["is_noise"] is True
    assert seen == [(start, now)]
    model = next(row for row in result["sources"] if row["source"] == "model")
    assert model["event_id"] == switch["id"]
    assert model["word"].startswith("old → new, ")


def test_days_of_a_few_sessions_make_no_normal_range(
    auth_client, observe_project, subject, monkeypatch
):
    """Ten even days, then two of one session each: the range is read from
    the ten, and the last of them is what is set against it."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    even = [(ago, 20, 11 if ago % 2 else 9) for ago in range(13, 3, -1)]
    _seeded(observe_project, subject, now, [*even, (3, 1, 0), (1, 1, 1)])
    body = _request(observe_project, subject.pk)
    body.update(
        start=(now - timedelta(days=14)).isoformat(), end=now.isoformat(), bucket="day"
    )

    result, _ = _explained(_row(_start(auth_client, body)), monkeypatch)

    band = result["change"]["normal_band"]
    assert 35 < band["lo"] < 45 and 55 < band["hi"] < 65
    day = now - timedelta(days=4)
    assert f"on {day:%b} {day.day} is inside" in result["verdict"]["sentence"]
    # The days themselves stay in the series, with how many sessions each had.
    assert [point["n"] for point in result["series"]["points"]][-2:] == [1, 1]


def test_a_topic_does_not_rise_in_days_of_one_session(
    auth_client, observe_project, subject, monkeypatch
):
    """Eleven days near 90%, then three with one resolved session each: the
    page answers that they are too few to tell, not why it rose to 100%, and
    still names a change of those days."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    steady = [(ago, 20, 17 if ago % 2 else 18) for ago in range(14, 3, -1)]
    _seeded(observe_project, subject, now, [*steady, (3, 1, 1), (2, 1, 1), (1, 1, 1)])
    body = _request(observe_project, subject.pk)
    body.update(
        start=(now - timedelta(days=14)).isoformat(), end=now.isoformat(), bucket="day"
    )
    switch = lanes.event(
        "model",
        "new",
        now - timedelta(days=2),
        "old → new",
        "from span attribute model",
        "new",
        ramp=[{"t": now - timedelta(days=2), "share": 1.0}],
    )

    result, _ = _explained(_row(_start(auth_client, body)), monkeypatch, [switch])

    assert result["change"]["onset"] is None and result["change"]["thin"] is True
    assert result["verdict"]["headline"] == "Too few to tell"
    assert result["verdict"]["sentence"] == (
        "The Refund status resolution rate reads differently only on days with a "
        "few readings each, too few to tell a change from chance."
    )
    assert result["family"] is None and result["odds"] is None
    model = next(row for row in result["sources"] if row["source"] == "model")
    assert model["event_id"] == switch["id"]


@pytest.mark.parametrize("compared", [True, False])
def test_a_topic_of_twelve_sessions_goes_by_the_topics_lists_floor(
    auth_client, observe_project, subject, monkeypatch, compared
):
    """One session a day, six resolved and then six not: a change of a
    project's own rate, and too few sessions for a topic's, whether its page
    sets the two weeks apart or the days are searched. The Topics list calls
    no change on them either."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    resolved = [(ago, 1, 1) for ago in range(13, 7, -1)]
    unresolved = [(ago, 1, 0) for ago in range(6, 0, -1)]
    _seeded(observe_project, subject, now, [*resolved, *unresolved])
    if compared:
        row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    else:
        body = _request(observe_project, subject.pk)
        body.update(
            start=(now - timedelta(days=14)).isoformat(),
            end=now.isoformat(),
            bucket="day",
        )
        row = _row(_start(auth_client, body))

    result, _ = _explained(row, monkeypatch)

    assert result["change"]["onset"] is None
    assert result["verdict"]["headline"] == "Too few to tell"
    assert _on_the_page(observe_project, subject, now, 7)["significant"] is False


def test_a_range_that_holds_nearly_any_rate_is_not_given(
    auth_client, observe_project, subject, monkeypatch
):
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    resolved = [4, 5, 2, 2, 1, 4, 2, 2, 4, 3]
    days = [(12 - i, 6, hits) for i, hits in enumerate(resolved)]
    _seeded(observe_project, subject, now, days)
    body = _request(observe_project, subject.pk)
    body.update(
        start=(now - timedelta(days=14)).isoformat(), end=now.isoformat(), bucket="day"
    )

    result, _ = _explained(_row(_start(auth_client, body)), monkeypatch)

    assert result["change"]["normal_band"]["method"] == "none"
    assert result["change"]["wide"] is True
    assert result["odds"] is None
    assert result["verdict"]["headline"] == "Not a real change"
    assert result["verdict"]["sentence"] == (
        "The Refund status resolution rate swings too widely from day to day to "
        "have a normal range, and no lasting change stands out."
    )


def test_a_topics_month_is_set_against_the_month_before(
    auth_client, observe_project, subject
):
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    row = _asked_across(auth_client, observe_project, subject, days=30, now=now)
    assert row.request["split_at"]
    # Only two stretches of a topic reach that far.
    body = _request(observe_project, subject.pk)
    longer = {
        **body,
        "start": (now - timedelta(days=60)).isoformat(),
        "end": now.isoformat(),
    }
    assert _start(auth_client, longer).status_code == 400


def test_a_day_is_set_against_the_same_day_last_week_not_the_week_between(
    auth_client, observe_project, subject, monkeypatch
):
    """Yesterday reads 60% and the same day last week 75%, as the page says.
    The days between averaged 58%: they are looked in for what changed, and
    are in neither level, nor in the split of the change."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    _seeded(observe_project, subject, now, [(7.5, 200, 150), (0.5, 200, 120)])
    for ago in range(2, 7):
        _seeded(observe_project, subject, now, [(ago, 40, 23)], lambda at: "between")
    body = {
        **_request(observe_project, subject.pk),
        "start": (now - timedelta(days=8)).isoformat(),
        "before_end": (now - timedelta(days=7)).isoformat(),
        "split_at": (now - timedelta(days=1)).isoformat(),
        "end": now.isoformat(),
        "bucket": "hour",
    }
    released = _arrival("new", now - timedelta(days=3))
    # The records of the two days fit one read, and with the days between not.
    monkeypatch.setattr(change_journey, "ROW_LIMIT", 400)

    row = _row(_start(auth_client, body))
    result, seen = _explained(row, monkeypatch, [released])

    before, after = result["change"]["segments"]
    assert (before["mean"], before["n"]) == (75.0, 200)
    assert (after["mean"], after["n"]) == (60.0, 200)
    assert before["start"] == row.request["window"]["start"]
    assert before["end"] < row.request["before_end"]
    shown = _on_the_page(observe_project, subject, now, 1)
    assert (shown["previous"], shown["value"]) == (0.75, 0.6)
    # What landed between can still be what set them apart.
    assert seen[0] == (now - timedelta(days=8), now)
    assert "new" in result["verdict"]["sentence"]
    # Only the two days are split: no session of the days between is read.
    metric = explanations._topic_metric(row, row.request["metric"])
    sides = explanations._compared_sides(row)
    read = topic_series._two_sides(observe_project, metric, *sides)
    assert read.count() == 400
    assert "between" not in json.dumps(result["decompose"])
    # Failure and recovery sets out the same two days, by their own records.
    explanations.save(str(row.pk))
    row.refresh_from_db()
    [step] = row.result["change_journey"]["transitions"]
    assert (step["before"]["n"], step["after"]["n"]) == (200, 200)
    assert before["start"] <= step["before"]["start"]
    assert step["before"]["end"] <= row.request["before_end"]
    assert step["quality"] == "no_versions"

    # The days compared end by the split, on a live topic only.
    for patch in (
        {"before_end": now.isoformat()},
        {"split_at": None, "before_end": body["before_end"]},
        {"metric": {"type": "system_metric", "id": "error_rate"}},
    ):
        wrong = {k: v for k, v in {**body, **patch}.items() if v is not None}
        response = _start(auth_client, wrong)
        assert response.status_code == 400, response.content
        assert "before_end" in response.content.decode()


def test_the_groups_of_a_day_question_are_of_the_two_days(
    auth_client, observe_project, subject, monkeypatch
):
    """The groups shown beside a day against the same day last week count the
    sessions of those two days, not of the days between them."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    for ago, n, name in ((7.5, 60, "old"), (4, 90, "between"), (0.5, 60, "new")):
        _seeded(
            observe_project, subject, now, [(ago, n, 30)], lambda at, name=name: name
        )
    body = {
        **_request(observe_project, subject.pk),
        "start": (now - timedelta(days=8)).isoformat(),
        "before_end": (now - timedelta(days=7)).isoformat(),
        "split_at": (now - timedelta(days=1)).isoformat(),
        "end": now.isoformat(),
        "bucket": "hour",
    }

    result, _ = _explained(_row(_start(auth_client, body)), monkeypatch)

    [models] = [row for row in result["topic_evidence"] if row["key"] == "model"]
    counts = {group["label"]: group["n"] for group in models["groups"]}
    assert counts == {"old": 60, "new": 60}


def _arrival(name, at):
    """A model new on the spans at ``at``."""
    ramp = [{"t": at, "share": 0.8}]
    origin = "from span attribute model"
    return lanes.event("model", name, at, name, origin, name, ramp=ramp)


def test_a_model_both_weeks_ran_is_not_the_drop_between_them(
    auth_client, observe_project, subject, monkeypatch
):
    """Four in five sessions ran the new model in both weeks, and it resolves
    fewer than the old one on every day. Five days ago it got worse still:
    the two weeks are set apart by that, not by the model coming in."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    for ago in range(1, 14):
        for i in range(50):
            new = i % 5 > 0
            usual, worse = (7, 3) if new else (10, 10)
            good = i % 10 < (worse if ago < 6 else usual)
            _seeded(
                observe_project,
                subject,
                now + timedelta(minutes=i),
                [(ago, 1, int(good))],
                lambda at, new=new: "new" if new else "old",
            )
    arrival = _arrival("new", now - timedelta(days=13, hours=2))

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch, [arrival])

    assert result["change"]["onset"]["direction"] == "down"
    compared = result["comparisons"][arrival["id"]]
    assert compared["effect"] < 0 and compared["p"] < 0.01
    assert compared["shares"] == pytest.approx({"before": 0.8, "after": 0.8})
    assert result["cause_event_id"] is None
    lane = next(row for row in result["sources"] if row["source"] == "model")
    assert lane["state"] == "not_it"
    assert lane["reason"] == "Ran in 80% of sessions in both periods"


def _release(name, at):
    """A release the spans first name at ``at``."""
    ramp = [{"t": at, "share": 0.5}]
    origin = agent_lane.FROM_SPANS
    return lanes.event("agent", name, at, name, origin, name, ramp=ramp)


def test_the_changes_the_later_month_ran_most_more_of_are_compared(
    auth_client, observe_project, subject, monkeypatch
):
    """Five small releases landed about where the two months meet, and the
    model that brought the number down ten days before the end. The model is
    compared, and the answer says how many changes were not."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    old, new = (lambda at: "old"), (lambda at: "new")
    for ago in (55, 45, 35, 25, 15):
        _seeded(observe_project, subject, now, [(ago, 40, 36)], old, "base")
    small = [
        _release(f"r{i}", now - timedelta(days=ago, hours=1))
        for i, ago in enumerate((32, 31, 29, 28, 27))
    ]
    for release in small:
        ago = (now - release["at"]).days
        for name, sessions in (("base", 6), (release["label"], 4)):
            _seeded(
                observe_project,
                subject,
                now,
                [(ago, sessions, sessions - 1)],
                old,
                name,
            )
    for ago in range(3, 10):
        _seeded(observe_project, subject, now, [(ago, 10, 9)], old, "base")
        _seeded(observe_project, subject, now, [(ago, 30, 6)], new, "base")
    switch = _arrival("new", now - timedelta(days=10))

    row = _asked_across(auth_client, observe_project, subject, days=30, now=now)
    result, _ = _explained(row, monkeypatch, [*small, switch])

    assert result["cause_event_id"] == switch["id"]
    assert len(result["comparisons"]) == explanations.MAX_ACROSS
    skipped = result["compare_skipped"]
    assert list(skipped.values()) == [explanations.LEFT_OUT]
    assert set(skipped) < {release["id"] for release in small}
    same_days = next(c for c in result["checks"] if c["id"] == "same_days")
    assert same_days["text"].endswith(" 1 more change was not compared.")


@pytest.fixture
def prompts(organization, user, workspace):
    """``prompts(template, version, at)``: that version as the prompt lane
    reads it, new at ``at``."""
    templates = {}

    def version(name, number, at):
        if name not in templates:
            templates[name] = PromptTemplate.objects.create(
                name=name,
                organization=organization,
                workspace=workspace,
                created_by=user,
            )
        made = PromptVersion.objects.create(
            original_template=templates[name], template_version=number
        )
        ref = str(made.id)
        label = f"Prompt {number}"
        event = lanes.event("prompt", ref, at, label, "from Prompts", ref)
        return {**event, "prompt_label": f"{name} {number}"}

    return version


def test_a_late_switch_is_compared_beside_what_came_early_and_stayed(
    auth_client, observe_project, subject, prompts, monkeypatch
):
    """A release and a version of each of two prompts came in on the second
    day of the later month and stayed, so it ran far more of them than the
    month before. The model switched ten days before the end, which is a third
    of the month, brought the number down that day."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    came, switched = now - timedelta(days=28, hours=12), now - timedelta(days=9.5)
    for ago in range(59, 0, -1):
        for part in (0, 12):
            at = now - timedelta(days=ago, hours=-part)
            fresh = at >= came
            model, good = ("new", 5) if at >= switched else ("old", 9)
            versions = ("v2", "v7") if fresh else ("v1", "v6")
            for i, version in enumerate(versions):
                _seeded(
                    observe_project,
                    subject,
                    at + timedelta(minutes=10 * i),
                    [(0, 10, good)],
                    lambda at, model=model: model,
                    "2.1" if fresh else "2.0",
                    version,
                )
    early = [
        _release("2.1", came),
        prompts("Support", "v2", came + timedelta(hours=1)),
        prompts("Billing", "v7", came + timedelta(hours=2)),
    ]
    switch = _arrival("new", switched)

    row = _asked_across(auth_client, observe_project, subject, days=30, now=now)
    result, _ = _explained(row, monkeypatch, [*early, switch])

    assert switch["id"] in result["comparisons"]
    shares = result["comparisons"][switch["id"]]["shares"]
    assert shares["before"] == 0.0 and shares["after"] == pytest.approx(1 / 3, abs=0.02)
    assert result["cause_event_id"] == switch["id"]
    assert result["verdict"]["sentence"].startswith("new caused all of the drop")
    assert "not compared" not in json.dumps(result["checks"])


def test_a_late_switch_is_compared_beside_versions_that_were_replaced(
    auth_client, observe_project, subject, prompts, monkeypatch
):
    """A release and a prompt version ship together at the start of each week,
    each pair taking the place of the last. The model switched three days
    before the end is what broke the number."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    first, second = (now - timedelta(days=ago, hours=-10) for ago in (14, 7))
    switched = now - timedelta(days=3, hours=-12)
    for ago in range(14, 0, -1):
        for part in (0, 12):
            at = now - timedelta(days=ago, hours=-part)
            week = (at >= first) + (at >= second)
            model, good = ("new", 10) if at >= switched else ("old", 18)
            _seeded(
                observe_project,
                subject,
                at,
                [(0, 20, good)],
                lambda at, model=model: model,
                ("Agent 1.7", "Agent 1.8", "Agent 1.9")[week],
                ("v4", "v5", "v6")[week],
            )
    pairs = [
        change
        for at, release, version in (
            (first, "Agent 1.8", "v5"),
            (second, "Agent 1.9", "v6"),
        )
        for change in (_release(release, at), prompts("Support", version, at))
    ]
    switch = _arrival("new", switched)

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch, [*pairs, switch])

    assert switch["id"] in result["comparisons"]
    assert result["cause_event_id"] == switch["id"]
    assert result["verdict"]["sentence"].startswith("new caused all of the drop")


@pytest.mark.parametrize(
    ("days", "shipped", "switched", "moved"),
    [
        # Shipped once at the start of the later month, the switch 4.5 days
        # before its end: a seventh of the month.
        (30, [28.5], 4.5, 4),
        # Shipped at the start of each week, and two in four sessions moved to
        # the new model 2.5 days before the end.
        (7, [13.5, 6.5], 2.5, 2),
    ],
    ids=["month", "week"],
)
def test_a_late_switch_is_compared_however_many_came_early_and_stayed(
    auth_client,
    observe_project,
    subject,
    prompts,
    monkeypatch,
    days,
    shipped,
    switched,
    moved,
):
    """A release and a version of each of five prompts came in early and hold
    more of the later stretch than the model that broke the number near its
    end, so more changes than are compared differ more than it does."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    ships = [now - timedelta(days=ago) for ago in shipped]
    switch_at = now - timedelta(days=switched)
    templates = ("a", "b", "c", "d", "e")
    for half in range(4 * days, 0, -1):
        at = now - timedelta(hours=12 * half)
        version = sum(at >= ship for ship in ships)
        new = moved if at >= switch_at else 0
        for i, name in enumerate(templates):
            # Nine in ten of the old model's sessions resolve, three of the new.
            for model, sessions, rate in (("old", 4 - new, 9), ("new", new, 3)):
                good = rate * 5 * sessions // 10
                resolved = good * (i + 1) // 5 - good * i // 5
                _seeded(
                    observe_project,
                    subject,
                    at + timedelta(minutes=5 * i),
                    [(0, sessions, resolved)],
                    lambda at, model=model: model,
                    f"1.{version}",
                    f"{name}{version}",
                )
    early = [
        change
        for number, ship in enumerate(ships, start=1)
        for change in (
            _release(f"1.{number}", ship),
            *(prompts(name, f"{name}{number}", ship) for name in templates),
        )
    ]
    switch = _arrival("new", switch_at)

    row = _asked_across(auth_client, observe_project, subject, days=days, now=now)
    result, _ = _explained(row, monkeypatch, [*early, switch])

    assert switch["id"] in result["comparisons"]
    assert len(result["comparisons"]) == explanations.MAX_ACROSS < len(early)
    # Five others at least differ more: it is there for when it landed.
    ran = {**result["not_compared"]}
    ran |= {key: read["shares"] for key, read in result["comparisons"].items()}
    differs = {key: abs(read["after"] - read["before"]) for key, read in ran.items()}
    assert sum(gap > differs[switch["id"]] for gap in differs.values()) > 5
    assert result["cause_event_id"] == switch["id"]


def test_what_landed_where_the_number_broke_keeps_its_place(
    auth_client, observe_project, subject, monkeypatch
):
    """However many changes the later month ran far more of, one that landed
    just before the number broke, or that day, is compared: first, and at most
    as many as for any other question. A release none of the topic's sessions
    ran is not, wherever it landed."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    broke = now - timedelta(days=10)
    row = _asked_across(auth_client, observe_project, subject, days=30, now=now)
    stayed = [_release(f"s{i}", now - timedelta(days=29, hours=-i)) for i in range(6)]
    late = [
        _arrival("same-day", broke + timedelta(hours=20)),
        _release("day-before", broke - timedelta(hours=9)),
        _release("two-days-before", broke - timedelta(days=2)),
        _release("three-days-before", broke - timedelta(days=3)),
        _release("day-after", broke + timedelta(days=1)),
    ]
    elsewhere = _release("another service", broke - timedelta(hours=1))
    ran = {event["id"]: {"before": 0.0, "after": 0.95} for event in stayed}
    ran |= {event["id"]: {"before": 0.0, "after": 0.33} for event in late}
    ran[elsewhere["id"]] = {"before": 0.0, "after": 0.0}
    monkeypatch.setattr(explanations, "_stretch_shares", lambda *args: ran)

    def picked(at):
        monkeypatch.setattr(explanations, "_broke_at", lambda explanation: at)
        split = now - timedelta(days=30)
        found = [*stayed, *late, elsewhere]
        picks, left, _ = explanations._topic_picks(row, {}, found, split, "day")
        assert len(picks) + len(left) == len(found)
        return [event["label"] for event in picks]

    assert set(picked(broke)[:3]) == {"same-day", "day-before", "two-days-before"}
    assert set(picked(broke)[3:]) < {event["label"] for event in stayed}
    assert len(picked(broke)) == explanations.MAX_ACROSS
    # With no day it broke on, those that differ the most.
    assert set(picked(None)) < {event["label"] for event in stayed}


def test_an_agent_that_ships_every_day_is_compared_where_the_number_broke(
    auth_client, observe_project, subject, monkeypatch
):
    """A release a day, each run by as many sessions as the next: the ones
    compared are those around the day the number fell, four days ago, not
    those around the day the later week starts."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    releases = _shipped_daily(
        observe_project, subject, now, bad=("r4", "r3", "r2", "r1")
    )

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch, list(releases.values()))

    broke = releases["r4"]
    read = result["comparisons"][broke["id"]]
    assert read["effect"] < 0 and read["p"] < 0.01
    assert len(result["comparisons"]) == explanations.MAX_ACROSS
    assert "9 more changes were not compared." in json.dumps(result["checks"])
    # r4 ran one day of the seven. Each release since kept what it broke, so
    # the whole drop is its own and not a seventh of the days.
    assert read["shares"]["after"] == pytest.approx(1 / 7)
    assert read["shares"]["lasted"] == pytest.approx({"before": 0.0, "after": 0.5})
    assert result["cause_event_id"] == broke["id"]
    assert result["waterfall"][1]["d"] == pytest.approx(-27.5)
    assert result["verdict"]["headline"] == "r4 · 27.5 of 27.5 points"
    assert result["verdict"]["sentence"].endswith(
        " r3 and 2 more came after it and kept what it changed."
    )


def _shipped_daily(project, subject, now, *, bad) -> dict:
    """A release a day for two weeks, ``{name: release}``: each day starts on
    the last one and goes on on its own, and the ``bad`` ones resolve 30% of
    their sessions instead of 85%."""
    releases = {}
    for ago in range(14, 0, -1):
        for name, hours in ((f"r{ago + 1}", 1), (f"r{ago}", 12)):
            _seeded(
                project,
                subject,
                now + timedelta(hours=hours),
                [(ago, 20, 6 if name in bad else 17)],
                release=name,
            )
        releases[f"r{ago}"] = _release(f"r{ago}", now - timedelta(days=ago, hours=-12))
    return releases


def test_a_release_that_was_put_right_holds_only_the_days_until_then(
    auth_client, observe_project, subject, monkeypatch
):
    """r4 broke the number, r3 went out on top of it and r2 put it right: the
    drop is r4's, with the sessions of r4 and r3 and of none after them."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    releases = _shipped_daily(observe_project, subject, now, bad=("r4", "r3"))

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch, list(releases.values()))

    shares = result["comparisons"][releases["r4"]["id"]]["shares"]
    assert shares["lasted"] == pytest.approx({"before": 0.0, "after": 2 / 7})
    assert shares["kept"] == [releases["r3"]["id"]]
    assert result["cause_event_id"] == releases["r4"]["id"]
    assert result["waterfall"][1]["d"] == pytest.approx(-55 * 2 / 7)


def test_a_new_version_as_good_as_the_last_is_not_its_going(
    auth_client, observe_project, subject, monkeypatch
):
    """r13 did better than what ran before it and each release since is as
    good. The model that came in four days ago brought the number down: r13
    did not run less, as what it did is in every session since."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    releases = {}
    for ago in range(14, 0, -1):
        for name, hours in ((f"r{ago + 1}", 1), (f"r{ago}", 12)):
            for model, minutes in (("old", 0), ("new", 60)):
                if ago > 4 and model == "new":
                    continue
                good = 5 if int(name[1:]) > 13 else 17
                _seeded(
                    observe_project,
                    subject,
                    now + timedelta(hours=hours, minutes=minutes),
                    [(ago, 20, good if model == "old" else good - 12)],
                    lambda at, model=model: model,
                    release=name,
                )
        releases[f"r{ago}"] = _release(f"r{ago}", now - timedelta(days=ago, hours=-12))
    switch = _arrival("new", now - timedelta(days=4, hours=-2))

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch, [*releases.values(), switch])

    assert result["cause_event_id"] == switch["id"]
    compared = {key: read["shares"] for key, read in result["comparisons"].items()}
    better = {**result["not_compared"], **compared}[releases["r13"]["id"]]
    assert better["after"] == 0.0 < better["before"]
    assert better["lasted"] == pytest.approx({"before": 220 / 280, "after": 1.0})


def _beside_an_old_release(project, subject, now, *, hours, v3, bad_model=False):
    """v1 on a fifth of the sessions throughout, resolving 60%, and on the
    rest v2 from the second day (90%) until v3 took its place ``hours`` into
    the later week. ``v3`` is how many of 20 it resolves; with ``bad_model``
    half of the last four days' sessions ran a model that resolves half as
    many. Returns the two releases."""
    switch = now - timedelta(days=7) + timedelta(hours=hours)
    good = {"v1": 12, "v2": 18, "v3": v3}
    for ago in range(14, 0, -1):
        for part in (0, 12):
            at = now - timedelta(days=ago) + timedelta(hours=part)
            main = "v2" if at < switch else "v3"
            names = ["v1", *[main if ago < 14 else "v1"] * 4]
            for i, name in enumerate(names):
                for model in ("old", "new"):
                    bad = bad_model and ago <= 4 and model == "new"
                    resolved = good[name] // 2
                    _seeded(
                        project,
                        subject,
                        at + timedelta(minutes=12 * i),
                        [(0, 10, resolved // 2 if bad else resolved)],
                        lambda at, bad=bad: "bad" if bad else "usual",
                        release=name,
                    )
    return _release("v2", now - timedelta(days=13)), _release("v3", switch)


@pytest.mark.parametrize("hours", [0, 12])
def test_a_better_release_replaced_by_one_like_the_old_explains_the_drop(
    auth_client, observe_project, subject, monkeypatch, hours
):
    """v3 is as good as v1, which runs beside it, so v3 shows no gap whether
    or not a day has both it and v2: the drop is that v2 went."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    v2, v3 = _beside_an_old_release(observe_project, subject, now, hours=hours, v3=12)

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch, [v2, v3])

    assert result["comparisons"][v2["id"]]["effect"] == pytest.approx(30.0)
    assert result["comparisons"][v3["id"]]["effect"] > -5
    assert result["cause_event_id"] == v2["id"]
    assert result["waterfall"][1]["label"] == "v2 ran less"
    change = result["change"]["onset"]["delta"]
    assert result["waterfall"][1]["d"] == pytest.approx(change, abs=0.1)
    assert ", as v3 took its place)" in result["verdict"]["sentence"]


@pytest.mark.parametrize("hours", [0, 12])
def test_a_better_release_replaced_by_one_as_good_is_not_the_drop(
    auth_client, observe_project, subject, monkeypatch, hours
):
    """v3 is as good as the v2 it replaced, and a model that came in four days
    ago is what brought the number down: v2's sessions lost nothing."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    v2, v3 = _beside_an_old_release(
        observe_project, subject, now, hours=hours, v3=18, bad_model=True
    )
    switch = _arrival("bad", now - timedelta(days=4))

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch, [v2, v3, switch])

    assert result["comparisons"][v2["id"]]["shares"]["kept"] == [v3["id"]]
    assert result["cause_event_id"] == switch["id"]
    assert [step["label"] for step in result["waterfall"][1:-1]] == [
        "bad",
        "Not explained",
    ]
    lane = next(row for row in result["sources"] if row["source"] == "agent")
    assert lane["state"] == "not_it"


def test_a_better_model_that_gave_way_little_by_little_is_not_the_drop(
    auth_client, observe_project, subject, monkeypatch
):
    """A better model gave its sessions over four days to one as good, so no
    lane says one took the other's place, beside an old one that kept its
    own. A release that came in four days ago brought the number down, and it
    is not that the better model ran less."""
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    for ago in range(14, 0, -1):
        moved = min(max(8 - ago, 0), 4)
        for model, sessions in (
            ("old", 20),
            ("better" if ago < 14 else "old", 40 - 10 * moved),
            ("equal", 10 * moved),
        ):
            for bad in (False, True):
                rate = 0.5 if model == "old" else 0.9
                rate -= 0.4 if bad and ago <= 4 else 0.0
                _seeded(
                    observe_project,
                    subject,
                    now + timedelta(hours=6 * bad),
                    [(ago, sessions, round(rate * sessions))],
                    lambda at, model=model: model,
                    "1.1" if bad and ago <= 4 else "1.0",
                )
    better = _arrival("better", now - timedelta(days=13))
    equal = _arrival("equal", now - timedelta(days=7))
    broke = _release("1.1", now - timedelta(days=4, hours=-6))

    row = _asked_across(auth_client, observe_project, subject, days=7, now=now)
    result, _ = _explained(row, monkeypatch, [better, equal, broke])

    shares = result["comparisons"][better["id"]]["shares"]
    assert shares["lasted"]["after"] == shares["after"] < shares["before"]
    assert shares["at_most"]["after"] == pytest.approx(2 / 3)
    assert result["cause_event_id"] == broke["id"]
    assert "ran less" not in result["verdict"]["sentence"]


def test_an_eval_version_that_scored_both_weeks_is_not_their_difference(
    auth_client, observe_project, subject, eval_template, monkeypatch
):
    """An eval's pass rate against the week before: a version from the first
    morning of the earlier week scored both, one from the day the later week
    starts scored that one alone."""
    eval_template.config = {"output": "Pass/Fail"}
    eval_template.save(update_fields=["config"])
    check = CustomEvalConfig.objects.create(
        name="Tone", project=observe_project, eval_template=eval_template
    )
    now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    earlier = [(ago, 20, 16) for ago in (13.6, 12, 11, 10, 9, 8)]
    _seeded(observe_project, subject, now, [*earlier, (6, 40, 14), (3, 40, 14)])
    facts = TopicSessionFact.no_workspace_objects.filter(project=observe_project)
    for outcome, passed in (("resolved", True), ("unresolved", False)):
        facts.filter(outcome=outcome).update(evals={str(check.pk): {"passed": passed}})
    body = {
        **_request(observe_project, subject.pk),
        "start": (now - timedelta(days=14)).isoformat(),
        "end": now.isoformat(),
        "split_at": (now - timedelta(days=7)).isoformat(),
    }

    def asked(landed):
        version = lanes.event("eval", "tone", landed, "Tone v4", "from Evals")
        version["diff"] = {"config_id": str(check.pk), "version": 4}
        row = _row(_start(auth_client, _with_measure(body, f"eval:{check.pk}")))
        result, _ = _explained(row, monkeypatch, [version])
        WhyExplanation.no_workspace_objects.filter(pk=row.pk).delete()
        lane = next(row for row in result["sources"] if row["source"] == "eval")
        return result["verdict"]["kind"], lane

    kind, lane = asked(now - timedelta(days=13, hours=15))
    assert (kind, lane["state"]) == ("unknown", "not_it")
    assert lane["reason"] == "Scored 94% of sessions before and 100% after"
    kind, lane = asked(now - timedelta(days=6, hours=20))
    assert (kind, lane["state"]) == ("eval_changed", "cause")


def test_a_month_against_the_one_before_finds_a_switch_ten_days_ago(
    auth_client, observe_project, subject, monkeypatch
):
    """All 60 days are read for changes, in parts, by the lanes themselves:
    a model that came in ten days before their end is found, and is what the
    drop is put to."""
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    switched = now - timedelta(days=10)
    for days_ago in (50, 40, 25, 15):
        _seeded(observe_project, subject, now, [(days_ago, 40, 36)], lambda at: "old")
    # Side by side for a week, most sessions on the new one.
    for days_ago in range(3, 10):
        _seeded(observe_project, subject, now, [(days_ago, 10, 9)], lambda at: "old")
        _seeded(observe_project, subject, now, [(days_ago, 30, 6)], lambda at: "new")

    def rows(_query, params):
        first, last = params["start"], params["end"]
        hours = [first + timedelta(hours=h) for h in range(24 * 60)]
        at = switched.replace(tzinfo=None)
        return [
            {"hour": hour, "model": name, "provider": "", "n": 5}
            for hour in hours
            if hour < last
            for name in ("old", *(("new",) if hour >= at else ()))
        ]

    monkeypatch.setattr(events, "COLLECTORS", {"model": events.model.collect})
    monkeypatch.setattr(events, "clickhouse_rows", rows)
    row = _asked_across(auth_client, observe_project, subject, days=30, now=now)
    result = _decided(row)

    kept = result["events_window"]
    assert kept == {"start": row.request["window"]["start"], "end": now.isoformat()}
    found = {event["ref"]: event for event in result["events"]}
    assert found["new"]["at"] == switched.isoformat()
    assert result["cause_event_id"] == found["new"]["id"]


def test_a_viewer_cannot_ask_a_topic_again(
    organization, workspace, observe_project, subject
):
    person = _member(organization, workspace, **VIEWER)
    viewer = _session(person, organization, workspace)
    source = _saved(observe_project, {"scope": {"topic_filters": _session_filter()}})
    body = {**_request(observe_project, subject.pk), "filters_from": str(source.pk)}
    refused = _start(viewer, body)
    assert refused.status_code == 403, refused.content
    assert WRITE_REFUSED in str(refused.data)
    assert _count(observe_project) == 1
