"""Prompt and model change events for change explanations: ramps from span
rows, the lookback before the window, the unlinked-span fallback, bounded
reads, lanes not connected or unavailable, and the API's licence and project
scope."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models import prompt_label
from model_hub.models.ai_model import AIModel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.project import Project
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import query_service
from tracer.services.clickhouse.v2.query_builders import why_events as sql
from tracer.services.why import events, explain, lanes, topic_compare
from tracer.services.why.collectors import model, prompt

EVENTS = "/tracer/why/events/"
# The window starts at H0, a whole hour a day ago, so versions created in
# Prompts during the test fall inside it.
H0 = datetime.now(UTC).replace(minute=0, second=0, microsecond=0, tzinfo=None)
H0 -= timedelta(days=1)
H1, H2 = H0 + timedelta(hours=1), H0 + timedelta(hours=2)
EARLIER = H0 - timedelta(hours=5)
DAY = timedelta(days=1)


def prow(hour, n, version_id="", name="", version=""):
    return {
        "hour": hour,
        "version_id": version_id,
        "template_name": name,
        "template_version": version,
        "n": n,
    }


def mrow(hour, model_name, provider, n):
    return {"hour": hour, "model": model_name, "provider": provider, "n": n}


def prompt_reads(rows):
    """Answer the linked statement with linked rows, the unlinked one with
    the rest."""

    def run(query, _params):
        linked = "prompt_version_id IS NOT NULL" in query
        return [row for row in rows if bool(row["version_id"]) == linked]

    return run


def window():
    return H0.replace(tzinfo=UTC), datetime.now(UTC) + timedelta(hours=1)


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


@pytest.mark.django_db
def test_prompt_events_come_from_prompts_and_the_span_attribute(
    observe_project, user, workspace
):
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=workspace,
        created_by=user,
    )
    v1 = PromptVersion.objects.create(original_template=template, template_version="v1")
    v2 = PromptVersion.objects.create(original_template=template, template_version="v2")
    # A draft, a version made before the window and one made after it are
    # not versions created in the window.
    draft = PromptVersion.objects.create(
        original_template=template, template_version="v3", is_draft=True
    )
    old, late = (
        PromptVersion.objects.create(original_template=template, template_version=name)
        for name in ("v0", "v9")
    )
    start, end = window()
    PromptVersion.objects.filter(id=old.id).update(
        created_at=start - timedelta(hours=2)
    )
    PromptVersion.objects.filter(id=late.id).update(created_at=end + timedelta(days=1))
    rows = [
        prow(H0, 10, str(v1.id)),
        prow(H1, 5, str(v1.id)),
        prow(H1, 5, str(v2.id)),
        prow(H2, 8, str(v2.id)),
        prow(H2, 2, name="Billing@eu", version="3"),
        prow(H2, 4),
    ]
    origin, found = prompt.collect(observe_project, start, end, prompt_reads(rows))
    assert origin == "from Prompts"
    by_ref = {event["ref"]: event for event in found}
    moved = by_ref[str(v2.id)]
    assert moved["at"] == H1.replace(tzinfo=UTC)
    # Named as the page names a version; the template's name stays with it.
    assert moved["label"] == "Prompt v2" and moved["origin"] == "from Prompts"
    assert moved["prompt_label"] == "Support v2"
    assert [point["share"] for point in moved["ramp"]] == [0.5, 0.5714]
    fallback = next(event for event in found if event["ref"] == "")
    assert fallback["label"] == "Billing@eu 3"
    assert fallback["origin"] == prompt.FROM_ATTRIBUTE
    # v1 ran from the first hour: only its creation in Prompts is an event.
    assert by_ref[str(v1.id)]["ramp"] is None
    assert not {str(version.id) for version in (draft, old, late)} & set(by_ref)


def snapshot(*lines, parts=True):
    """A prompt config snapshot whose system message holds ``lines``."""
    text = "\n".join(lines)
    content = [{"type": "text", "text": text}] if parts else text
    return {"messages": [{"role": "system", "content": content}]}


@pytest.mark.django_db
def test_a_version_carries_the_lines_it_changed_from_the_one_before(
    observe_project, user, workspace
):
    """The explainer's prompt diff comes from Prompts: the lines a version
    took out of and put into the version made before it in its template."""
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=workspace,
        created_by=user,
    )
    v1 = PromptVersion.objects.create(
        original_template=template,
        template_version="v2.3",
        prompt_config_snapshot=snapshot(
            "You help with refunds.",
            "Only confirm a refund after the refund tool returns issued.",
        ),
    )
    v2 = PromptVersion.objects.create(
        original_template=template,
        template_version="v2.4",
        prompt_config_snapshot=snapshot(
            "You help with refunds.",
            "Confirm the refund once the refund tool replies.",
            parts=False,
        ),
    )
    start, end = window()
    rows = [prow(H0, 10, str(v1.id)), prow(H1, 5, str(v2.id))]
    _, found = prompt.collect(observe_project, start, end, prompt_reads(rows))
    by_ref = {event["ref"]: event for event in found}
    assert by_ref[str(v2.id)]["diff"] == [
        {
            "op": "-",
            "text": "Only confirm a refund after the refund tool returns issued.",
        },
        {"op": "+", "text": "Confirm the refund once the refund tool replies."},
    ]
    # The first version of its template has nothing to compare with.
    assert by_ref[str(v1.id)]["diff"] is None


def test_a_version_diff_lists_only_changed_lines_and_stays_short():
    same = snapshot("a", "b")
    assert prompt.version_diff(same, snapshot("a", "b")) is None
    assert prompt.version_diff(None, {"messages": []}) is None
    longer = snapshot(*[f"line {i}" for i in range(200)])
    diff = prompt.version_diff(snapshot(), longer)
    assert len(diff) == prompt.DIFF_LINES
    assert diff[0] == {"op": "+", "text": "line 0"}
    # A very long line is cut, so a one-line prompt never rides whole.
    [wide] = prompt.version_diff(snapshot("a"), snapshot("x" * 5000))[1:]
    assert len(wide["text"]) == prompt.LINE_CHARS
    assert wide["text"].endswith("…")


@pytest.mark.django_db
def test_versions_of_two_templates_that_would_read_alike_keep_their_names(
    observe_project, user, workspace
):
    versions = {}
    for name in ("Support", "Billing"):
        template = PromptTemplate.objects.create(
            name=name,
            organization=observe_project.organization,
            workspace=workspace,
            created_by=user,
        )
        versions[name] = PromptVersion.objects.create(
            original_template=template, template_version="v2"
        )
    rows = [prow(H0, 4, str(versions["Support"].id))]
    rows.append(prow(H0, 4, str(versions["Billing"].id)))
    _, found = prompt.collect(observe_project, *window(), prompt_reads(rows))
    assert sorted(event["label"] for event in found) == ["Billing v2", "Support v2"]


@pytest.mark.django_db
def test_a_linked_version_prompts_does_not_return_is_still_a_change(
    observe_project, user, workspace
):
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=workspace,
        created_by=user,
    )
    gone = PromptVersion.objects.create(
        original_template=template, template_version="v1"
    )
    PromptTemplate.objects.filter(id=template.id).update(deleted=True)
    missing = str(uuid4())
    rows = [prow(H0, 4), prow(H1, 3, str(gone.id)), prow(H1, 3, missing)]
    origin, found = prompt.collect(observe_project, *window(), prompt_reads(rows))
    assert origin == prompt.FROM_LINK
    assert sorted(event["label"] for event in found) == sorted(
        f"Prompt version {ref}" for ref in (str(gone.id), missing)
    )
    assert {(event["origin"], event["ref"]) for event in found} == {
        (prompt.FROM_LINK, "")
    }


@pytest.mark.django_db
def test_linked_versions_of_another_workspace_are_not_read_from_prompts(
    observe_project, organization, user, monkeypatch
):
    other = Workspace.objects.create(
        name="Other", organization=organization, created_by=user
    )
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=other, created_by=user
    )
    ran = PromptVersion.objects.create(
        original_template=template, template_version="v1"
    )
    PromptVersion.objects.create(original_template=template, template_version="v2")
    label_reads = []
    monkeypatch.setattr(
        prompt, "_label_moves", lambda ids, *_: label_reads.append(set(ids)) or []
    )
    rows = [prow(H0, 4), prow(H1, 4, str(ran.id))]
    origin, found = prompt.collect(observe_project, *window(), prompt_reads(rows))
    # The span still ran a new version, but neither its name nor the other
    # versions and label moves of that template are read.
    assert origin == prompt.FROM_LINK
    assert [(event["label"], event["ref"]) for event in found] == [
        (f"Prompt version {ran.id}", "")
    ]
    assert label_reads == [set()]


@pytest.mark.django_db
def test_templates_without_a_workspace_match_only_the_default_workspace(
    observe_project, organization, user
):
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, created_by=user
    )
    PromptTemplate.no_workspace_objects.filter(id=template.id).update(workspace=None)
    version = PromptVersion.objects.create(
        original_template=template, template_version="v1"
    )
    elsewhere = Project.objects.create(
        name="Elsewhere",
        organization=organization,
        workspace=Workspace.objects.create(
            name="Other", organization=organization, created_by=user
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    rows = [prow(H0, 4), prow(H1, 4, name="Support", version="v1")]
    # The project in the organization's default workspace sees the template.
    origin, found = prompt.collect(observe_project, *window(), prompt_reads(rows))
    assert origin == prompt.FROM_PROMPTS
    assert {event["ref"] for event in found} == {str(version.id)}
    # A project in another workspace does not.
    origin, found = prompt.collect(elsewhere, *window(), prompt_reads(rows))
    assert origin == prompt.FROM_ATTRIBUTE
    assert [(event["label"], event["ref"]) for event in found] == [("Support v1", "")]


def test_a_prompt_lane_with_too_many_versions_is_over_its_budget(monkeypatch):
    monkeypatch.setattr(lanes, "MAX_KEYS", 2)
    rows = [prow(H1, 1, name="Billing", version=str(n)) for n in range(3)]
    # Raised before Prompts is read: this test has no database access.
    with pytest.raises(lanes.TooManyKeys):
        prompt.collect(Project(), *window(), prompt_reads(rows))


@pytest.mark.django_db
def test_prompt_reads_start_a_lookback_before_the_window(observe_project):
    reads = []

    def run(query, params):
        reads.append(params["start"])
        return []

    start, end = window()
    assert prompt.collect(observe_project, start, end, run) == ("", [])
    assert reads == [H0 - lanes.LOOKBACK] * 2


@pytest.mark.django_db
def test_unlinked_spans_alone_still_connect_the_prompt_lane(observe_project):
    rows = [prow(H0, 4), prow(H1, 6, name="Billing", version="3")]
    origin, found = prompt.collect(observe_project, *window(), prompt_reads(rows))
    assert origin == prompt.FROM_ATTRIBUTE
    assert [event["label"] for event in found] == ["Billing 3"]


@pytest.mark.django_db
def test_a_version_whose_spans_lose_their_link_is_not_a_new_prompt(
    observe_project, user, workspace
):
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=workspace,
        created_by=user,
    )
    v1 = PromptVersion.objects.create(original_template=template, template_version="v1")
    rows = [prow(H0, 10, str(v1.id)), prow(H1, 10, name="Support", version="v1")]
    origin, found = prompt.collect(observe_project, *window(), prompt_reads(rows))
    assert origin == prompt.FROM_PROMPTS
    assert all(event["ramp"] is None for event in found)


@pytest.mark.django_db
def test_a_pair_two_visible_templates_share_is_no_version_of_either(
    observe_project, user, workspace
):
    start, end = window()
    twins = []
    for _ in range(2):
        template = PromptTemplate.objects.create(
            name="Support",
            organization=observe_project.organization,
            workspace=workspace,
            created_by=user,
        )
        twins.append(
            PromptVersion.objects.create(
                original_template=template, template_version="v2"
            )
        )
    PromptVersion.objects.filter(id__in=[v.id for v in twins]).update(
        created_at=start - timedelta(days=2)
    )
    rows = [prow(H0, 4), prow(H1, 6, name="Support", version="v2")]
    _, found = prompt.collect(observe_project, start, end, prompt_reads(rows))
    assert [(event["label"], event["ref"]) for event in found] == [("Support v2", "")]
    # The topic compare resolves the pair by the same rule: to neither.
    sep = topic_compare.TEMPLATE_SEP
    for version in twins:
        got, _ = topic_compare.prompt_values(observe_project, str(version.id), [])
        assert f"Support{sep}v2" not in got


@pytest.mark.django_db
def test_unlinked_spans_match_only_live_templates_of_their_workspace(
    observe_project, organization, user, workspace
):
    other = Workspace.objects.create(
        name="Other", organization=organization, created_by=user
    )
    for name, owner in (("Support", other), ("Billing", workspace)):
        template = PromptTemplate.objects.create(
            name=name, organization=organization, workspace=owner, created_by=user
        )
        PromptVersion.objects.create(original_template=template, template_version="v1")
    PromptTemplate.objects.filter(name="Billing").update(deleted=True)
    rows = [
        prow(H0, 4),
        prow(H1, 3, name="Support", version="v1"),
        prow(H1, 3, name="Billing", version="v1"),
    ]
    origin, found = prompt.collect(observe_project, *window(), prompt_reads(rows))
    assert origin == prompt.FROM_ATTRIBUTE
    assert sorted(event["label"] for event in found) == ["Billing v1", "Support v1"]
    assert {event["origin"] for event in found} == {prompt.FROM_ATTRIBUTE}


def test_label_moves_are_skipped_without_the_label_history_model(monkeypatch):
    monkeypatch.delattr(prompt_label, "PromptLabelEvent", raising=False)
    assert prompt._label_moves({1}, *window()) == []


def test_label_moves_are_read_when_the_label_history_model_is_installed(
    monkeypatch,
):
    def move(action):
        return SimpleNamespace(
            pk=action,
            at=H1,
            action=action,
            label=SimpleNamespace(name="Production"),
            version=SimpleNamespace(template_version="v2"),
            version_id="ver-2",
        )

    class History:
        class objects:
            @staticmethod
            def filter(**kwargs):
                assert kwargs["version__original_template_id__in"] == {1}
                moves = [move("move"), move("remove")]
                return SimpleNamespace(select_related=lambda *_: moves)

    monkeypatch.setattr(prompt_label, "PromptLabelEvent", History, raising=False)
    found = prompt._label_moves({1}, *window())
    assert [event["label"] for event in found] == [
        "Production → v2",
        "Production removed from v2",
    ]
    assert found[0]["ref"] == "ver-2" and found[0]["at"] == H1.replace(tzinfo=UTC)


def test_a_label_move_says_who_made_it(monkeypatch):
    def move(pk, actor=None, kind="user"):
        return SimpleNamespace(
            pk=pk,
            at=H1,
            action="move",
            label=SimpleNamespace(name="Production"),
            version=SimpleNamespace(template_version="v2"),
            version_id="ver-2",
            actor=actor,
            actor_kind=kind,
        )

    moves = [
        move("a", SimpleNamespace(name="Ana Ruiz")),
        move("b", None, "system_key"),
        # The person was removed since: no one is named.
        move("c", None),
    ]

    class History:
        class objects:
            @staticmethod
            def filter(**kwargs):
                return SimpleNamespace(select_related=lambda *_: moves)

    monkeypatch.setattr(prompt_label, "PromptLabelEvent", History, raising=False)
    found = prompt._label_moves({1}, *window())
    assert [event["origin"] for event in found] == [
        "from Prompts, by Ana Ruiz",
        "from Prompts, by a system API key",
        "from Prompts",
    ]


def test_a_new_model_is_an_event_with_its_hourly_share():
    rows = [
        mrow(H0, "gpt-4o", "openai", 10),
        mrow(H1, "gpt-4o", "openai", 6),
        mrow(H1, "claude-x", "anthropic", 4),
    ]
    origin, found = model.collect(Project(), *window(), lambda *_: rows)
    assert origin == model.FROM_SPANS
    assert [(e["label"], e["ramp"][0]["share"]) for e in found] == [
        ("anthropic/claude-x", 0.4)
    ]


def srow(hour, n, stt="", tts=""):
    """A row of the voice calls' speech-model read."""
    return {
        "hour": hour,
        "stt": stt,
        "stt_provider": "deepgram" if stt else "",
        "tts": tts,
        "tts_provider": "",
        "n": n,
    }


