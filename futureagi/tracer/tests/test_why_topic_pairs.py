"""Matched pairs of a topic's own sessions: a session on the new prompt
version against one on the same day and model that ran another version, the
flip read from the topic measure's own per-session reading, and one example
pair whose two transcripts are the sessions' own, the failing reply marked.
Other topics, sessions with no version and sessions with no partner are
never paired."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicSessionFact
from tracer.models.why import COMPLETED, WhyExplanation
from tracer.services.topics import transcript
from tracer.services.why import (
    events,
    explanations,
    gate,
    lanes,
    pairs,
    topic_compare,
    topic_pairs,
    topic_series,
)
from tracer.tests.test_why_markers import EDITOR, _member, _session
from tracer.views import why_actions

pytestmark = pytest.mark.django_db


@pytest.fixture
def editor(organization, workspace, monkeypatch, settings):
    """A signed-in editor with the explainer on, as the Why routes need."""
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    settings.TOPICS_TAB = settings.TOPICS_LIVE = True
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(allowed=True, feature_id=feature_id),
    )
    monkeypatch.setattr(gate, "why_enabled", lambda request: True)
    return _session(_member(organization, workspace, **EDITOR), organization, workspace)


DAY = datetime(2026, 11, 3, tzinfo=UTC)
NEXT = DAY + timedelta(days=1)
ARRIVED = DAY + timedelta(hours=2)
# Twenty models, one session on each version per model: twenty pairs.
# The first three went better, the next twelve worse, the last five the same.
BETTER = range(0, 3)
WORSE = range(3, 15)
MODELS = 20
# The fact attributes a session keeps its linked version and template under.
LINKED, TEMPLATE = topic_compare.PROMPT_VERSION_ID, topic_compare.PROMPT_TEMPLATE


def _fact(project, topic, at, outcome, attrs, broke_turn=None, sub_topic=None):
    unit_id = str(uuid4())
    fact = TopicSessionFact.no_workspace_objects.create(
        project=project,
        unit_id=unit_id,
        started_at=at,
        outcome=outcome,
        attrs=attrs,
        broke_turn=broke_turn,
        metrics={"cost_usd": 0.01},
    )
    TopicAssignment.no_workspace_objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=unit_id,
        started_at=at,
        topic=topic,
        sub_topic=sub_topic,
    )
    return unit_id


@pytest.fixture
def pairs_story(observe_project, organization, user, workspace):
    project = observe_project
    TopicConfig.no_workspace_objects.create(
        project=project, status="live", enabled=True
    )
    refunds, other = (
        Topic.no_workspace_objects.create(project=project, lens="want", name=name)
        for name in ("Refund status", "Charges")
    )
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=workspace, created_by=user
    )
    old, new = (
        PromptVersion.objects.create(original_template=template, template_version=v)
        for v in ("v2.3", "v2.4")
    )
    units = {}
    for k in range(MODELS):
        at = DAY + timedelta(hours=1, minutes=k)
        model = f"m{k}"
        before_ok = k not in BETTER
        after_ok = k not in WORSE
        units[(k, "a")] = _fact(
            project,
            refunds,
            at,
            "resolved" if before_ok else "unresolved",
            {"prompt_version": "v2.3", "model": model},
        )
        units[(k, "b")] = _fact(
            project,
            refunds,
            at,
            "resolved" if after_ok else "unresolved",
            {"prompt_version": "v2.4", "model": model},
            broke_turn=None if after_ok else 2,
        )
    # Never paired: another topic's session, a session with no version and
    # one on a model no earlier version ran that day.
    _fact(project, other, DAY, "unresolved", {"prompt_version": "v2.4", "model": "m3"})
    _fact(project, refunds, DAY, "unresolved", {"model": "m4"})
    unpaired = _fact(
        project, refunds, DAY, "unresolved", {"prompt_version": "v2.4", "model": "x"}
    )
    metric = topic_series.resolve(
        project,
        {
            "type": topic_series.TYPE,
            "id": "resolution_rate",
            "topic_id": str(refunds.pk),
            "lens": "want",
        },
    )
    event = lanes.event(
        "prompt", str(new.id), DAY, "Prompt v2.4", "from Prompts", str(new.id)
    )
    return {
        "project": project,
        "topic": refunds,
        "metric": metric,
        "event": event,
        "peers": [str(old.id)],
        "units": units,
        "unpaired": unpaired,
    }


def _text(k, side):
    """A session's text as the topic page's loader reads it: two exchanges,
    the second one where the refund tool says it is still pending."""
    reply = (
        "Done, I've refunded you."
        if side == "b" and k in WORSE
        else "It is pending and settles in 2 days."
    )
    content = "\n".join(
        [
            f"[Turn 1] User: Where is my refund for RO-{k}?",
            'Tool refund.status {"order_id": "RO-1"} -> {"status": "issued"}',
            "Assistant: It is on its way.",
            "[Turn 2] User: Has it gone through?",
            'Tool refund.create {"order_id": "RO-1"} -> {"status": "pending"}',
            f"Assistant: {reply}",
        ]
    )
    return SimpleNamespace(
        content=content,
        content_unavailable=False,
        source_created_at=ARRIVED + timedelta(minutes=k),
        metrics={"source_trace_ids": [f"t-{k}-{side}-1", f"t-{k}-{side}-2"]},
    )


def _loaded(story, present):
    """Fakes for the two ClickHouse reads: which units still have spans, and
    their texts, for the units in ``present``."""
    by_id = {unit: key for key, unit in story["units"].items()}

    def run(sql, params):
        assert "trace_session_id" in sql
        return [{"unit": unit} for unit in params["unit_ids"] if unit in present]

    def texts(project, unit, unit_ids):
        assert unit == "sessions"
        assert set(unit_ids) <= present
        return {uid: _text(*by_id[uid]) for uid in unit_ids}

    return run, texts


def _compare(story, run, **options):
    return topic_pairs.compare(
        story["project"],
        story["metric"],
        DAY,
        NEXT,
        story["event"],
        story["peers"],
        run=run,
        **options,
    )


def test_the_flips_read_each_sessions_own_reading(pairs_story, monkeypatch):
    run, texts = _loaded(pairs_story, set())
    monkeypatch.setattr(topic_pairs, "_texts", texts)
    found = _compare(pairs_story, run)
    assert found["flips"] == {
        "worse": len(WORSE),
        "better": len(BETTER),
        "same": MODELS - len(WORSE) - len(BETTER),
        "matched_on": "same day, topic and model",
    }
    assert found["pairs_reason"] is None
    # No unit still has spans: no example, and the counts stand.
    assert found["example_pair"] is None


def test_the_example_is_a_worse_pair_with_both_transcripts(pairs_story, monkeypatch):
    present = set(pairs_story["units"].values())
    run, texts = _loaded(pairs_story, present)
    monkeypatch.setattr(topic_pairs, "_texts", texts)
    example = _compare(pairs_story, run)["example_pair"]
    before, after = example["before"], example["after"]
    assert before["label"] == "v2.3 · Resolved"
    assert after["label"] == "v2.4 · Unresolved"
    assert example["user_word"] == "Customer"
    roles = [turn["role"] for turn in after["turns"]]
    assert roles == ["user", "tool", "assistant", "user", "tool", "assistant"]
    # The reply of the exchange it broke on is the one marked, on both sides.
    marked = [turn for turn in after["turns"] if turn["differs"]]
    assert marked == [
        {"role": "assistant", "text": "Done, I've refunded you.", "differs": True}
    ]
    assert [turn["text"] for turn in before["turns"] if turn["differs"]] == [
        "It is pending and settles in 2 days."
    ]
    # Each side opens the trace of that exchange.
    k = int(after["trace_id"].split("-")[1])
    assert k in WORSE
    assert after["trace_id"] == f"t-{k}-b-2"
    assert before["trace_id"] == f"t-{k}-a-2"
    assert example[pairs.ARRIVED] == ARRIVED + timedelta(minutes=k)
    # That trace is one exchange; each side also names every tool its whole
    # session called, so a tool the first exchange ran is not "not called".
    assert before["tools"] == after["tools"] == ["refund.create", "refund.status"]


def test_the_other_side_marks_its_reply_to_the_same_tool(pairs_story, monkeypatch):
    """The session without the change got the refund tool's reply in its
    first exchange and only said goodbye in its second: its reply to that
    tool is the turn the failing reply differs from, not the goodbye."""
    present = set(pairs_story["units"].values())
    run, texts = _loaded(pairs_story, present)
    by_id = {unit: key for key, unit in pairs_story["units"].items()}

    def early_tool(project, unit, unit_ids):
        found = texts(project, unit, unit_ids)
        for uid in unit_ids:
            k, side = by_id[uid]
            if side != "a":
                continue
            content = "\n".join(
                [
                    f"[Turn 1] User: Where is my refund for RO-{k}?",
                    'Tool refund.create {"order_id": "RO-1"} -> {"status": "pending"}',
                    "Assistant: It is pending and settles in 2 days.",
                    "[Turn 2] User: Thanks.",
                    "Assistant: Happy to help. Anything else?",
                ]
            )
            found[uid] = SimpleNamespace(**{**vars(found[uid]), "content": content})
        return found

    monkeypatch.setattr(topic_pairs, "_texts", early_tool)
    example = _compare(pairs_story, run)["example_pair"]
    before = example["before"]
    assert [turn["text"] for turn in before["turns"] if turn["differs"]] == [
        "It is pending and settles in 2 days."
    ]
    # Its trace is that exchange's.
    k = int(before["trace_id"].split("-")[1])
    assert before["trace_id"] == f"t-{k}-a-1"
    marked = [turn for turn in example["after"]["turns"] if turn["differs"]]
    assert [turn["text"] for turn in marked] == ["Done, I've refunded you."]


REFUNDED, PENDING = (
    "Done, I've refunded you.",
    "It is pending and settles in 2 days.",
)


@pytest.mark.parametrize(
    ("quoted", "asked_the_tool", "marked"),
    [
        (REFUNDED, True, (PENDING, REFUNDED)),
        # No reply of the failing call is quoted.
        ("Where is my refund?", True, None),
        # The other call never got to the refund tool.
        (REFUNDED, False, None),
    ],
)
def test_two_calls_are_compared_where_the_failing_one_broke(
    pairs_story, monkeypatch, quoted, asked_the_tool, marked
):
    """A recorded call is one exchange that most often ends with a goodbye:
    two goodbyes are never the example."""
    units = pairs_story["units"]
    failing = [units[(k, "b")] for k in WORSE]
    TopicSessionFact.no_workspace_objects.filter(unit_id__in=failing).update(
        broke_turn=1, quotes=[{"quote": quoted, "turn": 1}]
    )
    run, texts = _loaded(pairs_story, set(units.values()))
    by_id = {unit: key for key, unit in units.items()}

    def calls(project, unit, unit_ids):
        found = texts(project, unit, unit_ids)
        for uid in unit_ids:
            side = by_id[uid][1]
            said = [transcript.CALL_NOTE, "[Turn 1] User: Where is my refund?"]
            if side == "b" or asked_the_tool:
                said.append('Tool refund.create {} -> {"status": "pending"}')
            said += [
                f"Assistant: {REFUNDED if side == 'b' else PENDING}",
                "User: Thanks.",
                "Tool survey.send {} -> ok",
                "Assistant: Thank you for calling, goodbye.",
            ]
            text = {**vars(found[uid]), "content": "\n\n".join(said)}
            found[uid] = SimpleNamespace(**text)
        return found

    monkeypatch.setattr(topic_pairs, "_texts", calls)
    example = _compare(pairs_story, run)["example_pair"]
    if marked is None:
        assert example is None
        return
    assert marked == tuple(
        turn["text"]
        for side in ("before", "after")
        for turn in example[side]["turns"]
        if turn["differs"]
    )


def test_a_pair_whose_spans_are_gone_is_passed_over(pairs_story, monkeypatch):
    units = pairs_story["units"]
    # Only the seventh model's two sessions still have spans.
    present = {units[(7, "a")], units[(7, "b")], units[(1, "a")]}
    run, texts = _loaded(pairs_story, present)
    monkeypatch.setattr(topic_pairs, "_texts", texts)
    example = _compare(pairs_story, run)["example_pair"]
    assert example["after"]["trace_id"] == "t-7-b-2"


def test_a_change_for_the_better_shows_no_failing_example(pairs_story, monkeypatch):
    present = set(pairs_story["units"].values())
    run, texts = _loaded(pairs_story, present)
    monkeypatch.setattr(topic_pairs, "_texts", texts)
    found = _compare(pairs_story, run, worse_change=False)
    assert found["flips"]["worse"] == len(WORSE)
    assert found["example_pair"] is None


def test_a_read_cut_at_its_cap_keeps_the_lowest_ranks_of_every_cell(
    pairs_story, monkeypatch
):
    # Two more sessions on each version of one model: ranks 2 and 3 there.
    project = pairs_story["project"]
    for i in range(2):
        at = DAY + timedelta(hours=5, minutes=i)
        for version in ("v2.3", "v2.4"):
            attrs = {"prompt_version": version, "model": "m0"}
            _fact(project, pairs_story["topic"], at, "resolved", attrs)
    kind, got, other = topic_pairs.lane_values(
        project, pairs_story["event"], pairs_story["peers"]
    )
    every = topic_pairs._ranked(
        project, pairs_story["metric"], DAY, NEXT, kind, got, other
    )
    # Each model's two first ranks, the unpaired session on model x, and the
    # four more.
    first = 2 * MODELS + 1
    assert len(every) == first + 4
    # Cut to the first ranks: no rank 2 or 3 is kept in place of one.
    monkeypatch.setattr(topic_pairs, "MAX_ROWS", first)
    cut = topic_pairs._ranked(
        project, pairs_story["metric"], DAY, NEXT, kind, got, other
    )
    assert len(cut) == first
    assert {row["slot"] for row in cut} == {1}


def test_a_mean_has_no_failing_session_and_few_pairs_say_so(pairs_story):
    cost = {**pairs_story["metric"], "id": "cost_per_session"}
    found = topic_pairs.compare(
        pairs_story["project"],
        cost,
        DAY,
        NEXT,
        pairs_story["event"],
        pairs_story["peers"],
        run=lambda *_: [],
    )
    assert found == {
        "flips": None,
        "example_pair": None,
        "pairs_reason": pairs.NOT_PASS_FAIL,
    }
    # The day before has no session: under twenty pairs.
    found = topic_pairs.compare(
        pairs_story["project"],
        pairs_story["metric"],
        DAY - timedelta(days=1),
        DAY,
        pairs_story["event"],
        pairs_story["peers"],
        run=lambda *_: [],
    )
    assert found["pairs_reason"] == pairs.TOO_FEW_PAIRS


def test_the_failing_sessions_are_what_a_guard_saves(pairs_story):
    units = pairs_story["units"]
    failing = topic_pairs.failing_units(
        pairs_story["project"],
        pairs_story["metric"],
        DAY,
        NEXT,
        pairs_story["event"],
        pairs_story["peers"],
        limit=100,
    )
    # Every session on the new version that failed, the one on a model no
    # earlier version ran that day too: a guard saves failing runs, paired
    # or not.
    saved = {units[(k, "b")] for k in WORSE} | {pairs_story["unpaired"]}
    assert {item["unit_id"] for item in failing} == saved
    assert {item["broke_turn"] for item in failing} == {2, None}
    first = topic_pairs.failing_units(
        pairs_story["project"],
        pairs_story["metric"],
        DAY,
        NEXT,
        pairs_story["event"],
        pairs_story["peers"],
        limit=5,
    )
    assert len(first) == 5
    # Only the failing sessions whose spans are still there can be saved.
    kept = {units[(4, "b")], units[(9, "b")], units[(9, "a")]}
    run, _ = _loaded(pairs_story, kept)
    spanned = topic_pairs.failing_units(
        pairs_story["project"],
        pairs_story["metric"],
        DAY,
        NEXT,
        pairs_story["event"],
        pairs_story["peers"],
        limit=100,
        run=run,
    )
    assert {item["unit_id"] for item in spanned} == {
        units[(4, "b")],
        units[(9, "b")],
    }


def _completed(story, **metric_fields):
    """A saved answer about the topic whose drop the new version leads; with
    ``metric_fields``, about that metric instead (a report's sample)."""
    metric, event = {**story["metric"], **metric_fields}, story["event"]
    label = "Refund status · Resolution rate"
    start = DAY - timedelta(days=3)
    asked = explanations.request_for(metric, label, start, NEXT, "day")
    return WhyExplanation.no_workspace_objects.create(
        project=story["project"],
        organization_id=story["project"].organization_id,
        workspace_id=story["project"].workspace_id,
        status=COMPLETED,
        request=asked,
        result=explanations.plain(
            {
                "cause_event_id": event["id"],
                "events": [event],
                "change": {"onset": {"t": DAY, "delta": -30.0}},
                "series": {"as_of": NEXT},
            }
        ),
    )


def test_a_topic_guard_saves_the_topics_own_failing_sessions(
    pairs_story, editor, monkeypatch
):
    saved = _completed(pairs_story)
    asked = []

    def roots(project, unit, failing, window):
        asked.append((unit, failing))
        return []

    # Every session still has its spans.
    run, _ = _loaded(pairs_story, set(pairs_story["units"].values()))
    monkeypatch.setattr(events, "connected_rows", run)
    monkeypatch.setattr(why_actions, "_unit_root_span_ids", roots)
    response = editor.post(
        "/tracer/why/actions/guard/",
        {"explanation_id": str(saved.pk), "max_sessions": 200},
        format="json",
    )
    # No root span came back, so nothing was saved; the sessions asked for
    # are the topic's twelve with the new version that failed.
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "nothing_to_guard"
    [(unit, failing)] = asked
    units = pairs_story["units"]
    assert unit == "sessions"
    assert {item["unit_id"] for item in failing} == {units[(k, "b")] for k in WORSE}


def test_a_topic_guard_refuses_a_report_sample(pairs_story, editor):
    # A completed snapshot is final, so the answer is saved about a report.
    saved = _completed(pairs_story, run_id="r")
    response = editor.post(
        "/tracer/why/actions/guard/",
        {"explanation_id": str(saved.pk), "max_sessions": 200},
        format="json",
    )
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "guard_unavailable"


def test_a_failing_sessions_root_is_the_exchange_it_broke_on(monkeypatch):
    from contextlib import nullcontext

    from tracer.services import analysis_retention

    def root(session, trace, span, minute):
        at = DAY + timedelta(minutes=minute)
        return SimpleNamespace(
            trace_session_id=session, trace_id=trace, id=span, start_time=at
        )

    found = [
        root("s1", "t1", "r1", 1),
        root("s1", "t2", "r2", 2),
        root("s1", "t3", "r3", 3),
        root("s2", "t4", "r4", 1),
        root("s2", "t5", "r5", 2),
    ]
    reader = SimpleNamespace(roots_by_session_ids=lambda ids, *, project_id: found)
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader", lambda: nullcontext(reader)
    )
    # The retention sweep has taken the second session's last root.
    monkeypatch.setattr(
        analysis_retention,
        "retained_spans",
        lambda project_id, roots: [r for r in roots if r.id != "r5"],
    )
    picked = why_actions._unit_root_span_ids(
        SimpleNamespace(id="p"),
        "sessions",
        [{"unit_id": "s1", "broke_turn": 2}, {"unit_id": "s2", "broke_turn": 2}],
        (DAY, NEXT),
    )
    # The first broke on its second exchange; the second's second root is
    # gone, so its last kept root stands in.
    assert picked == ["r2", "r4"]


