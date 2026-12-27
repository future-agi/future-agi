"""Erasing Topics data for a customer's request (CONTRACT §2.2.15).

``erase_for_request`` removes for good the Topics readings of the listed
units, tombstoned ones included, with their assignments and map points, and
drops the quotes and root-cause evidence citing them, under every spelling
of their ids. The ``topics_erase`` command runs it for one project of an
organization from a private subjects file and never echoes an id.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.organization import Organization
from tracer.models.project import Project
from tracer.models.topics import Topic, TopicReviewItem
from tracer.services import analysis_retention
from tracer.services.topics import erasure

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def same_ids(monkeypatch):
    # Only the remote session remap is replaced.
    monkeypatch.setattr(
        analysis_retention,
        "_session_aliases",
        lambda ids: {value: value for value in analysis_retention._uuids(ids)},
    )


def _fact(project, unit_id, *, user_id="", deleted=False, started_at=None, pk=None):
    from tracer.models.topics import TopicAssignment, TopicMapPoint, TopicSessionFact

    now = timezone.now()
    fact = TopicSessionFact.objects.create(
        pk=pk or uuid.uuid4(),
        project=project,
        unit="sessions",
        unit_id=unit_id,
        user_id=user_id,
        started_at=started_at or now,
        last_seen_at=now,
        summary="Asked for a refund",
        lens_readings={},
        outcome="unresolved",
        failure_present=True,
        signals={},
        no_tool=False,
        silent_failure=False,
        quotes=[{"quote": "where is my money", "turn": 1}],
        metrics={},
        attrs={},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        read_at=now,
    )
    TopicAssignment.objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=unit_id,
        started_at=now,
        topic=None,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    TopicMapPoint.objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=unit_id,
        x=0.0,
        y=0.0,
        z=0.0,
        placed=False,
        layout_version="v1",
    )
    if deleted:
        TopicSessionFact._base_manager.filter(pk=fact.pk).update(deleted=True)
    return fact


def _checked(fact):
    """The fact, with what somebody said of its reading."""
    from tracer.models.topics import TopicReadingVerdict

    TopicReadingVerdict.objects.create(
        project_id=fact.project_id,
        lens="want",
        fact=fact,
        verdict="wrong",
        nothing_broke=True,
        read_at=fact.read_at,
    )
    return fact


def _exists(model, **filters) -> bool:
    return model._base_manager.filter(**filters).exists()


def test_erasure_removes_readings_for_good_and_their_quotes(observe_project):
    from tracer.models.topics import (
        TopicAssignment,
        TopicMapPoint,
        TopicReadingVerdict,
        TopicSessionFact,
    )

    session = uuid.uuid4()
    kept = str(uuid.uuid4())
    live_fact = _checked(_fact(observe_project, str(session)))
    tombstoned = _checked(_fact(observe_project, session.hex, deleted=True))
    other = _checked(_fact(observe_project, kept))
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens="want",
        proposed_name="Price match",
        quotes=[
            {"quote": "erase me", "session_id": str(session)},
            {"quote": "keep me", "session_id": kept},
        ],
    )
    cause = Topic.objects.create(
        project=observe_project,
        lens="want",
        name="Refund status",
        root_cause={
            "text": "Refunds look done while pending",
            "evidence": [{"quote": "erase me", "unit_id": session.hex}],
            "fix": None,
            "as_of": "2026-12-01T00:00:00Z",
        },
    )

    erased = erasure.erase_for_request(str(observe_project.id), [str(session)])

    assert erased >= 2
    for fact in (live_fact, tombstoned):
        assert not _exists(TopicSessionFact, pk=fact.pk)
        assert not _exists(TopicAssignment, fact_id=fact.pk)
        assert not _exists(TopicMapPoint, fact_id=fact.pk)
        assert not _exists(TopicReadingVerdict, fact_id=fact.pk)
    assert _exists(TopicSessionFact, pk=other.pk)
    assert _exists(TopicReadingVerdict, fact_id=other.pk)
    item.refresh_from_db()
    cause.refresh_from_db()
    assert item.quotes == [{"quote": "keep me", "session_id": kept}]
    assert cause.root_cause["evidence"] == []


def test_merged_session_ids_are_erased_too(observe_project, monkeypatch):
    from tracer.models.topics import TopicSessionFact

    asked, survivor = uuid.uuid4(), uuid.uuid4()
    merged = _fact(observe_project, str(survivor))
    monkeypatch.setattr(
        analysis_retention,
        "_session_aliases",
        lambda ids: {str(asked): str(asked), str(survivor): str(asked)},
    )

    erasure.erase_for_request(str(observe_project.id), [str(asked)])

    assert not _exists(TopicSessionFact, pk=merged.pk)


def test_an_identity_outage_still_erases_the_given_spellings(
    observe_project, monkeypatch
):
    from tracer.models.topics import TopicSessionFact

    session = uuid.uuid4()
    by_hex = _fact(observe_project, session.hex)

    def unreachable(ids):
        raise ConnectionError("clickhouse down")

    monkeypatch.setattr(analysis_retention, "_session_aliases", unreachable)
    erasure.erase_for_request(str(observe_project.id), [str(session)])

    assert not _exists(TopicSessionFact, pk=by_hex.pk)


def test_end_users_map_to_their_units(observe_project):
    first = _fact(observe_project, str(uuid.uuid4()), user_id="user-1")
    gone = _fact(observe_project, str(uuid.uuid4()), user_id="user-1", deleted=True)
    _fact(observe_project, str(uuid.uuid4()), user_id="user-2")

    units = erasure.unit_ids_for_users(str(observe_project.id), ["user-1"])

    assert set(units) == {first.unit_id, gone.unit_id}
    assert erasure.unit_ids_for_users(str(observe_project.id), []) == []


def test_a_removed_sessions_words_leave_an_accepted_topics_examples(observe_project):
    """Accepting a suggestion copies its quotes, one line and cut short, into
    the topic's examples without their session. The copies go with the
    quotes; the same words typed into another topic stay."""
    from tracer.views.topics.review import _examples

    gone, kept = uuid.uuid4(), uuid.uuid4()
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens="want",
        proposed_name="Late refunds",
        state="accepted",
        quotes=[
            {"quote": "Where is\n my   money? " * 10, "session_id": str(gone)},
            {"quote": "It never arrived", "session_id": str(kept)},
        ],
    )
    copied = _examples(item)
    accepted, other, typed = (
        Topic.objects.create(
            project=observe_project,
            lens="want",
            name=name,
            origin=origin,
            origin_ref=ref,
            examples=copied,
        )
        for name, origin, ref in (
            ("Late refunds", "review", {"review_id": str(item.id)}),
            ("Another suggestion", "review", {"review_id": str(uuid.uuid4())}),
            ("Typed by a person", "user", {}),
        )
    )
    assert len(copied) == 2 and len(copied[0]) == 120

    changed = erasure.scrub_quotes(observe_project.id, [gone.hex])

    assert changed == 2
    for row in (item, accepted, other, typed):
        row.refresh_from_db()
    assert [quote["session_id"] for quote in item.quotes] == [str(kept)]
    assert accepted.examples == ["It never arrived"]
    assert other.examples == typed.examples == copied


def test_words_two_sessions_said_stay_an_example_until_both_are_removed(
    observe_project,
):
    """A suggestion groups messages that are nearly the same, so its quotes
    can be too."""
    from tracer.views.topics.review import _examples

    first, second = uuid.uuid4(), uuid.uuid4()
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens="want",
        proposed_name="Late refunds",
        state="accepted",
        quotes=[
            {"quote": "Where is my refund?", "session_id": str(first)},
            {"quote": "Where is  my refund?", "session_id": str(second)},
        ],
    )
    accepted = Topic.objects.create(
        project=observe_project,
        lens="want",
        name="Late refunds",
        origin="review",
        origin_ref={"review_id": str(item.id)},
        examples=_examples(item),
    )

    erasure.scrub_quotes(observe_project.id, [str(first)])

    item.refresh_from_db()
    accepted.refresh_from_db()
    assert [quote["session_id"] for quote in item.quotes] == [str(second)]
    assert set(accepted.examples) == {"Where is my refund?"}

    erasure.scrub_quotes(observe_project.id, [str(second)])

    accepted.refresh_from_db()
    assert accepted.examples == []


def test_the_count_of_quotes_is_the_rows_a_scrub_then_changes(observe_project):
    """The retention report says what a night would change: a topic that copied
    a removed session's words is one of the rows, beside the suggestion it was
    accepted from and the root causes. One whose words another session said
    too is not, nor is anything stored in a shape that is not a list."""
    from tracer.views.topics.review import _examples

    first, second, kept = (str(uuid.uuid4()) for _ in range(3))

    def suggested(name, quotes, **fields):
        item = TopicReviewItem.objects.create(
            project=observe_project, lens="want", proposed_name=name, quotes=quotes
        )
        return Topic.objects.create(
            project=observe_project,
            lens="want",
            name=name,
            origin="review",
            origin_ref={"review_id": str(item.id)},
            examples=_examples(item) if isinstance(quotes, list) else ["Typed"],
            **fields,
        )

    def said(words, session_id):
        return {"quote": words, "session_id": session_id}

    late = suggested(
        "Late refunds",
        [
            said("Where is my refund?", first),
            said("Where is  my refund?", second),
            said("It never arrived", kept),
        ],
        root_cause={"text": "t", "evidence": [{"quote": "q", "unit_id": first}]},
    )
    shared = suggested(
        "Price match", [said("Too dear", second), said("Too dear", kept)]
    )
    suggested("Opening hours", [said("Are you open?", kept)])
    suggested(
        "Not a list",
        said("Where is my refund?", first),
        root_cause={"text": "t", "evidence": first},
    )

    def stored():
        return [
            list(model._base_manager.order_by("pk").values())
            for model in (TopicReviewItem, Topic)
        ]

    removed = [uuid.UUID(first).hex, second]
    before = stored()
    with CaptureQueriesContext(connection) as asked:
        counted = erasure.count_quotes(observe_project.id, removed)
    assert stored() == before
    assert not [query for query in asked if "UPDATE" in query["sql"]]

    # Both suggestions, the examples of the first one's topic, and its root cause.
    assert counted == 4
    assert erasure.scrub_quotes(observe_project.id, removed) == counted
    late.refresh_from_db()
    shared.refresh_from_db()
    assert late.examples == ["It never arrived"]
    assert late.root_cause["evidence"] == []
    assert shared.examples == ["Too dear", "Too dear"]
    assert erasure.count_quotes(observe_project.id, removed) == 0
    assert erasure.scrub_quotes(observe_project.id, removed) == 0


def test_scrubbing_a_deleted_project_is_a_no_op(observe_project):
    TopicReviewItem.objects.create(
        project=observe_project,
        lens="want",
        proposed_name="Price match",
        quotes=[{"quote": "erase me", "session_id": "s-1"}],
    )
    Project._base_manager.filter(pk=observe_project.pk).update(deleted=True)

    assert erasure.scrub_quotes(observe_project.id, ["s-1"]) == 0


# ─── The command ─────────────────────────────────────────────────────────────
def _subjects(tmp_path, ids) -> str:
    path = tmp_path / "subjects.json"
    path.write_text(json.dumps(ids))
    return str(path)


def test_the_command_erases_from_a_subjects_file(observe_project, tmp_path):
    from tracer.models.topics import TopicSessionFact

    session = str(uuid.uuid4())
    fact = _fact(observe_project, session)
    out = StringIO()

    call_command(
        "topics_erase",
        "--organization",
        str(observe_project.organization_id),
        "--project",
        str(observe_project.id),
        "--scope",
        "sessions",
        "--subjects-file",
        _subjects(tmp_path, [session]),
        stdout=out,
    )

    assert not _exists(TopicSessionFact, pk=fact.pk)
    assert out.getvalue().startswith("Erased ")
    assert out.getvalue().strip().endswith("Topics rows.")
    assert session not in out.getvalue()


def test_the_command_erases_an_end_users_units(observe_project, tmp_path):
    from tracer.models.topics import TopicSessionFact

    fact = _fact(observe_project, str(uuid.uuid4()), user_id="end-user-9")
    call_command(
        "topics_erase",
        "--organization",
        str(observe_project.organization_id),
        "--project",
        str(observe_project.id),
        "--scope",
        "users",
        "--subjects-file",
        _subjects(tmp_path, ["end-user-9"]),
        stdout=StringIO(),
    )
    assert not _exists(TopicSessionFact, pk=fact.pk)


def test_the_command_refuses_a_project_of_another_organization(
    observe_project, tmp_path
):
    other = Organization.objects.create(name="Someone else")
    with pytest.raises(CommandError, match="Project is not in the organization."):
        call_command(
            "topics_erase",
            "--organization",
            str(other.id),
            "--project",
            str(observe_project.id),
            "--scope",
            "sessions",
            "--subjects-file",
            _subjects(tmp_path, ["x"]),
        )


def test_the_command_never_echoes_ids_on_failure(observe_project, tmp_path):
    secret = "subject-4f1d"
    path = tmp_path / "subjects.json"
    path.write_text(json.dumps({"not": secret}))
    with pytest.raises(CommandError) as refused:
        call_command(
            "topics_erase",
            "--organization",
            str(observe_project.organization_id),
            "--project",
            str(observe_project.id),
            "--scope",
            "sessions",
            "--subjects-file",
            str(path),
        )
    assert (
        str(refused.value)
        == "Erasure did not run. Check the project and the subjects file."
    )
    assert secret not in str(refused.value)


@pytest.mark.parametrize(
    "scope, subjects, refusal",
    [
        ("sessions", False, "Give --subjects-file with this scope."),
        ("project", True, "--scope project takes no --subjects-file."),
    ],
)
def test_only_a_whole_project_is_erased_without_a_subjects_file(
    observe_project, tmp_path, scope, subjects, refusal
):
    given = ["--subjects-file", _subjects(tmp_path, ["x"])] if subjects else []
    with pytest.raises(CommandError, match=refusal):
        call_command(
            "topics_erase",
            "--organization",
            str(observe_project.organization_id),
            "--project",
            str(observe_project.id),
            "--scope",
            scope,
            *given,
        )


# ─── A whole project, to be read from the start ──────────────────────────────
def _erase_project(project, *more) -> str:
    out = StringIO()
    call_command(
        "topics_erase",
        "--organization",
        str(project.organization_id),
        "--project",
        str(project.id),
        "--scope",
        "project",
        *more,
        stdout=out,
    )
    return out.getvalue().strip()


def _made_by_topics(project):
    """What a project that was sorted holds, and its settings, switched off."""
    from tracer.models.topics import (
        TopicCentroid,
        TopicConfig,
        TopicEdit,
        TopicMapLayout,
        TopicTaxonomyVersion,
    )

    _checked(_fact(project, str(uuid.uuid4())))
    _fact(project, str(uuid.uuid4()), deleted=True)
    topic = Topic.objects.create(project=project, lens="want", name="Refunds")
    Topic.objects.create(project=project, lens="want", name="Late", parent=topic)
    Topic.objects.create(
        project=project,
        lens="want",
        name="Money back",
        status="merged",
        merged_into=topic,
    )
    TopicCentroid.objects.create(
        project=project, lens="want", taxonomy_version=1, topic=topic, vector=[1.0]
    )
    TopicTaxonomyVersion.objects.create(project=project, lens="want", version=1)
    TopicReviewItem.objects.create(
        project=project, lens="want", proposed_name="Exchange", merge_suggestion=topic
    )
    TopicMapLayout.objects.create(project=project, lens="want", layout_version="v1")
    TopicEdit.objects.create(project=project, lens="want", op="rename", payload={})
    return TopicConfig.objects.create(
        project=project,
        enabled=False,
        status="off",
        coverage_rate=0.5,
        reading_mode="model",
        basic_only=False,
        embed_model="serving:minilm",
        enabled_at=timezone.now() - timedelta(days=60),
    )


def _topics_rows(project) -> dict[str, int]:
    from tracer.models import topics

    names = (
        "TopicSessionFact",
        "TopicAssignment",
        "TopicMapPoint",
        "TopicReadingVerdict",
        "TopicMapLayout",
        "TopicCentroid",
        "TopicReviewItem",
        "Topic",
        "TopicTaxonomyVersion",
    )
    return {
        name: getattr(topics, name)._base_manager.filter(project=project).count()
        for name in names
    }


def test_a_whole_project_is_erased_and_its_settings_stay(
    observe_project, organization, workspace, monkeypatch
):
    from tracer.models.topics import TopicConfig, TopicEdit

    # A reading a batch: the last batch finds none left.
    monkeypatch.setattr(erasure, "CHUNK", 1)
    other = Project.objects.create(
        name="Another agent",
        organization=organization,
        workspace=workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    config = _made_by_topics(observe_project)
    _made_by_topics(other)
    held = _topics_rows(other)
    assert all(held.values())

    assert _erase_project(observe_project) == "Erased 14 Topics rows."

    assert not any(_topics_rows(observe_project).values())
    assert _topics_rows(other) == held
    kept = TopicConfig.objects.get(pk=config.pk)
    assert (kept.coverage_rate, kept.reading_mode, kept.status) == (0.5, "model", "off")
    # A start holds the project to the embedding model its topics were made
    # with. None are left, so it is free to take the best there is.
    assert kept.embed_model == ""
    # The next start writes when its first sort ended, which is what Why reads
    # to tell the topics found then from new kinds of requests.
    assert kept.enabled_at is None
    assert _exists(TopicEdit, project=observe_project)
    # Run again, there is nothing left to remove.
    assert _erase_project(observe_project) == "Erased 0 Topics rows."


def test_a_whole_projects_readings_go_oldest_first(observe_project, monkeypatch):
    """Each batch is the project's oldest readings, which its index on their
    starts gives without passing another project's."""
    from tracer.models.topics import TopicSessionFact

    monkeypatch.setattr(erasure, "CHUNK", 2)
    now = timezone.now()
    for hours_ago in (1, 2, 3, 4, 5):
        # The older a reading's session, the higher its id.
        _fact(
            observe_project,
            f"{hours_ago} hours ago",
            pk=uuid.UUID(int=hours_ago),
            started_at=now - timedelta(hours=hours_ago),
        )
    left = TopicSessionFact._base_manager.filter(project=observe_project)

    def lock_off(project_id):
        # Topics is turned on after two batches of two.
        if left.count() == 1:
            raise erasure.TopicsOn("Topics is on for this project.")

    monkeypatch.setattr(erasure, "_lock_off", lock_off)

    with pytest.raises(erasure.TopicsOn):
        erasure.erase_project(observe_project.id)

    assert list(left.values_list("unit_id", flat=True)) == ["1 hours ago"]