def speech_reads(llm, speech):
    """Answers the LLM models' read with ``llm``, the speech read with
    ``speech``."""

    def run(query, _params):
        return speech if "gen_ai" in str(_params.get("stt_model", "")) else llm

    return run


def test_a_new_speech_to_text_model_is_a_model_event():
    llm = [mrow(H0, "gpt-4o", "openai", 10), mrow(H1, "gpt-4o", "openai", 10)]
    speech = [
        srow(EARLIER, 10, stt="nova-3", tts="aura-2"),
        srow(H0, 10, stt="nova-3", tts="aura-2"),
        srow(H1, 6, stt="nova-3", tts="aura-2"),
        srow(H1, 4, stt="nova-3-medical", tts="aura-2"),
    ]
    origin, found = model.collect(Project(), *window(), speech_reads(llm, speech))
    # The LLM spans name the lane's origin; the speech model keeps its own.
    assert origin == model.FROM_SPANS
    assert [(e["label"], e["ramp"][0]["share"], e["origin"]) for e in found] == [
        ("nova-3-medical", 0.4, model.FROM_STT)
    ]
    event = found[0]
    assert event["ref"] == "deepgram/nova-3-medical"
    assert event["diff"]["part"] == model.STT
    assert model.is_speech(event)
    # A speech model is no trace's LLM model: it is never compared.
    from tracer.services.why import explanations

    assert not explanations._comparable(event)
    assert not explanations._named_version(event)