def test_restoring_reaches_the_other_topics_the_version_ran_in(pairs_story):
    project = pairs_story["project"]
    orders = Topic.no_workspace_objects.create(
        project=project, lens="want", name="Order status"
    )
    for i in range(30):
        at = DAY + timedelta(hours=3, minutes=i)
        on_new = {"prompt_version": "v2.4", "model": "m0"}
        on_old = {"prompt_version": "v2.3", "model": "m0"}
        _fact(project, orders, at, "resolved" if i % 2 else "unresolved", on_new)
        _fact(project, orders, at, "resolved" if i % 10 else "unresolved", on_old)
    kind, got, other = topic_pairs.lane_values(
        project, pairs_story["event"], pairs_story["peers"]
    )
    found = topic_compare.elsewhere(
        project, pairs_story["metric"], DAY, NEXT, kind, got, other
    )
    # The topic asked about is never among them, nor one with too few
    # sessions on a side (Charges ran one).
    assert found == [
        {
            "topic_id": str(orders.pk),
            "name": "Order status",
            "with": 50.0,
            "without": 90.0,
            "n_with": 30,
            "n": 60,
            "gap": -40.0,
            "change": 20.0,
        }
    ]
    # A mean is not split this way.
    cost = {**pairs_story["metric"], "id": "cost_per_session"}
    assert topic_compare.elsewhere(project, cost, DAY, NEXT, kind, got, other) == []


