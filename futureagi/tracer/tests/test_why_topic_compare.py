"""A topic's measure compared with and without a change over the topic's own
sessions: the prompt version and the model each session ran split the topic
on the same days, sessions that recorded neither count only in the whole,
other topics are never read, the other lane is gridded and balanced on, a
percentile is not compared, and a topic explanation whose drop follows a
prompt version names that version as its cause."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicSessionFact
from tracer.models.why import WhyExplanation
from tracer.services.trajectdb.errors import TrajectDbConnectionError
from tracer.services.why import (
    change_points,
    events,
    explanations,
    lanes,
    topic_compare,
    topic_series,
)

pytestmark = pytest.mark.django_db

DAY = datetime(2026, 11, 1, tzinfo=UTC)
DAYS = 14
# The prompt version lands two hours before the seventh day.
ONSET = DAY + timedelta(days=7)
LANDED = ONSET - timedelta(hours=2)
END = DAY + timedelta(days=DAYS)
PER_DAY = 40
# The fact attributes a session keeps its linked version and template under.
LINKED, TEMPLATE = topic_compare.PROMPT_VERSION_ID, topic_compare.PROMPT_TEMPLATE


def _fact(project, topic, at, outcome, attrs, cost=0.01):
    unit_id = str(uuid4())
    fact = TopicSessionFact.no_workspace_objects.create(
        project=project,
        unit_id=unit_id,
        started_at=at,
        outcome=outcome,
        attrs=attrs,
        metrics={"cost_usd": cost},
    )
    TopicAssignment.no_workspace_objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=unit_id,
        started_at=at,
        topic=topic,
    )


@pytest.fixture
def story(observe_project, organization, user, workspace):
    """A topic whose resolution rate drops from about 91% to about 61% on
    the day prompt v2 reaches three in four of its sessions: on the same
    days v2 resolves half of them and v1 nine in ten or all, and both models
    resolve alike. Another topic and a session with no version are there
    too."""
    project = observe_project
    TopicConfig.no_workspace_objects.create(
        project=project, status="live", enabled=True
    )
    refunds, other = (
        Topic.no_workspace_objects.create(project=project, lens="want", name=name)
        for name in ("Refunds", "Charges")
    )
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=workspace, created_by=user
    )
    old, new = (
        PromptVersion.objects.create(original_template=template, template_version=v)
        for v in ("v1", "v2")
    )
    for day in range(DAYS):
        for i in range(PER_DAY):
            at = DAY + timedelta(days=day, minutes=10 + i)
            on_new = day >= 7 and i < 30
            if on_new:
                resolved = i % 2 == 0
            elif day >= 7:
                resolved = i != 39 or day % 2 == 1
            else:
                resolved = i % 10 != 0 or (day % 2 == 1 and i == 0)
            attrs = {
                "prompt_version": "v2" if on_new else "v1",
                "model": "gpt-5.1-mini" if i % 4 < 2 else "claude-haiku-5-5",
                # Email sessions carry the drop; the language does not.
                "channel": "web" if i % 2 == 0 else "email",
                "language": "en" if i % 3 else "es",
                "session_id": f"s-{day}-{i}",
            }
            outcome = "resolved" if resolved else "unresolved"
            _fact(project, refunds, at, outcome, attrs, cost=0.02 if on_new else 0.01)
        # Another topic's sessions on v2 all fail; none is read.
        later = DAY + timedelta(days=day)
        _fact(project, other, later, "unresolved", {"prompt_version": "v2"})
    # A session with no prompt version: in the whole, in neither group.
    _fact(project, refunds, ONSET + timedelta(hours=3), "resolved", {})
    metric = topic_series.resolve(
        project,
        {
            "type": topic_series.TYPE,
            "id": "resolution_rate",
            "topic_id": str(refunds.pk),
            "lens": "want",
        },
    )
    return {"project": project, "metric": metric, "old": old, "new": new}


def _prompt_event(version):
    """The version as the prompt lane reads it live when no sampled span
    named it: saved in Prompts, with no ramp on the spans."""
    return lanes.event(
        "prompt",
        str(version.id),
        LANDED,
        "Support v2",
        "from Prompts",
        str(version.id),
    )


def _model_event():
    return lanes.event(
        "model",
        "anthropic/claude-haiku-5-5",
        LANDED,
        "anthropic/claude-haiku-5-5",
        "from span model and provider",
        "anthropic/claude-haiku-5-5",
        ramp=[{"t": LANDED, "share": 0.5}],
    )


def test_a_prompt_version_splits_the_topics_sessions_on_the_same_days(story):
    found = topic_compare.compare_change(
        story["project"],
        story["metric"],
        DAY,
        END,
        _prompt_event(story["new"]),
        [str(story["old"].id)],
    )
    with_it, without = found["with"], found["without"]
    # Days 7 to 13 are the only days both versions ran.
    assert found["days"] == 7
    assert with_it["n"] == 7 * 30 and with_it["value"] == pytest.approx(50.0, abs=0.5)
    assert without["n"] == 7 * 10 and without["value"] == pytest.approx(95.7, abs=0.1)
    assert found["effect"] == pytest.approx(with_it["value"] - without["value"], abs=1)
    assert found["p"] < 0.0001
    assert with_it["ci"] > 0 and without["ci"] > 0
    # The session with no version counts in the whole, not in either group.
    assert found["share"] == pytest.approx(210 / 281)
    assert found["unit"] == "%"
    assert [point["n"] for point in with_it["daily"]] == [30] * 7
    # The without side's days, which a tool change is read against.
    assert [point["value"] for point in without["series"]] == [
        point["value"] for point in without["daily"]
    ]


def test_the_other_lane_is_gridded_and_balanced_on(story):
    found = topic_compare.compare_change(
        story["project"],
        story["metric"],
        DAY,
        END,
        _prompt_event(story["new"]),
        [str(story["old"].id)],
    )
    grid = found["interaction_grid"]
    assert grid["by"] == "model"
    assert {column["level"] for column in grid["columns"]} == {
        "gpt-5.1-mini",
        "claude-haiku-5-5",
    }
    for column in grid["columns"]:
        assert column["with"]["value"] < column["without"]["value"]
    names = [row["name"] for row in found["balance"]["dimension"]]
    assert names == ["day", "model"]


def test_other_numbers_of_the_same_groups_are_read_on_the_same_days(story):
    found = topic_compare.compare_change(
        story["project"],
        story["metric"],
        DAY,
        END,
        _prompt_event(story["new"]),
        [str(story["old"].id)],
    )
    moved = {row["metric"]: row for row in found["also_moved"]}
    assert set(moved) == {
        "escalation_rate",
        "ended_badly",
        "error_share",
        "cost_per_session",
    }
    assert moved["cost_per_session"]["with"] == pytest.approx(0.02)
    assert moved["cost_per_session"]["without"] == pytest.approx(0.01)
    assert moved["cost_per_session"]["unit"] == "USD"
    assert moved["ended_badly"]["with"] == pytest.approx(50.0, abs=0.5)


def test_a_model_both_groups_resolve_alike_on_is_not_separated(story):
    found = topic_compare.compare_change(
        story["project"],
        story["metric"],
        DAY,
        END,
        _model_event(),
        [],
    )
    # The session keeps the model without its provider.
    assert found["with"]["n"] > 0 and found["without"]["n"] > 0
    assert found["p"] > 0.05
    assert found["interaction_grid"]["by"] == "prompt"


def test_a_version_the_project_does_not_have_is_not_compared(story):
    event = _prompt_event(story["new"])
    event["ref"] = "not-a-version"
    project, metric = story["project"], story["metric"]
    found = topic_compare.compare_change(project, metric, DAY, END, event, [])
    assert found is None


def test_a_version_name_another_template_shares_is_matched_by_its_id_only(
    story, organization, workspace, user
):
    project, old, new = story["project"], story["old"], story["new"]
    peers = [str(old.id)]
    sep = topic_compare.TEMPLATE_SEP
    # One template has these names: a session that kept only the name is
    # still told apart.
    assert topic_compare.prompt_values(project, str(new.id), peers) == (
        {str(new.id), "v2", f"Support{sep}v2"},
        {str(old.id), "v1", f"Support{sep}v1"},
    )
    billing = PromptTemplate.objects.create(
        name="Billing", organization=organization, workspace=workspace, created_by=user
    )
    PromptVersion.objects.create(original_template=billing, template_version="v2")
    # The shared name alone no longer tells; with its template's name it does.
    assert topic_compare.prompt_values(project, str(new.id), peers) == (
        {str(new.id), f"Support{sep}v2"},
        {str(old.id), "v1", f"Support{sep}v1"},
    )

    # Support's sessions keep the version they linked, as facts built now do.
    ids = {"v1": str(old.id), "v2": str(new.id)}
    for fact in TopicSessionFact.no_workspace_objects.filter(project=project):
        version = fact.attrs.get("prompt_version")
        if version in ids:
            fact.attrs = {**fact.attrs, LINKED: ids[version]}
            fact.save(update_fields=["attrs"])
    # Billing's v2 sessions linked their version too, on the same days: every
    # one failed and cost more.
    billing_v2 = {
        "prompt_version": "v2",
        LINKED: str(PromptVersion.objects.get(original_template=billing).id),
        "model": "gpt-5.1-mini",
    }
    refunds, charges = (
        Topic.no_workspace_objects.get(project=project, name=name)
        for name in ("Refunds", "Charges")
    )
    for day in range(7, DAYS):
        for i in range(30):
            at = DAY + timedelta(days=day, minutes=10 + i)
            _fact(project, refunds, at, "unresolved", billing_v2, cost=0.5)
    # Charges: its 14 linked Support v2 sessions failed; 20 more resolved, 30
    # on v1 resolved, and 30 of Billing's v2 failed.
    at = ONSET + timedelta(hours=1)
    support_v1 = {"prompt_version": "v1", LINKED: ids["v1"]}
    support_v2 = {"prompt_version": "v2", LINKED: ids["v2"]}
    for attrs, outcome, n in (
        (support_v2, "resolved", 20),
        (support_v1, "resolved", 30),
        (billing_v2, "unresolved", 30),
    ):
        for _ in range(n):
            _fact(project, charges, at, outcome, attrs)

    found = topic_compare.compare_change(
        project, story["metric"], DAY, END, _prompt_event(new), peers
    )
    # Only Support's sessions are on either side, as before Billing's came.
    with_it, without = found["with"], found["without"]
    assert with_it["n"] == 7 * 30 and with_it["value"] == pytest.approx(50.0, abs=0.5)
    assert without["n"] == 7 * 10
    moved = {row["metric"]: row for row in found["also_moved"]}
    assert moved["cost_per_session"]["with"] == pytest.approx(0.02)
    assert moved["ended_badly"]["with"] == pytest.approx(50.0, abs=0.5)
    (row,) = found["elsewhere"]
    assert row["topic_id"] == str(charges.pk)
    assert (row["n_with"], row["n"]) == (14 + 20, 14 + 20 + 30)
    assert row["with"] == pytest.approx(100.0 * 20 / 34, abs=0.01)
    assert row["without"] == pytest.approx(100.0)


def test_a_name_only_hidden_templates_share_still_matches_by_name(
    story, organization, workspace, user
):
    project, old, new = story["project"], story["old"], story["new"]
    next_door = Workspace.objects.create(
        name="Next door", organization=organization, created_by=user
    )
    deleted = PromptTemplate.objects.create(
        name="Old billing",
        organization=organization,
        workspace=workspace,
        created_by=user,
        deleted=True,
    )
    hidden = PromptTemplate.objects.create(
        name="Billing", organization=organization, workspace=next_door, created_by=user
    )
    unseen = [
        PromptVersion.objects.create(original_template=template, template_version=v)
        for template in (deleted, hidden)
        for v in ("v2", "v9")
    ]
    # A deleted template, or one the project's workspace does not see, does
    # not make the name shared.
    sep = topic_compare.TEMPLATE_SEP
    assert topic_compare.prompt_values(project, str(new.id), [str(old.id)]) == (
        {str(new.id), "v2", f"Support{sep}v2"},
        {str(old.id), "v1", f"Support{sep}v1"},
    )
    # Their own versions match only by id, even a name no visible template
    # has ("v9"): the project cannot tell the name is theirs.
    for version in unseen:
        assert topic_compare.prompt_values(project, str(version.id), []) == (
            {str(version.id)},
            set(),
        )


@pytest.mark.parametrize("kept", ["link", "name", "template"])
def test_a_version_name_another_template_shares_never_raises_the_stretch_share(
    story, organization, workspace, user, kept
):
    project, metric, old, new = (
        story["project"],
        story["metric"],
        story["old"],
        story["new"],
    )
    ids = {"v1": str(old.id), "v2": str(new.id)}
    for fact in TopicSessionFact.no_workspace_objects.filter(project=project):
        version = fact.attrs.get("prompt_version")
        if version in ids:
            fact.attrs = {**fact.attrs, LINKED: ids[version]}
            fact.save(update_fields=["attrs"])
    billing = PromptTemplate.objects.create(
        name="Billing", organization=organization, workspace=workspace, created_by=user
    )
    billing_v2 = PromptVersion.objects.create(
        original_template=billing, template_version="v2"
    )
    refunds = Topic.no_workspace_objects.get(project=project, name="Refunds")
    # Billing's v2 runs in the topic on the same days as Support's v2, its
    # sessions keeping the version they linked, only its name, or its name
    # and their template's (spans never linked).
    attrs = {
        "link": {"prompt_version": "v2", LINKED: str(billing_v2.id)},
        "name": {"prompt_version": "v2"},
        "template": {"prompt_version": "v2", TEMPLATE: "Billing"},
    }[kept]
    for day in range(7, DAYS):
        for i in range(30):
            at = DAY + timedelta(days=day, minutes=10 + i)
            _fact(project, refunds, at, "unresolved", attrs)
    event = _prompt_event(new)
    sides = ((DAY, ONSET), (ONSET, END))
    read = topic_compare.shares(project, metric, sides, [event])[event["id"]]
    # Support's 210 v2 sessions of the 281 + 210 after the change; Billing's
    # are not counted as having run it.
    assert read["before"] == pytest.approx(0.0)
    assert read["after"] == pytest.approx(210 / 491)
    # The same sessions compare_change's with group holds.
    found = topic_compare.compare_change(project, metric, DAY, END, event, [ids["v1"]])
    assert found["with"]["n"] == round(read["after"] * 491) == 210


def test_sessions_never_linked_are_told_apart_by_their_templates_name(
    story, organization, workspace, user
):
    project, metric, old, new = (
        story["project"],
        story["metric"],
        story["old"],
        story["new"],
    )
    # Support's spans were never linked: its sessions keep the version's
    # name and their template's.
    for fact in TopicSessionFact.no_workspace_objects.filter(project=project):
        if fact.attrs.get("prompt_version"):
            fact.attrs = {**fact.attrs, TEMPLATE: "Support"}
            fact.save(update_fields=["attrs"])
    # Billing has versions of both names, and its v2 runs in the topic on the
    # same days, every session failing.
    billing = PromptTemplate.objects.create(
        name="Billing", organization=organization, workspace=workspace, created_by=user
    )
    for name in ("v1", "v2"):
        PromptVersion.objects.create(original_template=billing, template_version=name)
    refunds = Topic.no_workspace_objects.get(project=project, name="Refunds")
    for day in range(7, DAYS):
        for i in range(30):
            at = DAY + timedelta(days=day, minutes=10 + i)
            attrs = {"prompt_version": "v2", TEMPLATE: "Billing"}
            _fact(project, refunds, at, "unresolved", attrs)
    event = _prompt_event(new)
    found = topic_compare.compare_change(
        project, metric, DAY, END, event, [str(old.id)]
    )
    # Support's sessions are on their sides, as when the names were its own;
    # Billing's are on neither.
    with_it, without = found["with"], found["without"]
    assert with_it["n"] == 7 * 30 and with_it["value"] == pytest.approx(50.0, abs=0.5)
    assert without["n"] == 7 * 10 and without["value"] == pytest.approx(95.7, abs=0.1)
    sides = ((DAY, ONSET), (ONSET, END))
    read = topic_compare.shares(project, metric, sides, [event])[event["id"]]
    assert read["after"] == pytest.approx(210 / 491)


def test_a_template_name_two_visible_templates_share_never_tells_them_apart(
    story, organization, workspace, user
):
    project, metric, old, new = (
        story["project"],
        story["metric"],
        story["old"],
        story["new"],
    )
    # Support's spans were never linked: its sessions keep the version's
    # name and their template's.
    for fact in TopicSessionFact.no_workspace_objects.filter(project=project):
        if fact.attrs.get("prompt_version"):
            fact.attrs = {**fact.attrs, TEMPLATE: "Support"}
            fact.save(update_fields=["attrs"])
    # Another visible template is also called "Support" and has a v2; its v2
    # sessions, never linked, run in the topic on the same days and all fail.
    twin = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=workspace, created_by=user
    )
    PromptVersion.objects.create(original_template=twin, template_version="v2")
    refunds = Topic.no_workspace_objects.get(project=project, name="Refunds")
    for day in range(7, DAYS):
        for i in range(30):
            at = DAY + timedelta(days=day, minutes=10 + i)
            attrs = {"prompt_version": "v2", TEMPLATE: "Support"}
            _fact(project, refunds, at, "unresolved", attrs)
    sep = topic_compare.TEMPLATE_SEP
    # Neither the name nor the template's name and the name tells whose v2 a
    # session ran; v1 is still Support's alone.
    assert topic_compare.prompt_values(project, str(new.id), [str(old.id)]) == (
        {str(new.id)},
        {str(old.id), "v1", f"Support{sep}v1"},
    )
    event = _prompt_event(new)
    found = topic_compare.compare_change(
        project, metric, DAY, END, event, [str(old.id)]
    )
    # Every v2 session, either template's, is on neither side: the without
    # side holds only Support's v1 sessions, on every day.
    assert found["with"]["n"] == 0
    assert found["days"] == 0
    assert found["without"]["n"] == 7 * 40 + 7 * 10


def test_a_model_change_is_balanced_on_the_prompt_name_in_every_read(
    story, monkeypatch
):
    project, metric, old, new = (
        story["project"],
        story["metric"],
        story["old"],
        story["new"],
    )
    ids = {"v1": str(old.id), "v2": str(new.id)}
    for fact in TopicSessionFact.no_workspace_objects.filter(project=project):
        version = fact.attrs.get("prompt_version")
        if version in ids:
            fact.attrs = {**fact.attrs, LINKED: ids[version]}
            fact.save(update_fields=["attrs"])
    column = topic_compare.why_compare.dimension_column(topic_compare.PROMPT)
    seen: list[set] = []
    summarise = topic_compare.compare.summarise

    def spy(metric, cells, kind, *rest, **options):
        seen.append({cell.get(column) for cell in cells} - {None})
        return summarise(metric, cells, kind, *rest, **options)

    monkeypatch.setattr(topic_compare.compare, "summarise", spy)
    first = _model_event()
    # A later model, so what the first did is read against it (``_lasting``).
    model = "openai/gpt-5.1-mini"
    then = lanes.event(
        "model",
        model,
        LANDED + timedelta(days=2),
        model,
        "from span model and provider",
        model,
    )
    sides = ((DAY, ONSET), (ONSET, END))
    topic_compare.shares(project, metric, sides, [first, then])
    shared = set().union(*seen)
    seen.clear()
    topic_compare.compare_change(project, metric, DAY, END, first, [])
    compared = set().union(*seen)
    # The stretch shares balance on the strata compare_change does: the
    # versions' names, never the ids the sessions linked.
    assert shared == {"v1", "v2"}
    assert shared <= compared


def test_only_means_of_the_sessions_are_compared():
    assert topic_compare.supported({"id": "resolution_rate"})
    assert topic_compare.supported({"id": "cost_per_session"})
    assert not topic_compare.supported({"id": "latency_p95"})
    assert not topic_compare.supported({"id": "thumbs_down_rate"})


def test_a_thumbs_annotation_id_is_not_compared():
    """Measures reads it as a mean, but it is the thumbs-down rate's own id."""
    assert not topic_compare.supported({"id": "thumbs:annotation.thumbs"})
    assert not topic_compare.supported({"id": "thumbs_down_rate"})