def test_a_speech_model_that_takes_anothers_place_is_one_change():
    """A voice agent moved from one speech-to-text model to another between
    two hours: named by both, as an LLM model's switch is, so the charts mark
    its day, and still never compared as one. The voice stayed."""
    from tracer.services.why import explanations

    first = H0 - timedelta(days=10)
    speech = [
        srow(
            first + timedelta(hours=hour),
            10,
            stt="nova-2" if hour < 150 else "nova-3",
            tts="aura-2",
        )
        for hour in range(240)
    ]
    start = first.replace(tzinfo=UTC)
    _, [event] = model.collect(
        Project(), start + 3 * DAY, start + 10 * DAY, speech_reads([], speech)
    )
    assert event["label"] == "nova-2 → nova-3"
    assert event["at"] == start + timedelta(hours=150)
    assert event["diff"] == {
        "part": model.STT,
        "words": "speech-to-text",
        "replaces": "deepgram/nova-2",
        "model": "deepgram/nova-3",
    }
    assert model.is_speech(event) and not explanations._comparable(event)


def test_voice_calls_alone_connect_the_model_lane():
    speech = [srow(EARLIER, 5, tts="aura-2"), srow(H1, 5, tts="aura-2")]
    origin, found = model.collect(Project(), *window(), speech_reads([], speech))
    assert (origin, found) == (model.FROM_TTS, [])


def test_a_speech_read_over_budget_leaves_the_llm_models():
    rows = [mrow(H0, "gpt-4o", "openai", 10), mrow(H1, "claude-x", "anthropic", 4)]

    def run(query, params):
        if "stt_model" in params:
            raise ReadDeadlineExceeded("speech read")
        return rows

    origin, found = model.collect(Project(), *window(), run)
    assert origin == model.FROM_SPANS
    assert [e["label"] for e in found] == ["anthropic/claude-x"]


def test_a_speech_read_over_budget_is_reported_partial_not_dropped():
    rows = [mrow(H0, "gpt-4o", "openai", 10), mrow(H1, "claude-x", "anthropic", 4)]

    def run(query, params):
        if "stt_model" in params:
            raise ReadDeadlineExceeded("speech read")
        return rows

    partial: set[str] = set()
    model.collect(Project(), *window(), run, partial=partial)
    assert partial == {model.SPEECH_PART}
    # The events read answers with the LLM models, the lane connected, and
    # names the speech part it could not check.
    result = events.collect(Project(), *window(), kinds={"model"}, run=run)
    assert result["unchecked"] == ["speech"]
    assert [row["state"] for row in result["sources"]] == [lanes.CONNECTED]
    assert [event["label"] for event in result["events"]] == ["anthropic/claude-x"]
    # A speech read that answers leaves nothing unchecked.
    whole = events.collect(Project(), *window(), kinds={"model"}, run=lambda *_: rows)
    assert whole["unchecked"] == []