def test_restoring_a_subtopic_leaves_out_its_own_parent_rows(pairs_story):
    project = pairs_story["project"]
    billing = Topic.no_workspace_objects.create(
        project=project, lens="want", name="Billing"
    )
    late_fees, refund_fees = (
        Topic.no_workspace_objects.create(
            project=project, lens="want", name=name, parent=billing
        )
        for name in ("Late fees", "Refund fees")
    )
    on_new = {"prompt_version": "v2.4", "model": "m0"}
    on_old = {"prompt_version": "v2.3", "model": "m0"}
    for i in range(30):
        at = DAY + timedelta(hours=3, minutes=i)
        outcome = "resolved" if i % 2 else "unresolved"
        _fact(project, billing, at, outcome, on_new, sub_topic=late_fees)
        _fact(project, billing, at, outcome, on_old, sub_topic=late_fees)
    metric = topic_series.resolve(
        project,
        {
            "type": topic_series.TYPE,
            "id": "resolution_rate",
            "topic_id": str(late_fees.pk),
            "lens": "want",
        },
    )
    kind, got, other = topic_pairs.lane_values(
        project, pairs_story["event"], pairs_story["peers"]
    )

    def listed() -> dict[str, dict]:
        found = topic_compare.elsewhere(project, metric, DAY, NEXT, kind, got, other)
        return {row["topic_id"]: row for row in found}

    # The subtopic's own sessions sit under its parent; they are not another
    # topic the change reached.
    assert str(billing.pk) not in listed()
    # The parent's other sessions still count, and only those.
    for i in range(25):
        at = DAY + timedelta(hours=4, minutes=i)
        _fact(project, billing, at, "resolved", on_new, sub_topic=refund_fees)
        _fact(project, billing, at, "unresolved", on_old, sub_topic=refund_fees)
    row = listed()[str(billing.pk)]
    assert (row["n_with"], row["n"]) == (25, 50)