def _stored(story, event):
    """An open explanation of the topic whose series, change and events are
    read, as the stages before compare keep them."""
    metric = story["metric"]
    project = story["project"]
    points = topic_series.build(project, metric, DAY, END, "day")["points"]
    change = change_points.split_at(points, ONSET, same_weekday=False)
    assert change["onset"] is not None
    asked = explanations.request_for(
        metric, f"{metric['name']} · {metric['measure_label']}", DAY, END, "day"
    )
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        request=asked,
        result=explanations.plain(
            {
                "series": {"points": points, "unit": "%", "as_of": END},
                "change": change,
                "events": [event],
                "lanes": lanes.source_states(
                    {"prompt": "from Prompts", "model": "from spans"}
                ),
            }
        ),
    )


def test_a_version_no_span_named_is_still_compared_over_the_topics_sessions(story):
    event = _prompt_event(story["new"])
    label = {**event, "id": f"prompt:label-1:{LANDED:%Y%m%dT%H%M}"}
    model = _model_event()
    # The spans' rule needs a ramp; the sessions keep what they ran.
    assert explanations.candidates([event], ONSET, "day") == []
    picked = explanations.topic_candidates([event, label, model], ONSET, "day")
    assert {item["id"] for item in picked} == {event["id"], model["id"]}