def test_the_speech_read_runs_for_every_project():
    """Nothing says a project has no voice span but the read itself: it runs
    for a project whose LLM spans alone answer, too."""
    reads = []

    def run(query, params):
        reads.append("stt_model" in params)
        return [] if "stt_model" in params else [mrow(H0, "gpt-4o", "openai", 10)]

    project = Project(id=uuid4(), organization_id=uuid4(), workspace_id=uuid4())
    partial: set[str] = set()
    origin, _ = model.collect(project, *window(), run, partial=partial)
    assert (origin, reads, partial) == (model.FROM_SPANS, [False, True], set())


def test_the_speech_read_is_bounded_and_binds_its_attribute_names():
    start = datetime(2026, 11, 1, tzinfo=UTC)
    query, params = sql.speech_ramp_query("p1", start, start + timedelta(days=7))
    for bound in (
        "project_id = %(project_id)s",
        "< %(end)s",
        # Granules are skipped by the bloom filter on mapKeys(attrs_string);
        # the test itself reads only the key array.
        "indexHint(has(mapKeys(attrs_string), %(stt_model)s))",
        "indexHint(has(mapKeys(attrs_string), %(tts_model)s))",
        "has(attrs_string.keys, %(stt_model)s)",
        "max_bytes_to_read = %(read_bytes)s",
        "result_overflow_mode = 'throw'",
    ):
        assert bound in query
    assert params["stt_model"] == "gen_ai.voice.stt.model"
    assert params["tts_model"] == "gen_ai.voice.tts.model"
    assert "gen_ai.voice" not in query


# Whether a model has stopped depends on the weekday it was last used, so its
# rows start on the same one whenever the tests run.
SATURDAY = datetime(2026, 10, 31)


def _served(days, *runs, base=20):
    """Hourly rows over ``days`` from SATURDAY: ``base`` calls an hour of one
    model throughout, and each ``(model, n, from hour, to hour)`` run."""
    first = SATURDAY
    rows = [
        mrow(first + timedelta(hours=hour), "gpt-3.5", "openai", base)
        for hour in range(24 * days)
    ]
    for name, n, since, until in runs:
        rows += [
            mrow(first + timedelta(hours=hour), name, "openai", n)
            for hour in range(since, until)
        ]
    return first.replace(tzinfo=UTC), rows


def _model_events(rows, start, end):
    _, found = model.collect(Project(), start, end, lambda *_: rows)
    return [(e["label"], e["at"], e["ref"], bool(e["ramp"])) for e in found]


def test_a_model_that_stops_being_used_is_an_event():
    # gpt-4 answers from before the window until hour 100, then never again.
    first, rows = _served(10, ("gpt-4", 5, 0, 101))
    start = first + timedelta(days=3)

    found = _model_events(rows, start, first + timedelta(days=10))

    # At the last hour it answered in, with nothing to compare it by.
    last = first + timedelta(hours=100)
    assert found == [("Last use of openai/gpt-4", last, "", False)]
    # Read before the day is over, whether it stopped is not known yet.
    early = [row for row in rows if row["hour"] < last.replace(tzinfo=None) + DAY]
    assert _model_events(early, start, last + DAY) == []


def test_a_model_used_again_after_it_stopped_is_an_event():
    # Off for two days, then back for a day and gone again.
    first, rows = _served(12, ("gpt-4", 5, 0, 120), ("gpt-4", 5, 168, 192))
    start = first + timedelta(days=6)

    found = _model_events(rows, start, first + timedelta(days=12))

    assert found == [
        ("Return to openai/gpt-4", first + timedelta(hours=168), "openai/gpt-4", True),
        ("Last use of openai/gpt-4", first + timedelta(hours=191), "", False),
    ]


def test_a_quiet_or_a_regular_model_never_stops():
    def events_of(days, *runs, base=20):
        first, rows = _served(days, *runs, base=base)
        return _model_events(rows, first + 2 * DAY, first + days * DAY)

    # One call in a hundred is too small to miss.
    assert events_of(10, ("rare", 1, 0, 100), base=99) == []
    # Nights off, and a batch every third day, are how the project uses it.
    by_day = [("day", 5, 24 * d + 8, 24 * d + 18) for d in range(12)]
    assert events_of(12, *by_day) == []
    batches = [("batch", 5, 72 * d, 72 * d + 6) for d in range(4)]
    assert events_of(12, *batches) == []


def _work_days(until, since=8):
    """A model's runs on the weekdays of the first ``until`` days, ten hours a
    day from ``since`` (UTC)."""
    return [
        ("work", 5, 24 * day + since, 24 * day + since + 10)
        for day in range(until)
        if (SATURDAY + day * DAY).weekday() < 5
    ]


# Office hours in Europe, on the American west coast and in East Asia, where
# Monday morning is still Sunday in UTC.
@pytest.mark.parametrize("since", [8, 16, -1])
@pytest.mark.parametrize("days", [1, 7])
def test_a_model_used_on_weekdays_only_has_not_stopped_at_the_weekend(days, since):
    first, rows = _served(28, *_work_days(28, since))

    # Whatever day the window starts, also with two of its weeks read, or one.
    for day in range(7, 29 - days):
        start, end = first + day * DAY, first + (day + days) * DAY
        read = [
            row
            for row in rows
            if start - lanes.LOOKBACK <= row["hour"].replace(tzinfo=UTC) < end
        ]
        assert _model_events(read, start, end) == [], start


def test_a_model_that_stops_on_a_friday_is_named_by_how_it_was_used():
    friday = SATURDAY + timedelta(days=13, hours=17)

    def events_on(end, *runs):
        first, rows = _served(17, *runs)
        rows = [row for row in rows if row["hour"] < end]
        start = first + 7 * DAY
        return _model_events(rows, start, end.replace(tzinfo=UTC))

    gone = [("Last use of openai/work", friday.replace(tzinfo=UTC), "", False)]
    # One used every day is missed the day after.
    every_day = ("work", 5, 0, 24 * 13 + 18)
    assert events_on(friday + timedelta(hours=25), every_day) == gone
    # One used on weekdays once Monday went by without it.
    monday = SATURDAY + 16 * DAY
    assert events_on(monday + timedelta(hours=8), *_work_days(14)) == []
    assert events_on(monday + timedelta(hours=18), *_work_days(14)) == gone


def test_a_model_that_took_a_weekday_models_place_on_a_friday_is_a_switch():
    """Before Monday nobody can say a model used on weekdays has stopped, but
    one that took over from it at noon on the Friday says so. One that only
    starts at the weekend, while it rests, does not."""
    friday, sunday = SATURDAY + 13 * DAY, SATURDAY + 15 * DAY

    def events_of(*runs):
        first, rows = _served(16, *_work_days(13), ("work", 5, 13 * 24 + 8, *runs[0]))
        first, more = _served(16, *runs[1:], base=0)
        read = [row for row in [*rows, *more] if row["hour"] < sunday]
        found = _changes(read, first + 7 * DAY, sunday.replace(tzinfo=UTC))
        return [(label, at) for label, at, _, _ in found]

    noon = friday + timedelta(hours=12)
    took_over = ("next", 5, 13 * 24 + 12, 13 * 24 + 18)
    assert events_of((13 * 24 + 12,), took_over) == [
        ("work → next", noon.replace(tzinfo=UTC))
    ]
    saturday = friday + timedelta(days=1, hours=8)
    weekend = ("batch", 5, 14 * 24 + 8, 14 * 24 + 18)
    assert events_of((13 * 24 + 18,), weekend) == [
        ("openai/batch", saturday.replace(tzinfo=UTC))
    ]