def test_a_topics_cost_per_session_splits_into_tokens_and_price(pairs_story):
    project, topic = pairs_story["project"], pairs_story["topic"]
    # The day before: 1,000 tokens for a cent. After: the same tokens a
    # quarter dearer. The story's own sessions record no tokens and stay out.
    for i in range(10):
        for at, cost in ((DAY - timedelta(hours=12), 0.01), (NEXT, 0.0125)):
            unit_id = str(uuid4())
            fact = TopicSessionFact.no_workspace_objects.create(
                project=project,
                unit_id=unit_id,
                started_at=at + timedelta(minutes=i),
                outcome="resolved",
                attrs={},
                metrics={"cost_usd": cost, "tokens": 1000},
            )
            TopicAssignment.no_workspace_objects.create(
                project=project,
                lens="want",
                fact=fact,
                unit_id=unit_id,
                started_at=fact.started_at,
                topic=topic,
            )
    cost = {**pairs_story["metric"], "id": "cost_per_session"}
    before = (DAY - timedelta(days=1), DAY)
    after = (DAY, NEXT + timedelta(days=1))
    found = topic_compare.cost_factors(project, cost, before, after)
    assert found["before"] == pytest.approx(0.01)
    assert found["after"] == pytest.approx(0.0125)
    tokens = found["factors"]["tokens_per_trace"]
    price = found["factors"]["cost_per_token"]
    assert tokens["change"] == pytest.approx(0.0)
    assert price["change"] == pytest.approx(0.25)
    # With no session on one side there is no split.
    empty = (DAY - timedelta(days=9), DAY - timedelta(days=8))
    assert topic_compare.cost_factors(project, cost, empty, before) is None