@pytest.mark.parametrize(
    "enabled, status",
    [
        (True, "live"),
        (True, "backfilling"),
        (True, "paused_credits"),
        (False, "previewing"),
    ],
)
def test_a_project_whose_topics_is_on_is_not_erased(observe_project, enabled, status):
    from tracer.models.topics import TopicConfig

    config = _made_by_topics(observe_project)
    TopicConfig.objects.filter(pk=config.pk).update(enabled=enabled, status=status)
    held = _topics_rows(observe_project)

    with pytest.raises(CommandError, match="Topics is on for this project."):
        _erase_project(observe_project)

    assert _topics_rows(observe_project) == held


def test_readings_a_start_would_not_read_again_are_kept(observe_project, monkeypatch):
    """A start reads the last 30 days up to a limit. With more readings of
    them than that, the command says so and erases nothing unless told to."""
    from tracer.services.topics import setup_preview

    _made_by_topics(observe_project)
    _fact(observe_project, str(uuid.uuid4()))
    # Not of the last 30 days, which no start reads: not counted.
    long_ago = timezone.now() - timedelta(days=31)
    _fact(observe_project, str(uuid.uuid4()), started_at=long_ago)
    held = _topics_rows(observe_project)
    monkeypatch.setattr(setup_preview, "BACKFILL_MAX_UNITS", 1)

    with pytest.raises(CommandError, match="holds 2 readings.*at most 1.*accept-loss"):
        _erase_project(observe_project)
    assert _topics_rows(observe_project) == held

    assert _erase_project(observe_project, "--accept-loss").startswith("Erased ")
    assert not any(_topics_rows(observe_project).values())