@pytest.mark.parametrize("calls, stopped", [(30, False), (60, True)])
def test_a_model_has_stopped_once_its_absence_is_no_accident(calls, stopped):
    # A tenth of the calls for three days, then ``calls`` more calls a day
    # later, none of them its own: 30 can miss it by chance, 60 can not.
    first, rows = _served(3, ("gpt-4", 2, 0, 72), base=18)
    hour = first.replace(tzinfo=None) + timedelta(hours=98)
    rows.append(mrow(hour, "gpt-3.5", "openai", calls))

    found = _model_events(rows, first + 2 * DAY, first + 5 * DAY)

    last = first + timedelta(hours=71)
    gone = [("Last use of openai/gpt-4", last, "", False)]
    assert found == (gone if stopped else [])


def test_a_release_is_not_folded_into_a_model_that_stopped():
    at = H0.replace(tzinfo=UTC)
    stop = lanes.event(
        "model", "stopped:openai/gpt-4", at, "Last use of openai/gpt-4", ""
    )
    stop["diff"] = {"change": model.STOPPED, "model": "openai/gpt-4"}
    release = lanes.event("agent", "r", at, "v1.9", events.agent.FROM_MARKERS, "r")
    meta = {"r": {"component": "model", "current": "gpt-4"}}

    kept = events.fold_releases([stop, release], lambda refs: meta)

    assert [event["label"] for event in kept] == [stop["label"], "v1.9"]


def _switch_rows(*runs):
    """Rows from SATURDAY on in which only the given ``(model, provider, n,
    from hour, to hour)`` runs answer."""
    first = SATURDAY
    rows = [
        mrow(first + timedelta(hours=hour), name, provider, n)
        for name, provider, n, since, until in runs
        for hour in range(since, until)
    ]
    return first.replace(tzinfo=UTC), rows


def _changes(rows, start, end):
    _, found = model.collect(Project(), start, end, lambda *_: rows)
    return [(e["label"], e["at"], e["ref"], e["diff"]) for e in found]


@pytest.mark.parametrize(
    "gone, came",
    # One hour after the other, both in the hours a rollout takes, and over a
    # weekend in which nothing ran.
    [(150, 150), (160, 150), (120, 180)],
)
def test_a_model_that_takes_anothers_place_is_one_change(gone, came):
    first, rows = _switch_rows(
        ("gpt-4o", "openai", 20, 0, gone), ("gpt-5.1", "openai", 18, came, 240)
    )

    found = _changes(rows, first + 3 * DAY, first + 10 * DAY)

    assert found == [
        (
            "gpt-4o → gpt-5.1",
            first + timedelta(hours=came),
            "openai/gpt-5.1",
            {"replaces": "openai/gpt-4o", "model": "openai/gpt-5.1"},
        )
    ]


def test_the_model_replaced_just_before_the_window_is_still_named():
    first, rows = _switch_rows(
        ("gpt-4o", "openai", 20, 0, 100), ("claude-5", "anthropic", 20, 100, 240)
    )
    start = first + timedelta(hours=100)

    found = _changes(rows, start, first + 10 * DAY)

    assert [label for label, *_ in found] == ["openai/gpt-4o → anthropic/claude-5"]


def test_a_small_model_that_ends_as_a_large_one_starts_is_no_switch():
    # The large model takes over from the large one; the small one's end is a
    # change of its own.
    first, rows = _switch_rows(
        ("gpt-4o", "openai", 19, 0, 150),
        ("tiny", "openai", 1, 0, 149),
        ("gpt-5.1", "openai", 20, 150, 240),
    )

    found = _changes(rows, first + 3 * DAY, first + 10 * DAY)

    assert [label for label, *_ in found] == [
        "Last use of openai/tiny",
        "gpt-4o → gpt-5.1",
    ]


def test_a_stopped_model_names_the_running_one_that_took_on_its_calls():
    def named(*runs):
        first, rows = _switch_rows(("gpt-4o", "openai", 20, 0, 150), *runs)
        found = _changes(rows, first + 3 * DAY, first + 10 * DAY)
        return [(label, ref, diff) for label, _, ref, diff in found]

    stopped = {"change": model.STOPPED, "model": "openai/gpt-4o"}
    # A model already in use answers the stopped one's calls as well.
    both = [("tiny", "openai", 30, 0, 150), ("tiny", "openai", 50, 150, 240)]
    assert named(*both) == [("gpt-4o → tiny", "", stopped)]
    # Its calls did not go anywhere the rows show, though the share of the
    # model that is left rises to all of them.
    alone = [("tiny", "openai", 30, 0, 240)]
    assert named(*alone) == [("Last use of openai/gpt-4o", "", stopped)]
    # A rise that a much larger model shows on any day says nothing.
    large = [("big", "openai", 900, 0, 150), ("big", "openai", 960, 150, 240)]
    first, rows = _switch_rows(("gpt-4o", "openai", 60, 0, 150), *large)
    found = _changes(rows, first + 3 * DAY, first + 10 * DAY)
    assert [label for label, *_ in found] == ["Last use of openai/gpt-4o"]


@pytest.mark.parametrize("before, after", [("openai", ""), ("", "openai")])
def test_a_model_whose_spans_lose_or_gain_the_provider_has_not_changed(before, after):
    first, rows = _switch_rows(
        ("gpt-5.1-mini", before, 20, 0, 150), ("gpt-5.1-mini", after, 18, 150, 240)
    )

    assert _changes(rows, first + 3 * DAY, first + 10 * DAY) == []


def test_a_model_two_providers_serve_keeps_its_bare_name():
    first, rows = _switch_rows(
        ("gpt-4o", "openai", 20, 0, 240),
        ("gpt-4o", "azure", 20, 0, 240),
        ("gpt-4o", "", 20, 150, 240),
    )

    found = _changes(rows, first + 3 * DAY, first + 10 * DAY)

    assert [(label, ref) for label, _, ref, _ in found] == [("gpt-4o", "gpt-4o")]


def test_a_speech_model_that_loses_its_provider_is_no_new_one():
    first = SATURDAY
    speech = [
        {**srow(first + timedelta(hours=hour), 10, stt="nova-3"), "stt_provider": who}
        for hour in range(240)
        for who in ("deepgram" if hour < 150 else "",)
    ]
    start = first.replace(tzinfo=UTC) + 3 * DAY

    origin, found = model.collect(
        Project(), start, start + 7 * DAY, speech_reads([], speech)
    )

    assert (origin, found) == (model.FROM_STT, [])