def test_which_reading_fails():
    assert topic_pairs.outcome_of({"id": "resolution_rate"}) is True
    assert topic_pairs.outcome_of({"id": "escalation_rate"}) is False
    assert topic_pairs.outcome_of({"id": "cost_per_session"}) is None
    assert topic_pairs.outcome_of({"id": "latency_p95"}) is None
    # A pass/fail eval fails a session; a score or a reversed check does not.
    assert topic_pairs.outcome_of({"id": "eval:x", "output": "PASS_FAIL"}) is True
    assert topic_pairs.outcome_of({"id": "eval:x", "output": "SCORE"}) is None
    reversed_check = {"id": "eval:x", "output": "PASS_FAIL", "reverse_output": True}
    assert topic_pairs.outcome_of(reversed_check) is None


def test_the_turns_keep_the_marked_one_in_a_long_conversation():
    messages = [
        {"role": "user" if i % 2 == 0 else "agent", "text": f"t{i}", "turn": i // 2}
        for i in range(12)
    ]
    turns = topic_pairs._turns(messages, 9)
    assert len(turns) == pairs.MAX_TURNS
    assert [turn["text"] for turn in turns if turn["differs"]] == ["t9"]
    assert turns[-1]["text"] == "t10"


def _billing(story, organization, workspace, user, *, linked):
    """A second template whose versions have the same names as Support's,
    with sessions on the same day and models: every v2.4 one failed. With
    ``linked`` the sessions keep the version they linked, as facts built
    now do; without, only the name, as facts built before and as facts of
    spans never linked that sent no template name still do."""
    template = PromptTemplate.objects.create(
        name="Billing", organization=organization, workspace=workspace, created_by=user
    )
    ids = {
        v: str(
            PromptVersion.objects.create(
                original_template=template, template_version=v
            ).id
        )
        for v in ("v2.3", "v2.4")
    }
    units = set()
    for k in range(MODELS):
        at = DAY + timedelta(hours=1, minutes=k)
        for version, outcome in (("v2.3", "resolved"), ("v2.4", "unresolved")):
            attrs = {"prompt_version": version, "model": f"m{k}"}
            if linked:
                attrs[LINKED] = ids[version]
            units.add(_fact(story["project"], story["topic"], at, outcome, attrs))
    return units


def _link_support(story):
    """Support's sessions keep the version they linked, by its name."""
    ids = {"v2.3": story["peers"][0], "v2.4": story["event"]["ref"]}
    for fact in TopicSessionFact.no_workspace_objects.filter(project=story["project"]):
        version = fact.attrs.get("prompt_version")
        if version in ids:
            fact.attrs = {**fact.attrs, LINKED: ids[version]}
            fact.save(update_fields=["attrs"])


def test_another_templates_version_of_the_same_name_is_never_paired(
    pairs_story, organization, workspace, user, monkeypatch
):
    _link_support(pairs_story)
    billing = _billing(pairs_story, organization, workspace, user, linked=True)
    present = set(pairs_story["units"].values())
    run, texts = _loaded(pairs_story, present)
    monkeypatch.setattr(topic_pairs, "_texts", texts)
    found = _compare(pairs_story, run)
    assert found["flips"] == {
        "worse": len(WORSE),
        "better": len(BETTER),
        "same": MODELS - len(WORSE) - len(BETTER),
        "matched_on": "same day, topic and model",
    }
    example = found["example_pair"]
    # The example names the versions, never their ids.
    assert example["before"]["label"] == "v2.3 · Resolved"
    assert example["after"]["label"] == "v2.4 · Unresolved"
    failing = topic_pairs.failing_units(
        pairs_story["project"],
        pairs_story["metric"],
        DAY,
        NEXT,
        pairs_story["event"],
        pairs_story["peers"],
        limit=200,
    )
    units = pairs_story["units"]
    saved = {units[(k, "b")] for k in WORSE} | {pairs_story["unpaired"]}
    assert {item["unit_id"] for item in failing} == saved
    assert not billing & {item["unit_id"] for item in failing}


def test_a_name_two_templates_share_is_on_neither_side_without_the_link(
    pairs_story, organization, workspace, user
):
    run, _ = _loaded(pairs_story, set())
    # While the names are Support's alone, its sessions pair by name.
    assert _compare(pairs_story, run, worse_change=False)["flips"] is not None
    _billing(pairs_story, organization, workspace, user, linked=False)
    found = _compare(pairs_story, run)
    # Sessions that kept only a shared name (old facts, or spans never linked
    # that sent no template name) are on neither side: no pairs, never
    # Billing's failures counted against Support. A known limit, failing
    # closed.
    assert found["flips"] is None
    assert found["pairs_reason"] == pairs.TOO_FEW_PAIRS
    failing = topic_pairs.failing_units(
        pairs_story["project"],
        pairs_story["metric"],
        DAY,
        NEXT,
        pairs_story["event"],
        pairs_story["peers"],
        limit=200,
    )
    assert failing == []


def test_sessions_never_linked_pair_by_their_templates_name(
    pairs_story, organization, workspace, user, monkeypatch
):
    # Support's spans were never linked but named their template.
    for fact in TopicSessionFact.no_workspace_objects.filter(
        project=pairs_story["project"]
    ):
        if fact.attrs.get("prompt_version"):
            fact.attrs = {**fact.attrs, TEMPLATE: "Support"}
            fact.save(update_fields=["attrs"])
    billing = _billing(pairs_story, organization, workspace, user, linked=False)
    present = set(pairs_story["units"].values())
    run, texts = _loaded(pairs_story, present)
    monkeypatch.setattr(topic_pairs, "_texts", texts)
    found = _compare(pairs_story, run)
    # Support's sessions pair as when the names were its own; Billing's,
    # which kept only the shared name, are never paired or saved.
    assert found["flips"] == {
        "worse": len(WORSE),
        "better": len(BETTER),
        "same": MODELS - len(WORSE) - len(BETTER),
        "matched_on": "same day, topic and model",
    }
    assert found["example_pair"]["after"]["label"] == "v2.4 · Unresolved"
    failing = topic_pairs.failing_units(
        pairs_story["project"],
        pairs_story["metric"],
        DAY,
        NEXT,
        pairs_story["event"],
        pairs_story["peers"],
        limit=200,
    )
    units = pairs_story["units"]
    saved = {units[(k, "b")] for k in WORSE} | {pairs_story["unpaired"]}
    assert {item["unit_id"] for item in failing} == saved
    assert not billing & {item["unit_id"] for item in failing}


def _link_guard_agent(project, organization, workspace):
    from simulate.models import AgentDefinition
    from simulate.models.agent_definition import AgentTypeChoices, ProviderCredentials

    return AgentDefinition.no_workspace_objects.create(
        agent_name="Guard Test Agent",
        agent_type=AgentTypeChoices.VOICE,
        inbound=True,
        description="Guard test agent",
        provider=ProviderCredentials.ProviderType.VAPI.value,
        organization=organization,
        workspace=workspace,
        production_project=project,
    )


def test_a_restricted_org_guard_saves_a_dataset_without_a_scenario(
    pairs_story, editor, organization, workspace, monkeypatch, settings
):
    from simulate.models import Scenarios

    settings.RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF = organization.created_at
    project = pairs_story["project"]
    _link_guard_agent(project, organization, workspace)
    saved = _completed(pairs_story)

    run, _ = _loaded(pairs_story, set(pairs_story["units"].values()))
    cell_calls = []
    monkeypatch.setattr(events, "connected_rows", run)
    monkeypatch.setattr(why_actions, "_unit_root_span_ids", lambda *_: ["span-1"])
    monkeypatch.setattr(
        why_actions,
        "create_new_cells",
        lambda *args, **kwargs: cell_calls.append((args, kwargs)),
    )

    response = editor.post(
        "/tracer/why/actions/guard/",
        {"explanation_id": str(saved.pk), "max_sessions": 200},
        format="json",
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    dataset_id = result["dataset_id"]
    assert result["scenario_id"] is None
    assert result["simulate_url"] is None
    assert result["dataset_url"] == f"/dashboard/develop/{dataset_id}?tab=data"
    assert len(cell_calls) == 1
    assert not Scenarios.no_workspace_objects.filter(
        name=result["dataset_name"], organization=organization, deleted=False
    ).exists()


def test_an_unrestricted_org_guard_still_makes_a_scenario(
    pairs_story, editor, organization, workspace, monkeypatch, settings
):
    settings.RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF = None
    project = pairs_story["project"]
    _link_guard_agent(project, organization, workspace)
    saved = _completed(pairs_story)
    scenario_uuid = str(uuid4())

    run, _ = _loaded(pairs_story, set(pairs_story["units"].values()))
    monkeypatch.setattr(events, "connected_rows", run)
    monkeypatch.setattr(why_actions, "_unit_root_span_ids", lambda *_: ["span-1"])
    monkeypatch.setattr(why_actions, "_write_cells_now", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        why_actions.scenario_service,
        "create_scenario",
        lambda **kwargs: {"id": scenario_uuid},
    )

    response = editor.post(
        "/tracer/why/actions/guard/",
        {"explanation_id": str(saved.pk), "max_sessions": 200},
        format="json",
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["scenario_id"] == scenario_uuid
    assert result["simulate_url"] == f"/dashboard/simulate/scenarios/{scenario_uuid}"


def test_a_restricted_org_repeat_guard_does_not_link_an_old_scenario(
    pairs_story, editor, organization, workspace, monkeypatch, settings
):
    from model_hub.models.develop_dataset import Dataset
    from simulate.models import Scenarios

    settings.RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF = organization.created_at
    project = pairs_story["project"]
    agent = _link_guard_agent(project, organization, workspace)
    saved = _completed(pairs_story)

    run, _ = _loaded(pairs_story, set(pairs_story["units"].values()))
    monkeypatch.setattr(events, "connected_rows", run)
    monkeypatch.setattr(why_actions, "_unit_root_span_ids", lambda *_: ["span-1"])

    lead = saved.result["events"][0]
    label = " ".join(str(lead.get("label") or lead["kind"]).split())
    guard_name = f"Guard · {label} · {str(saved.id)[:8]}"[:255]
    Dataset.no_workspace_objects.create(
        name=guard_name,
        organization=organization,
        workspace=workspace,
    )
    Scenarios.no_workspace_objects.create(
        name=guard_name,
        source="Legacy scenario",
        source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )

    response = editor.post(
        "/tracer/why/actions/guard/",
        {"explanation_id": str(saved.pk), "max_sessions": 200},
        format="json",
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["existing"] is True
    assert result["scenario_id"] is None
    assert result["simulate_url"] is None