def test_a_topic_drop_that_follows_a_prompt_version_names_it_the_cause(story):
    event = _prompt_event(story["new"])
    explanation = _stored(story, event)
    explanations.compare_candidates(str(explanation.id))
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()
    result = explanation.result
    assert result["compare_reason"] is None
    assert set(result["comparisons"]) == {event["id"]}
    assert result["cause_event_id"] == event["id"]
    assert result["verdict"]["kind"] == "cause"
    assert result["confidence"] == "likely"
    assert result["odds"]["bucket"] == "< 1 in 10,000"
    sentence = result["verdict"]["sentence"]
    # The measure reads as one noun phrase, never the page's "·" label.
    assert "the Refunds resolution rate started to drop" in sentence
    assert "·" not in sentence
    same_days = next(c for c in result["checks"] if c["id"] == "same_days")
    assert same_days["state"] == "pass"


def test_a_topic_cause_reads_how_the_agent_behaves_across_every_topics_runs(
    story, monkeypatch
):
    event = _prompt_event(story["new"])
    explanation = _stored(story, event)
    explanations.compare_candidates(str(explanation.id))
    explanations.decide(str(explanation.id))
    read = []

    def summarise(project, start, end, candidate, run=None, **_):
        read.append(candidate)
        return {
            "rows": [],
            "path": None,
            "traces": {"a": 40, "b": 40},
            "flips": {"worse": 3, "better": 1, "same": 36},
            "example_pair": {"a": {"trace_id": "t1"}, "b": {"trace_id": "t2"}},
            "pairs_reason": None,
        }

    module = SimpleNamespace(
        prompt_candidate=lambda project, value: {"kind": "prompt", "value": value},
        model_candidate=lambda value: {"kind": "model", "value": value},
        summarise=summarise,
    )
    monkeypatch.setattr(explanations, "_behaviour", lambda: module)

    def store_down(*_):
        raise TrajectDbConnectionError("down")

    monkeypatch.setattr(events, "connected_rows", store_down)
    explanations.summarise_behaviour(str(explanation.id))
    explanation.refresh_from_db()
    part = explanation.result["behaviour"]
    assert read == [{"kind": "prompt", "value": str(story["new"].id)}]
    assert part["event_id"] == event["id"]
    assert part["reason"] is None
    # The runs keep their version, not their topic: the rows say so, and
    # the pairs say they are the topic's own.
    assert part["across"] == explanations.PROJECT_RUNS
    assert part["pairs_across"] == explanations.TOPIC_SESSIONS
    # The matched pairs are the topic's own sessions, never another topic's:
    # on days 7 to 13 each model pairs its v1 sessions with as many on v2
    # (4 on one model, 6 on the other), 70 pairs in all.
    summary = part["summary"]
    assert summary["pairs_reason"] is None
    flips = summary["flips"]
    assert flips["worse"] + flips["better"] + flips["same"] == 70
    assert flips["worse"] > flips["better"]
    assert flips["matched_on"] == "same day, topic and model"
    # With no store to read the transcripts from, there is no example.
    assert summary["example_pair"] is None