def test_going_back_to_the_model_before_names_both():
    # Two days on the new one, then back.
    first, rows = _switch_rows(
        ("gpt-4o", "openai", 20, 0, 100),
        ("gpt-5.1", "openai", 20, 100, 148),
        ("gpt-4o", "openai", 20, 148, 240),
    )

    found = _changes(rows, first + 3 * DAY, first + 10 * DAY)

    assert [(label, diff["replaces"]) for label, _, _, diff in found] == [
        ("gpt-4o → gpt-5.1", "openai/gpt-4o"),
        ("gpt-5.1 → gpt-4o", "openai/gpt-5.1"),
    ]
    assert found[1][3]["change"] == model.BACK


def test_a_release_still_names_the_new_model_of_a_switch():
    at = H0.replace(tzinfo=UTC)
    ref = "openai/gpt-5.1"
    switch = lanes.event("model", ref, at, "gpt-4o → gpt-5.1", model.FROM_SPANS, ref)
    switch["diff"] = {"replaces": "openai/gpt-4o", "model": ref}
    release = lanes.event("agent", "r", at, ref, events.agent.FROM_MARKERS, "r")

    [kept] = events.fold_releases([switch, release])

    assert kept["label"] == "gpt-4o → gpt-5.1"
    assert kept[explain.FOLDED]["id"] == release["id"]


def test_a_model_that_ran_in_the_lookback_is_not_new():
    reads = []

    def run(rows):
        def read(_query, params):
            reads.append(params["start"])
            return rows

        return read

    # Quiet in the window's first hour, but it served before the window.
    seen_before = [
        mrow(EARLIER, "gpt-4o", "openai", 3),
        mrow(EARLIER, "claude-x", "anthropic", 1),
        mrow(H0, "gpt-4o", "openai", 3),
        mrow(H1, "gpt-4o", "openai", 2),
        mrow(H1, "claude-x", "anthropic", 1),
    ]
    assert model.collect(Project(), *window(), run(seen_before))[1] == []
    # The LLM models' ramp and the voice calls' speech models' ramp.
    assert reads == [H0 - lanes.LOOKBACK] * 2
    # With earlier spans that never named it, a model new in the window's
    # first hour is a change.
    new_at_start = [
        mrow(EARLIER, "gpt-4o", "openai", 3),
        mrow(H0, "gpt-4o", "openai", 2),
        mrow(H0, "claude-x", "anthropic", 1),
    ]
    found = model.collect(Project(), *window(), run(new_at_start))[1]
    assert [(e["label"], e["at"]) for e in found] == [
        ("anthropic/claude-x", H0.replace(tzinfo=UTC))
    ]


def _two_months(*, late=False):
    """60 days after a lookback: gpt-4 answers until five hours before their
    middle, and gpt-5 from ten days before their end. ``late``: the store
    can't read the second month."""
    first, rows = _served(67, ("gpt-4", 5, 0, 24 * 37 - 4), ("gpt-5", 5, 24 * 57, 1608))
    reads = []

    def run(query, params):
        since, until = params["start"], params["end"]
        reads.append(until - since)
        if "prompt_version_id" in query:
            return []
        if late and until.replace(tzinfo=UTC) == first + 67 * DAY:
            raise ReadDeadlineExceeded("budget")
        return [row for row in rows if since <= row["hour"] < until]

    return first + 7 * DAY, first + 67 * DAY, run, reads


def test_two_months_are_read_in_parts_and_miss_no_change():
    start, end, run, reads = _two_months()
    asked = {"kinds": {"model"}, "run": run}

    whole = events.collect(Project(), start, end, **asked)
    assert [(e["label"], e["at"]) for e in whole["events"]] == [
        ("Last use of openai/gpt-4", start + 30 * DAY - timedelta(hours=5)),
        ("openai/gpt-5", start + 50 * DAY),
    ]
    reads.clear()
    parts = events.collect(Project(), start, end, longest=31 * DAY, **asked)

    assert parts == whole
    # Never more than a month, its lookback and the days around a part.
    assert reads == [lanes.LOOKBACK + 30 * DAY + events.AROUND] * 4
    # A window that one read covers is read once.
    reads.clear()
    events.collect(Project(), end - 31 * DAY, end, longest=31 * DAY, **asked)
    assert len(reads) == 2


def test_a_lane_that_cannot_read_every_part_is_unavailable(monkeypatch):
    start, end, run, _ = _two_months(late=True)
    asked = {"kinds": {"model", "prompt"}, "longest": 31 * DAY}

    found = events.collect(Project(), start, end, run=run, **asked)

    states = {row["source"]: row["state"] for row in found["sources"]}
    assert states == {"prompt": lanes.NOT_CONNECTED, "model": lanes.UNAVAILABLE}
    assert found["events"] == []
    # Nor one whose later parts there is no time left for.
    start, end, run, _ = _two_months()
    monkeypatch.setattr(events, "PARTS_WITHIN_S", -1.0)
    with pytest.raises(ReadDeadlineExceeded):
        events.collect(
            Project(), start, end, kinds={"model"}, run=run, longest=DAY * 31
        )


# The agent lane reads release markers from Postgres, so lane-wide reads need
# the database even for a project that has no rows.
@pytest.mark.django_db
def test_lanes_without_data_or_a_collector_are_not_connected():
    result = events.collect(Project(), *window(), run=lambda *_: [])
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert len(states) == 8 and set(states.values()) == {"not_connected"}
    only = events.collect(Project(), *window(), kinds={"model"}, run=lambda *_: [])
    assert [row["source"] for row in only["sources"]] == ["model"]


@pytest.mark.django_db
def test_a_lane_over_its_read_budget_is_unavailable_and_the_others_answer():
    def run(query, _params):
        if "prompt_version_id" in query:
            raise ReadDeadlineExceeded("budget")
        return [mrow(H0, "gpt-4o", "openai", 2), mrow(H1, "claude-x", "", 2)]

    result = events.collect(Project(), *window(), run=run)
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["prompt"] == lanes.UNAVAILABLE
    assert states["model"] == lanes.CONNECTED
    assert [event["label"] for event in result["events"]] == ["claude-x"]
    with pytest.raises(ReadDeadlineExceeded):
        events.collect(Project(), *window(), kinds={"prompt"}, run=run)


@pytest.mark.django_db
def test_every_lane_reads_the_same_whole_hours(observe_project, user, workspace):
    start = (H0 + timedelta(minutes=20)).replace(tzinfo=UTC)
    end = (H2 + timedelta(minutes=5)).replace(tzinfo=UTC)
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=workspace,
        created_by=user,
    )
    v1 = PromptVersion.objects.create(original_template=template, template_version="v1")
    v2 = PromptVersion.objects.create(original_template=template, template_version="v2")
    made = (H0 + timedelta(minutes=5)).replace(tzinfo=UTC)
    PromptVersion.objects.filter(id=v2.id).update(created_at=made)
    reads = []

    def run(query, params):
        reads.append((params["start"], params["end"]))
        if "prompt_version_id IS NOT NULL" in query:
            return [prow(EARLIER, 4, str(v1.id)), prow(H0, 4, str(v1.id))]
        if "model, provider" in query:
            return [mrow(EARLIER, "gpt-4o", "openai", 4), mrow(H0, "claude-x", "", 4)]
        return []

    found = events.collect(observe_project, start, end, run=run)["events"]
    assert set(reads) == {(H0 - lanes.LOOKBACK, H2 + timedelta(hours=1))}
    # The partial first hour belongs to the window in both lanes: a model
    # first seen in it is new, and a version made in it is reported.
    assert [(event["kind"], event["at"]) for event in found] == [
        ("model", H0.replace(tzinfo=UTC)),
        ("prompt", made),
    ]
    assert events.whole_hours(start, end.replace(minute=0))[1] == end.replace(minute=0)