def test_a_project_with_too_few_credits_left_is_kept(observe_project, monkeypatch):
    """A start reads what the credits left cover, so with too few of them what
    was read stays. Basic reading uses none."""
    from tracer.models.topics import TopicConfig

    config = _made_by_topics(observe_project)
    held = _topics_rows(observe_project)
    monkeypatch.setattr(erasure, "_credits_short", lambda project_id, sessions: True)

    with pytest.raises(CommandError, match="AI credits.*accept-loss"):
        _erase_project(observe_project)
    assert _topics_rows(observe_project) == held

    TopicConfig.objects.filter(pk=config.pk).update(basic_only=True)
    assert _erase_project(observe_project).startswith("Erased ")


def test_accepting_a_loss_goes_with_a_whole_project(observe_project, tmp_path):
    with pytest.raises(CommandError, match="goes with --scope project"):
        call_command(
            "topics_erase",
            "--organization",
            str(observe_project.organization_id),
            "--project",
            str(observe_project.id),
            "--scope",
            "sessions",
            "--subjects-file",
            _subjects(tmp_path, ["x"]),
            "--accept-loss",
        )


def test_the_days_a_start_reads_are_the_ones_counted():
    from tfc.temporal.topics import enable

    assert erasure.READ_AGAIN_DAYS == enable.WINDOW_DAYS


def test_the_credits_a_start_asks_for_are_the_ones_checked():
    from tfc.temporal.topics import enable

    assert (erasure.FIRST_SAMPLE, erasure.BATCH) == (enable.SAMPLE_SIZE, enable.BATCH)


def test_topics_erase_is_an_operator_command():
    from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS

    assert "topics_erase" in OPERATOR_STARTUP_MUTATION_COMMANDS