def test_a_percentile_keeps_why_it_was_not_compared(story):
    metric = {**story["metric"], "id": "latency_p95"}
    explanation = _stored(story, _prompt_event(story["new"]))
    explanation.request = {**explanation.request, "metric": metric}
    explanation.save(update_fields=["request"])
    explanations.compare_candidates(str(explanation.id))
    explanation.refresh_from_db()
    assert explanation.result["comparisons"] == {}
    assert explanation.result["compare_reason"] == explanations.METRIC_NOT_SUPPORTED


@pytest.mark.parametrize(
    ("pending", "filtered", "headline", "words"),
    [
        (3, True, "Too few readings yet", "The only 3 sessions of this topic"),
        (1, False, "Too few readings yet", "The only 1 session of this topic"),
        (0, True, "No topic readings", "match these filters"),
        (0, False, "No topic readings", "has no readings in the selected window"),
    ],
)
def test_a_topic_with_no_closed_reading_says_why(
    story, pending, filtered, headline, words
):
    explanation = _stored(story, _prompt_event(story["new"]))
    series = {"points": [], "unit": "%", "as_of": END.isoformat()}
    if pending:
        series["pending_n"] = pending
    explanation.result = {
        **explanation.result,
        "series": series,
        "change": {"onset": None, "segments": [], "is_noise": True},
    }
    if filtered:
        scope = {**explanation.request["scope"], "topic_filters": [{"x": 1}]}
        explanation.request = {**explanation.request, "scope": scope}
    explanation.save(update_fields=["result", "request"])
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()
    verdict = explanation.result["verdict"]
    assert verdict["headline"] == headline
    assert words in verdict["sentence"]