@pytest.mark.django_db
def test_events_of_every_lane_come_in_time_order(observe_project):
    def run(query, _params):
        if "prompt_version_id IS NOT NULL" in query:
            return []
        if "prompt_version_id" in query:
            return [prow(H0, 4), prow(H2, 4, name="Billing", version="3")]
        if "model, provider" in query:
            return [mrow(H0, "gpt-4o", "openai", 4), mrow(H1, "claude-x", "", 4)]
        return []

    found = events.collect(observe_project, *window(), run=run)["events"]
    # The prompt lane is collected first, but its event is the later one.
    assert [(event["kind"], event["at"]) for event in found] == [
        ("model", H1.replace(tzinfo=UTC)),
        ("prompt", H2.replace(tzinfo=UTC)),
    ]


def test_a_key_below_the_minimum_share_is_not_a_change():
    rows = [
        mrow(H0, "gpt-4o", "openai", 100),
        mrow(H1, "gpt-4o", "openai", 99),
        mrow(H1, "tiny", "", 1),
        mrow(H1, "mini", "", 1),
        mrow(H2, "gpt-4o", "openai", 9),
        mrow(H2, "mini", "", 1),
    ]
    found = lanes.appeared(rows, model._key, window()[0])
    # "tiny" never reaches 5% of an hour; "mini" does in its second hour, and
    # its change starts at its first.
    assert [(key, first) for key, first, _ in found] == [
        ("mini", H1.replace(tzinfo=UTC))
    ]
    assert [point["share"] for point in found[0][2]] == [0.0099, 0.1]


@pytest.mark.django_db
def test_a_lane_with_too_many_new_keys_is_over_its_budget(monkeypatch):
    monkeypatch.setattr(lanes, "MAX_NEW_KEYS", 2)
    rows = [mrow(H0, "gpt-4o", "openai", 3)]
    rows += [mrow(H1, name, "", 1) for name in ("a", "b")]
    assert len(lanes.appeared(rows, model._key, window()[0])) == 2
    rows.append(mrow(H1, "c", "", 1))
    with pytest.raises(lanes.TooManyKeys):
        lanes.appeared(rows, model._key, window()[0])

    def run(query, _params):
        return [] if "prompt_version_id" in query else rows

    result = events.collect(Project(), *window(), run=run)
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["model"] == lanes.UNAVAILABLE and result["events"] == []


@pytest.mark.parametrize(
    "enabled, per_query, rows",
    [(True, True, [{"n": 1}]), (False, True, []), (True, False, [])],
)
def test_reads_run_on_the_direct_write_cluster_with_their_cap(
    monkeypatch, enabled, per_query, rows
):
    caps = []

    class Service:
        def __init__(self):
            self.ch_client = SimpleNamespace(
                is_enabled=enabled, is_configured=True, is_available=True
            )
            self.supports_per_query_read_settings = per_query

        def execute_ch_query(self, query, params, server_execution_cap_ms):
            caps.append(server_execution_cap_ms)
            return SimpleNamespace(data=[{"n": 1}])

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    assert events.clickhouse_rows("SELECT 1", {}) == rows
    assert caps == ([events.READ_CAP_MS] if rows else [])


def test_a_read_inside_read_cap_gets_that_cap_and_only_there(monkeypatch):
    caps = []

    class Service:
        def __init__(self):
            self.ch_client = SimpleNamespace(
                is_enabled=True, is_configured=True, is_available=True
            )
            self.supports_per_query_read_settings = True

        def execute_ch_query(self, query, params, server_execution_cap_ms):
            caps.append(server_execution_cap_ms)
            return SimpleNamespace(data=[])

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    with events.read_cap(55_000):
        events.connected_rows("SELECT 1", {})
        assert events.read_cap_ms() == 55_000
    events.connected_rows("SELECT 1", {})
    # The block gives its cap back even when its read raises.
    with pytest.raises(RuntimeError), events.read_cap(1):
        raise RuntimeError
    assert caps == [55_000, events.READ_CAP_MS]
    assert events.read_cap_ms() == events.READ_CAP_MS


@pytest.mark.parametrize(
    "build", [sql.prompt_linked_query, sql.prompt_unlinked_query, sql.model_ramp_query]
)
def test_ramp_reads_are_bounded_by_project_window_and_llm_spans(build):
    start = datetime(2026, 11, 1, tzinfo=UTC)
    query, params = build("p1", start, start + timedelta(days=7))
    for bound in (
        "project_id = %(project_id)s",
        "< %(end)s",
        "observation_type = 'llm'",
        "max_bytes_to_read = %(read_bytes)s",
        "result_overflow_mode = 'throw'",
    ):
        assert bound in query
    assert params["start"] == datetime(2026, 11, 1) and params["project_id"] == "p1"


def released(name, at, ref="m1"):
    return lanes.event("agent", f"{name}:{ref}", at, name, "from release markers", ref)


def changed(kind, label, at):
    return lanes.event(kind, label, at, label, "from fixtures", ref="v1", ramp=[])


def test_a_release_with_the_label_of_a_change_that_close_is_folded_into_it():
    at = H0.replace(tzinfo=UTC)
    version = changed("prompt", "Prompt v2.4", at + timedelta(minutes=1))
    release = released("Prompt v2.4", at)
    other = released("Agent 1.9", at + timedelta(hours=3), ref="m2")
    asked = []

    def metadata(refs):
        asked.append(refs)
        return {}

    found = events.fold_releases([release, version, other], metadata)
    # The release is left out; the version keeps it, and the order holds.
    assert [event["id"] for event in found] == [version["id"], other["id"]]
    assert found[0][explain.FOLDED] == {
        "kind": "agent",
        "id": release["id"],
        "label": "Prompt v2.4",
        "at": at,
    }
    assert found[0]["label"] == "Prompt v2.4"
    # Both releases have a change that close, so their metadata is asked for.
    assert asked == [["m1", "m2"]]
    # The events given are not changed.
    assert explain.FOLDED not in version