def test_a_compared_release_is_never_split_by_its_own_service_version():
    """A release's sessions are a value of their service version: auto-pick
    leaves that attribute out, as it does a prompt's version and a model,
    so a split never reads the release itself as a mix of old and new."""
    own = topic_compare.OWN_KEYS[topic_compare.AGENT]
    assert {"service_version", "service.version"} <= own
    assert not own & topic_compare.OWN_KEYS[topic_compare.PROMPT]


def test_a_topic_change_is_split_by_the_attribute_it_moved_most_unevenly_across(
    story,
):
    found = topic_compare.auto_split(
        story["project"],
        story["metric"],
        (DAY, ONSET),
        (ONSET, END),
        topic_compare.OWN_KEYS["prompt"],
    )
    assert found["reason"] is None
    assert found["segment_key"] == "attr:channel"
    split = found["split"]
    assert split["even"] is False and split["worst"] == "email"
    assert split["unit"] == "%"
    rows = {row["key"]: row for row in split["segments"]}
    assert rows["email"]["change"] < -60 < rows["web"]["change"]
    # The whole change, as the headline reads it over the same days.
    assert split["delta"] == pytest.approx(61.57 - 91.07, abs=0.2)
    keys = [item["key"] for item in found["scored"]]
    assert keys[0] == "attr:channel"
    assert set(keys) == {"attr:channel", "attr:language", "attr:model"}
    # Neither the change's own attribute nor an id is split by.
    assert "attr:prompt_version" not in keys and "attr:session_id" not in keys
    assert set(found["splits"]) == set(keys)


def test_an_attribute_with_a_value_per_session_is_not_split_by(story, monkeypatch):
    # Every session its own value: one row per session would come back.
    monkeypatch.setattr(topic_compare, "MAX_LEVELS", 3)
    found = topic_compare.split_by(
        story["project"], story["metric"], (DAY, ONSET), (ONSET, END), "model"
    )
    assert found is not None
    assert (
        topic_compare.split_by(
            story["project"],
            story["metric"],
            (DAY, ONSET),
            (ONSET, END),
            "session_id",
        )
        is None
    )


def test_a_topic_with_no_attribute_to_split_by_says_so(story):
    skip = topic_compare.OWN_KEYS["prompt"] | {"model", "channel", "language"}
    found = topic_compare.auto_split(
        story["project"], story["metric"], (DAY, ONSET), (ONSET, END), skip
    )
    assert found["segment_key"] is None and found["split"] is None
    assert found["reason"] == topic_compare.NO_SEGMENTS


def test_the_split_reads_the_same_days_as_the_headline():
    change = {
        "segments": [
            {"start": DAY, "end": ONSET - timedelta(days=1)},
            {"start": ONSET, "end": END - timedelta(days=1)},
        ]
    }
    onset = {"t": ONSET}
    later = END + timedelta(days=3)
    assert explanations.split_windows(change, onset, DAY, later, "day") == (
        (DAY, ONSET),
        (ONSET, END),
    )
    # With no segments, a before window as long as the after one.
    assert explanations.split_windows({}, onset, DAY, END, "day") == (
        (DAY, ONSET),
        (ONSET, END),
    )