def test_a_release_names_a_change_by_its_metadata():
    at = H0.replace(tzinfo=UTC)
    version = changed("prompt", "support-agent system prompt v2.4", at)
    gpt = changed("model", "openai/gpt-5.1-mini", at)
    shipped = released("Prompt v2.4", at, ref="m1")
    swapped = released("Swap model", at, ref="m2")
    meta = {
        "m1": {"component": "prompt", "current": "Prompt v2.4"},
        "m2": {"component": "model", "current": "gpt-5.1-mini"},
    }
    found = events.fold_releases([version, gpt, shipped, swapped], lambda _: meta)
    assert [event["id"] for event in found] == [version["id"], gpt["id"]]
    assert found[0][explain.FOLDED]["id"] == shipped["id"]
    assert found[1][explain.FOLDED]["id"] == swapped["id"]
    # The prompt version reads as its release names it, as the chart's
    # marker and Compare do, and keeps its own name; a model keeps its own.
    assert found[0]["label"] == "Prompt v2.4"
    assert found[0]["prompt_label"] == "support-agent system prompt v2.4"
    assert found[1]["label"] == "openai/gpt-5.1-mini"
    assert "prompt_label" not in found[1]
    assert version["label"] == "support-agent system prompt v2.4"
    # Metadata about another lane, or another version, names nothing.
    assert not events.names(shipped, gpt, meta["m1"])
    other = {"component": "prompt", "current": "Prompt v2.5"}
    assert not events.names(shipped | {"label": "Ship"}, version, other)


def test_a_release_far_from_the_change_keeps_its_own_row_and_says_it_is_one():
    at = H0.replace(tzinfo=UTC)
    version = changed("prompt", "Prompt v2.4", at)
    release = released("Prompt v2.4", at + events.SAME_CHANGE + timedelta(hours=1))
    asked = []

    def metadata(refs):
        asked.append(refs)
        return {}

    found = events.fold_releases([version, release], metadata)
    assert [event["label"] for event in found] == [
        "Prompt v2.4",
        "Prompt v2.4 (release)",
    ]
    assert explain.FOLDED not in found[0]
    # No change landed close to it, so no metadata was read.
    assert asked == []
    # Releases alone, as release attribution reads them, are kept as they are.
    alone = [released("Prompt v2.4", at)]
    assert events.fold_releases(alone, metadata) == alone


def noted(label, at, key="n1"):
    """A manual note the agent lane shows, as ``marked_changes`` writes it."""
    return lanes.event(
        "agent", f"marked-{key}", at, label, "from marked changes", ref=""
    )


def test_a_manual_note_in_the_agent_lane_is_not_a_release():
    at = H0.replace(tzinfo=UTC)
    version = changed("prompt", "Prompt v2.4", at + timedelta(minutes=1))
    release = released("Prompt v2.4", at)
    near = noted("Prompt v2.4", at)
    later = at + events.SAME_CHANGE + timedelta(hours=1)
    far = noted("Prompt v2.4", later, key="n2")
    asked = []

    def metadata(refs):
        asked.append(refs)
        return {}

    found = events.fold_releases([near, release, version, far], metadata)
    # The release is folded into the version; the notes named like it are
    # neither folded into it nor labelled a release, near it or far from it.
    assert [event["id"] for event in found] == [near["id"], version["id"], far["id"]]
    assert found[1][explain.FOLDED]["id"] == release["id"]
    assert found[0] == near and found[2] == far
    # Only the release's metadata is asked for.
    assert asked == [["m1"]]


def test_only_the_unlinked_read_touches_the_attribute_map():
    start = datetime(2026, 11, 1, tzinfo=UTC)
    linked, _ = sql.prompt_linked_query("p1", start, start + timedelta(days=1))
    unlinked, _ = sql.prompt_unlinked_query("p1", start, start + timedelta(days=1))
    assert "attrs_string" not in linked
    assert "PREWHERE" in unlinked and "prompt_version_id IS NULL" in unlinked


@pytest.mark.django_db
def test_events_api_needs_insights_and_a_project_in_scope(
    auth_client, observe_project, organization, user, licensed, monkeypatch
):
    monkeypatch.setattr(events, "clickhouse_rows", lambda *_: [])
    start, end = window()
    query = {
        "project_id": str(observe_project.id),
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    ok = auth_client.get(EVENTS, query)
    assert ok.status_code == status.HTTP_200_OK, ok.content
    assert len(ok.json()["result"]["sources"]) == 8
    assert ok.json()["result"]["unchecked"] == []

    elsewhere_org = Organization.objects.create(name="Elsewhere")
    for org in (organization, elsewhere_org):
        hidden = Project.objects.create(
            name="Elsewhere",
            organization=org,
            workspace=Workspace.objects.create(
                name="Other", organization=org, created_by=user
            ),
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        elsewhere = {**query, "project_id": str(hidden.id)}
        assert auth_client.get(EVENTS, elsewhere).status_code == 404
    long = {**query, "start": (end - timedelta(days=40)).isoformat()}
    assert auth_client.get(EVENTS, long).status_code == 400

    def too_big(*_):
        raise ReadDeadlineExceeded("budget")

    monkeypatch.setattr(events, "clickhouse_rows", too_big)
    over = auth_client.get(EVENTS, query)
    assert over.status_code == 503
    # Reads also cover a fixed week before the window, so the answer does not
    # promise that a shorter window can be read.
    assert b"read_budget_exceeded" in over.content
    assert b"cannot be read right now" in over.content
    assert b"shorter" not in over.content


@pytest.mark.django_db
def test_events_api_says_the_speech_models_were_not_checked(
    auth_client, observe_project, licensed, monkeypatch
):
    def run(query, params):
        if "stt_model" in params:
            raise ReadDeadlineExceeded("speech read")
        return []

    monkeypatch.setattr(events, "clickhouse_rows", run)
    start, end = window()
    query = {
        "project_id": str(observe_project.id),
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    response = auth_client.get(EVENTS, query)
    # Still an answer, never a silent drop: the speech part is named.
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["unchecked"] == ["speech"]


@pytest.mark.django_db
def test_events_api_answers_for_a_linked_version_prompts_does_not_return(
    auth_client, observe_project, licensed, monkeypatch
):
    missing = str(uuid4())
    rows = [prow(H0, 4), prow(H1, 4, missing)]

    def run(query, params):
        if "prompt_version_id" not in query:
            return []
        return prompt_reads(rows)(query, params)

    monkeypatch.setattr(events, "clickhouse_rows", run)
    start, end = window()
    query = {
        "project_id": str(observe_project.id),
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    response = auth_client.get(EVENTS, query)
    assert response.status_code == status.HTTP_200_OK, response.content
    found = response.json()["result"]["events"]
    assert [event["label"] for event in found] == [f"Prompt version {missing}"]


@pytest.mark.django_db
def test_events_api_refuses_windows_it_cannot_read(
    auth_client, observe_project, licensed, monkeypatch
):
    monkeypatch.setattr(events, "clickhouse_rows", lambda *_: [])
    for start, end in (
        ("0001-01-01T00:00:00Z", "0001-01-02T00:00:00Z"),
        ("9999-12-31T00:00:00Z", "9999-12-31T23:30:00Z"),
    ):
        query = {"project_id": str(observe_project.id), "start": start, "end": end}
        response = auth_client.get(EVENTS, query)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, start


@pytest.mark.django_db
def test_events_api_is_refused_without_insights(auth_client, observe_project, licensed):
    licensed.clear()
    start, end = window()
    query = {"project_id": str(observe_project.id), "start": start, "end": end}
    response = auth_client.get(EVENTS, query)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["error"]["detail"]["feature"] == "insights"