def test_the_split_stage_keeps_the_topics_auto_split(story):
    event = _prompt_event(story["new"])
    explanation = _stored(story, event)
    explanations.compare_candidates(str(explanation.id))
    explanations.split_change(str(explanation.id))
    explanation.refresh_from_db()
    saved = explanation.result["decompose"]
    assert saved["segment_key"] == "attr:channel"
    assert saved["split"]["worst"] == "email"
    assert saved["scored"][0]["key"] == "attr:channel"


def test_sessions_are_sorted_into_groups_by_what_they_ran():
    assert topic_compare.side_of("v2", {"v2"}, {"v1"}) is True
    assert topic_compare.side_of("v1", {"v2"}, {"v1"}) is False
    # A version of another template is in neither group.
    assert topic_compare.side_of("v9", {"v2"}, {"v1"}) is None
    assert topic_compare.side_of("", {"v2"}, None) is None
    assert topic_compare.side_of("gpt-5", {"claude"}, None) is False
    # Neither is a model first seen after the one compared.
    assert topic_compare.side_of("gpt-5", {"claude"}, None, {"gpt-5"}) is None
    assert topic_compare.model_values("anthropic/claude-haiku-5-5") == {
        "anthropic/claude-haiku-5-5",
        "claude-haiku-5-5",
    }


# ─── What later versions kept of a change ────────────────────────────────────
RATE = {"type": topic_series.TYPE, "id": "resolution_rate"}


def _became(kind, days, line, **given):
    """``topic_compare._lasting`` of the first change of ``line`` (``(name,
    day it landed)``), over ``days``: ``{day: {name: (sessions, resolved)}}``.
    The names of what kept it, moved further and could not be told."""
    lane = f"ran_{kind}"
    peer = f"peer_{kind}"
    rows = [
        {
            "day": DAY + timedelta(days=day),
            lane: name,
            peer: None,
            "sessions": sessions,
            "total": float(good),
            "squares": float(good),
        }
        for day, ran in days.items()
        for name, (sessions, good) in ran.items()
    ]
    changes = [
        topic_compare.Ran(
            name,
            kind,
            DAY + timedelta(days=day, hours=10),
            {name},
            **given.get(name, {}),
        )
        for name, day in line
    ]
    cells = topic_compare._day_cells(RATE, kind, rows)
    found = topic_compare._lasting(RATE, cells, changes[0], changes)
    return tuple([one.id for one in group] for group in found)


# r2 breaks the number on the second day and r3 goes out on top of it.
BROKEN = {
    0: {"r1": (80, 68)},
    1: {"r1": (40, 34), "r2": (40, 12)},
    2: {"r2": (40, 12), "r3": (40, 12)},
}


def test_a_later_release_keeps_moves_or_undoes_what_a_change_did():
    line = [("r2", 1), ("r3", 2), ("r4", 3)]

    def then(good):
        after = {3: {"r3": (40, 12), "r4": (40, good)}}
        return _became("agent", {**BROKEN, **after}, line)

    assert then(12) == (["r3", "r4"], [], [])
    # Half of the 55 points or more the same way again, or back.
    assert then(0) == (["r3"], ["r4"], [])
    assert then(34) == (["r3"], [], [])
    # What came after the one that put it right followed that one.
    after = {3: {"r3": (40, 12), "r4": (40, 34)}, 4: {"r4": (40, 34), "r5": (40, 12)}}
    assert _became("agent", {**BROKEN, **after}, [*line, ("r5", 4)]) == (["r3"], [], [])
    # Going back to a release that ran before the change ends it too.
    after = {3: {"r3": (40, 12), "r1": (40, 34)}}
    line = [("r2", 1), ("r3", 2), ("r1", 3)]
    assert _became("agent", {**BROKEN, **after}, line) == (["r3"], [], [])


def test_too_few_sessions_or_a_gap_by_chance_tell_nothing_of_the_later_ones():
    line = [("r2", 1), ("r3", 2)]
    assert _became("agent", BROKEN, line) == (["r3"], [], [])
    # r3 ran beside a handful of r2's sessions.
    few = {**BROKEN, 2: {"r2": (9, 3), "r3": (71, 21)}}
    assert _became("agent", few, line) == ([], [], ["r3"])
    # A gap that one change of two would rarely show by chance (p 0.0009) is
    # one that a release a day for two weeks shows more often than it should.
    small = {
        0: {"r1": (40, 34)},
        1: {"r1": (20, 17), "r2": (20, 8)},
        2: {"r2": (40, 16), "r3": (40, 16)},
    }
    assert _became("agent", small, line) == (["r3"], [], [])
    more = [(f"s{day}", day) for day in range(3, 15)]
    same, further, unsure = _became("agent", small, [*line, *more])
    assert (same, further) == ([], []) and unsure[0] == "r3"


def test_a_model_follows_the_one_whose_place_it_took():
    """An agent runs several models side by side: another one that comes later
    counts as going on with a change only when it took its place, and is left
    open when nothing says so, unless it plainly does not."""
    days = {
        0: {"m1": (80, 68)},
        1: {"m1": (40, 34), "m2": (40, 12)},
        2: {"m2": (40, 12), "m3": (40, 12)},
        3: {"m2": (40, 12), "m4": (40, 34)},
    }
    line = [("m2", 1), ("m3", 2), ("m4", 3)]
    took = {"m3": {"took": frozenset({"m2"})}}
    assert _became("model", days, line, **took) == (["m3"], [], [])
    assert _became("model", days, line) == ([], [], ["m3"])
    back = {"m3": {"took": frozenset({"m2"}), "back": True}}
    assert _became("model", days, line, **back) == ([], [], [])


def test_the_metric_phrase_reads_as_one_noun_phrase():
    topic = {
        "type": topic_series.TYPE,
        "name": "Refund status",
        "measure_label": "Resolution rate",
    }
    phrase = explanations.metric_phrase
    assert (
        phrase(topic, "Refund status · Resolution rate", "day")
        == "the Refund status resolution rate"
    )
    assert (
        phrase({**topic, "measure_label": "Eval · Tone"}, "x", "day")
        == "the Tone pass rate in Refund status"
    )
    system = {"type": "system_metric", "id": "error_rate"}
    assert phrase(system, "error rate", "hour") == "error rate"
    assert phrase(system, "", "hour") == "the number"
    # A total is one of each bucket, and says of which.
    cost = {"type": "system_metric", "id": "cost"}
    assert phrase(cost, "cost", "hour") == "cost per hour"
    spans = {"type": "system_metric", "id": "span_count"}
    assert phrase(spans, "span count", "day") == "span count per day"


def test_a_topic_split_reads_no_skill_file_read_evidence(observe_project):
    """A key whose values are never read back is never split by, and each
    value is read as decompose reads an attribute segment: without the
    evidence, so one that reads as nothing is not set."""
    project = observe_project
    TopicConfig.no_workspace_objects.create(
        project=project, status="live", enabled=True
    )
    refunds = Topic.no_workspace_objects.create(
        project=project, lens="want", name="Refunds"
    )
    path = "/srv/skills/pdf-tools/SKILL.md"
    # Cut short, so nothing of it can be shown free of evidence.
    cut_short = '{"files_read": {"path": "' + path + '"'
    named = json.dumps({"name": "pdf-tools", "files_read": {"path": path}})
    for day in range(DAYS):
        for i in range(12):
            at = DAY + timedelta(days=day, minutes=10 + i)
            skill = [named, cut_short, "csv-tools"][i % 3]
            attrs = {"fi.skill": "pdf-tools", "agent.fi.skill": skill}
            outcome = "unresolved" if skill == named and day >= 7 else "resolved"
            _fact(project, refunds, at, outcome, attrs)
    metric = topic_series.resolve(
        project,
        {
            "type": topic_series.TYPE,
            "id": "resolution_rate",
            "topic_id": str(refunds.pk),
            "lens": "want",
        },
    )
    windows = ((DAY, ONSET), (ONSET, END))

    assert topic_compare.split_keys(project, metric, DAY, END) == ["agent.fi.skill"]
    assert topic_compare.split_by(project, metric, *windows, "fi.skill") is None
    found = topic_compare.split_by(project, metric, *windows, "agent.fi.skill")

    assert path not in json.dumps(found)
    kinds = {row["key"]: row["kind"] for row in found["segments"]}
    assert kinds == {
        '{"name": "pdf-tools"}': "value",
        "csv-tools": "value",
        None: "not_set",
    }
