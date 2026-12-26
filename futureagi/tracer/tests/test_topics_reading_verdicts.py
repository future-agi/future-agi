"""What people say of a unit's reading (tracer.services.topics.verdicts):
GET and POST /tracer/topics/verdicts/, the ``verdicts`` of the transcript, the
newest word on each row of a topic's units and how many of them are checked.

A verdict belongs to one reading: it is neither shown nor counted once the
unit was read again. Everybody who can read the project sees every word on it;
saying one needs write access to the workspace. Nothing a person says changes
a topic's own numbers.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models.user import User
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.topics import (
    TopicConfig,
    TopicHourMark,
    TopicReadingVerdict,
    TopicSessionFact,
)
from tracer.services.project_deletion import soft_delete_projects
from tracer.services.topics import scope, store, transcript, verdicts
from tracer.tests import test_topics_topic_page_2_transcript as shown
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_roles import _signed_in
from tracer.tests.test_topics_topic_page_2_sessions import FILTERS, reading, sid
from tracer.tests.test_topics_topic_page_2_sessions import read as read_sessions

pytestmark = pytest.mark.django_db

URL = "/tracer/topics/verdicts/"
REFUSED = "Write access denied to this workspace"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    monkeypatch.setattr(transcript, "load_turns", lambda *args, **kwargs: {})
    return settings


@pytest.fixture
def refunds(observe_project):
    """A live project's topic."""
    live(observe_project, unit="sessions")
    return topic(observe_project, "Refund status")


@pytest.fixture
def colleague(organization, workspace):
    """Another person who may write: ``(client, user)``."""
    before = set(User.objects.values_list("pk", flat=True))
    client = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    person = User.objects.exclude(pk__in=before).get()
    User.objects.filter(pk=person.pk).update(name="Asha Rao")
    return client, person


def say(client, fact, verdict, *, lens="want", **more):
    return client.post(
        URL,
        {
            "project_id": str(fact.project_id),
            "unit_id": fact.unit_id,
            "lens": lens,
            "read_at": fact.read_at.isoformat(),
            "verdict": verdict,
            **more,
        },
        format="json",
    )


def said(client, fact, lens="want"):
    return client.get(
        URL,
        {"project_id": str(fact.project_id), "unit_id": fact.unit_id, "lens": lens},
    )


def words(response) -> list[tuple]:
    """``(verdict, nothing broke, turn, mine)`` of an answer's words."""
    assert response.status_code == status.HTTP_200_OK, response.content
    return [
        (one["verdict"], one["nothing_broke"], one["turn"], one["mine"])
        for one in response.json()["result"]["verdicts"]
    ]


def kept(project, fact, person, verdict="right", *, lens="want", at=None, **more):
    return TopicReadingVerdict.objects.create(
        project=project,
        fact=fact,
        lens=lens,
        actor=person,
        verdict=verdict,
        read_at=fact.read_at,
        at=at or timezone.now(),
        **more,
    )


def somebody(organization, name="Priya") -> User:
    return User.objects.create_user(
        email=f"{uuid.uuid4().hex[:10]}@futureagi.com",
        password="testpassword123",
        name=name,
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )


# ─── Saying it, changing it, taking it back ──────────────────────────────────
def test_a_word_is_kept_and_answered_with(auth_client, user, observe_project, refunds):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")

    response = say(auth_client, fact, "right")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    row = TopicReadingVerdict.objects.get()
    assert result == {
        "unit_id": fact.unit_id,
        "lens": "want",
        "read_at": fact.read_at.isoformat(),
        "verdicts": [
            {
                "verdict": "right",
                "nothing_broke": False,
                "turn": None,
                "by": {"id": str(user.pk), "name": user.name},
                "mine": True,
                "at": row.at.isoformat(),
            }
        ],
    }
    assert (row.project_id, row.fact_id, row.actor_id, row.read_at) == (
        observe_project.pk,
        fact.pk,
        user.pk,
        fact.read_at,
    )
    assert said(auth_client, fact).json()["result"] == result


def test_a_second_word_takes_the_place_of_the_first(
    auth_client, observe_project, refunds
):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")

    assert words(say(auth_client, fact, "right")) == [("right", False, None, True)]
    assert words(say(auth_client, fact, "wrong")) == [("wrong", False, None, True)]
    nothing = say(auth_client, fact, "wrong", nothing_broke=True)
    assert words(nothing) == [("wrong", True, None, True)]
    moved = say(auth_client, fact, "wrong", turn=6)
    assert words(moved) == [("wrong", False, 6, True)]
    # Sent again, as a retry does, it is still the same word.
    assert words(say(auth_client, fact, "wrong", turn=6)) == words(moved)
    assert words(say(auth_client, fact, "right")) == [("right", False, None, True)]
    assert TopicReadingVerdict.objects.count() == 1


def test_a_word_is_taken_back(auth_client, observe_project, refunds, colleague):
    asha, _ = colleague
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    say(asha, fact, "wrong", nothing_broke=True)
    say(auth_client, fact, "right")

    back = say(auth_client, fact, None)

    # The other person's stays, and taking back nothing is no error.
    assert words(back) == [("wrong", True, None, False)]
    assert words(say(auth_client, fact, None)) == words(back)
    assert TopicReadingVerdict.objects.count() == 1


@pytest.mark.parametrize(
    "verdict, more",
    [
        ("right", {"nothing_broke": True}),
        ("right", {"turn": 2}),
        (None, {"turn": 2}),
        ("wrong", {"nothing_broke": True, "turn": 2}),
        ("wrong", {"turn": 0}),
        ("wrong", {"turn": -1}),
        ("maybe", {}),
    ],
)
def test_a_word_that_makes_no_sense_is_refused(
    auth_client, observe_project, refunds, verdict, more
):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")

    response = say(auth_client, fact, verdict, **more)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not TopicReadingVerdict.objects.exists()


@pytest.mark.parametrize(
    "place",
    [
        {"verdict": "right", "nothing_broke": True},
        {"verdict": "right", "broke_turn": 2},
        {"verdict": "wrong", "nothing_broke": True, "broke_turn": 2},
    ],
)
def test_the_table_takes_no_such_word_either(user, observe_project, refunds, place):
    fact = reading(observe_project, refunds, 1)
    with pytest.raises(IntegrityError), transaction.atomic():
        kept(observe_project, fact, user, **place)
    kept(observe_project, fact, user)
    # One row a person, grouping and session.
    with pytest.raises(IntegrityError), transaction.atomic():
        kept(observe_project, fact, user, "wrong")


def test_each_grouping_has_its_own_word(auth_client, observe_project, refunds):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    say(auth_client, fact, "right")

    assert words(said(auth_client, fact, lens="short")) == []
    say(auth_client, fact, "wrong", lens="short")
    assert words(said(auth_client, fact)) == [("right", False, None, True)]
    unknown = say(auth_client, fact, "right", lens="colour")
    assert unknown.status_code == status.HTTP_400_BAD_REQUEST


# ─── Two people ──────────────────────────────────────────────────────────────
def test_everybody_sees_every_word_and_the_newest_stands_first(
    auth_client, observe_project, refunds, colleague
):
    asha, person = colleague
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    say(auth_client, fact, "right")

    say(asha, fact, "wrong", nothing_broke=True)

    [first, second] = said(auth_client, fact).json()["result"]["verdicts"]
    assert (first["verdict"], first["nothing_broke"]) == ("wrong", True)
    assert first["by"] == {"id": str(person.pk), "name": "Asha Rao"}
    assert (first["mine"], second["mine"]) == (False, True)
    # Saying it again makes it the newest word.
    assert [one[0] for one in words(say(auth_client, fact, "right"))] == [
        "right",
        "wrong",
    ]


def test_of_very_many_words_the_newest_and_ones_own_are_sent(
    auth_client, user, organization, observe_project, refunds
):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    now = timezone.now()
    kept(observe_project, fact, user, "wrong", at=now - timedelta(days=9))
    for n in range(verdicts.SHOWN + 2):
        person = somebody(organization, f"Person {n}")
        kept(observe_project, fact, person, at=now - timedelta(minutes=n))

    sent = said(auth_client, fact).json()["result"]["verdicts"]

    assert len(sent) == verdicts.SHOWN + 1
    assert [one["by"]["name"] for one in sent[:2]] == ["Person 0", "Person 1"]
    assert [one["mine"] for one in sent].index(True) == verdicts.SHOWN


def test_the_word_of_somebody_who_is_gone_stays_without_a_name(
    auth_client, organization, observe_project, refunds
):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    person = somebody(organization)
    kept(observe_project, fact, person, "wrong", nothing_broke=True)
    User.objects.filter(pk=person.pk).delete()

    [one] = said(auth_client, fact).json()["result"]["verdicts"]

    assert (one["verdict"], one["by"], one["mine"]) == ("wrong", None, False)


# ─── The reading it belongs to ───────────────────────────────────────────────
@pytest.mark.parametrize("read_at", ["now", "given"])
def test_a_word_goes_once_the_session_is_read_again(
    auth_client, observe_project, refunds, read_at
):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    say(auth_client, fact, "wrong")
    # The nightly reading says when it read, a page of one session does not.
    given = {"read_at": timezone.now()} if read_at == "given" else {}

    again = store.upsert_fact(
        observe_project, "sessions", fact.unit_id, summary="Read again", **given
    )

    assert again.pk == fact.pk and again.read_at > fact.read_at
    assert not TopicReadingVerdict.objects.exists()
    assert words(said(auth_client, fact)) == []
    # The page still shows the reading of before: nothing is kept of it.
    late = say(auth_client, fact, "right")
    assert late.status_code == status.HTTP_409_CONFLICT
    assert late.json()["code"] == "reading_changed"
    assert words(say(auth_client, again, "right")) == [("right", False, None, True)]
    assert TopicReadingVerdict.objects.count() == 1


def test_a_new_grouping_on_a_reading_keeps_what_was_said(
    auth_client, observe_project, refunds
):
    """Setting a grouping up adds an answer to the reading: it is the same
    reading, read at the same time."""
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    say(auth_client, fact, "right")
    store.upsert_fact(
        observe_project,
        "sessions",
        fact.unit_id,
        lens_readings={"plan": {"answer": "Pro", "label": "Pro"}},
    )
    assert words(said(auth_client, fact)) == [("right", False, None, True)]


def test_there_is_nothing_to_say_without_a_reading(
    auth_client, observe_project, refunds, monkeypatch
):
    basic = reading(observe_project, refunds, 1)
    TopicSessionFact.objects.filter(pk=basic.pk).update(reading_mode="basic")
    unread = say(auth_client, basic, "right")
    assert unread.status_code == status.HTTP_409_CONFLICT
    assert unread.json()["code"] == "no_reading"
    assert words(said(auth_client, basic)) == []

    never = TopicSessionFact(
        project=observe_project, unit_id=sid(9), read_at=timezone.now()
    )
    assert said(auth_client, never).status_code == status.HTTP_404_NOT_FOUND
    assert say(auth_client, never, "right").status_code == status.HTTP_409_CONFLICT

    # Marked deleted, its reading not removed yet: nothing is said or shown.
    going = reading(observe_project, refunds, 2)
    say(auth_client, going, "right")
    monkeypatch.setattr(transcript, "marked_deleted", lambda *args: {going.unit_id})
    assert said(auth_client, going).status_code == status.HTTP_404_NOT_FOUND
    assert say(auth_client, going, "wrong").status_code == status.HTTP_404_NOT_FOUND
    assert TopicReadingVerdict.objects.get().verdict == "right"
    [card] = read_sessions(auth_client, observe_project, refunds.id).json()["result"][
        "rows"
    ][1:]
    assert card["unit_id"] == basic.unit_id and card["diagnosis"]["verdict"] is None


# ─── Who may ─────────────────────────────────────────────────────────────────
def test_a_viewer_sees_the_words_and_says_none(
    auth_client, organization, workspace, observe_project, refunds
):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    say(auth_client, fact, "wrong", nothing_broke=True)
    client = viewer(organization, workspace)

    assert words(said(client, fact)) == [("wrong", True, None, False)]
    refused = say(client, fact, "right")
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSED in str(refused.data)
    assert TopicReadingVerdict.objects.get().verdict == "wrong"


def test_another_projects_reading_is_not_found(
    auth_client, organization, user, observe_project, refunds
):
    mine = reading(observe_project, refunds, 1)
    theirs = elsewhere(organization, user)
    live(theirs, unit="sessions")
    fact = reading(theirs, topic(theirs, "Refunds"), 2)

    # Its own project is in a workspace the caller can't read.
    assert said(auth_client, fact).status_code == status.HTTP_404_NOT_FOUND
    assert say(auth_client, fact, "right").status_code == status.HTTP_404_NOT_FOUND
    # Named under the caller's own project, it isn't one of its sessions.
    fact.project_id = mine.project_id
    assert said(auth_client, fact).status_code == status.HTTP_404_NOT_FOUND
    assert say(auth_client, fact, "right").status_code == status.HTTP_409_CONFLICT
    assert not TopicReadingVerdict.objects.exists()


def test_as_for_a_move_topics_has_to_be_live(auth_client, observe_project, refunds):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    say(auth_client, fact, "right")
    TopicConfig.objects.update(status="paused_credits")
    assert words(said(auth_client, fact)) == [("right", False, None, True)]
    refused = say(auth_client, fact, "wrong")
    assert refused.status_code == status.HTTP_409_CONFLICT
    assert refused.json()["code"] == "topics_off"


# ─── In the transcript and in the list ───────────────────────────────────────
def test_the_transcript_brings_the_words(
    auth_client, observe_project, refunds, colleague, monkeypatch
):
    asha, _ = colleague
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    monkeypatch.setattr(transcript, "was_deleted", lambda *args: False)
    say(auth_client, fact, "right")
    say(asha, fact, "wrong", turn=2)

    def sent(**query):
        response = shown.read(auth_client, observe_project, fact.unit_id, **query)
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()["result"]

    result = sent(lens="want")
    assert result["verdicts"] == said(auth_client, fact).json()["result"]["verdicts"]
    assert [one["verdict"] for one in result["verdicts"]] == ["wrong", "right"]
    assert result["diagnosis"]["read_at"] == fact.read_at.isoformat()
    assert sent(lens="short")["verdicts"] == []


def test_a_list_says_the_newest_word_and_how_many_are_checked(
    auth_client, observe_project, refunds, colleague
):
    asha, _ = colleague
    facts = [
        reading(observe_project, refunds, n, hours_ago=n, outcome="unresolved")
        for n in range(1, 6)
    ]
    say(auth_client, facts[0], "right")
    say(asha, facts[0], "wrong", nothing_broke=True)
    say(asha, facts[1], "wrong")
    say(auth_client, facts[1], "right")
    say(auth_client, facts[2], "right")
    # Said of a reading that is no more, and in another grouping.
    say(auth_client, facts[3], "right")
    store.upsert_fact(observe_project, "sessions", facts[3].unit_id, summary="Again")
    say(auth_client, facts[4], "right", lens="short")

    rows = read_sessions(auth_client, observe_project, refunds.id).json()["result"]
    assert [
        (one["verdict"], one["nothing_broke"], one["mine"]) if one else None
        for one in (row["diagnosis"]["verdict"] for row in rows["rows"])
    ] == [("wrong", True, False), ("right", False, True), ("right", False, True)] + [
        None
    ] * 2
    assert "checked" not in rows

    ids = read_sessions(auth_client, observe_project, refunds.id, kind="ids")
    assert ids.json()["result"]["total"] == 5
    assert ids.json()["result"]["checked"] == {"total": 3, "right": 2}
    # Of all of them too where not every id is sent, and never of another
    # topic's.
    first = read_sessions(
        auth_client, observe_project, refunds.id, kind="ids", limit=1
    ).json()["result"]
    assert (len(first["ids"]), first["checked"]) == (1, {"total": 3, "right": 2})
    other = topic(observe_project, "Delivery")
    say(auth_client, reading(observe_project, other, 9), "right")
    for limit in (1, 100):
        again = read_sessions(
            auth_client, observe_project, refunds.id, kind="ids", limit=limit
        )
        assert again.json()["result"]["checked"] == {"total": 3, "right": 2}
    # Counted among the rows the list holds.
    few = read_sessions(
        auth_client,
        observe_project,
        refunds.id,
        kind="ids",
        start=(timezone.now() - timedelta(hours=2, minutes=30)).isoformat(),
        end=timezone.now().isoformat(),
    )
    assert few.json()["result"]["checked"] == {"total": 2, "right": 1}
    cards = read_sessions(auth_client, observe_project, refunds.id, kind="examples")
    found = [row["diagnosis"]["verdict"] for row in cards.json()["result"]["rows"]]
    assert [one and one["verdict"] for one in found] == ["wrong", "right", "right"]


def test_a_filter_counts_only_the_checked_ones_it_keeps(
    auth_client, observe_project, refunds, monkeypatch
):
    for n in (1, 2, 3):
        fact = reading(observe_project, refunds, n)
        say(auth_client, fact, "wrong" if n == 2 else "right")
    monkeypatch.setattr(
        scope, "matching_unit_ids", lambda *args, **kwargs: {sid(2), sid(3), sid(7)}
    )
    monkeypatch.setattr(scope, "bound_filters", lambda request, filters: filters)

    kept_by = read_sessions(
        auth_client,
        observe_project,
        refunds.id,
        kind="ids",
        filters=json.dumps(FILTERS),
    ).json()["result"]

    assert (kept_by["total"], kept_by["checked"]) == (2, {"total": 2, "right": 1})


def test_a_page_asks_once_for_all_its_words(
    auth_client, user, observe_project, refunds
):
    def asked(count) -> int:
        with CaptureQueriesContext(connection) as captured:
            response = read_sessions(
                auth_client, observe_project, refunds.id, page_size=count
            )
        assert len(response.json()["result"]["rows"]) == count
        table = TopicReadingVerdict._meta.db_table
        return sum(table in query["sql"] for query in captured.captured_queries)

    for n in range(1, 13):
        kept(observe_project, reading(observe_project, refunds, n), user)
    assert (asked(2), asked(12)) == (1, 1)


# ─── What it leaves alone, and what takes it away ────────────────────────────
def test_a_word_changes_none_of_the_topics_numbers(
    auth_client, observe_project, refunds
):
    fact = reading(observe_project, refunds, 1, outcome="unresolved")
    TopicHourMark.objects.all().delete()
    before = TopicSessionFact.objects.values().get(pk=fact.pk)

    say(auth_client, fact, "wrong", nothing_broke=True)

    assert TopicSessionFact.objects.values().get(pk=fact.pk) == before
    # Nothing to count again: no hour of the project was marked.
    assert not TopicHourMark.objects.exists()


@pytest.mark.parametrize("remove", [store.tombstone_units, store.erase_units])
def test_the_words_go_with_the_session(user, observe_project, refunds, remove):
    going = reading(observe_project, refunds, 1)
    staying = reading(observe_project, refunds, 2)
    for fact in (going, staying):
        kept(observe_project, fact, user)

    remove(str(observe_project.pk), [going.unit_id])

    assert [row.fact_id for row in TopicReadingVerdict.objects.all()] == [staying.pk]


@pytest.mark.django_db(transaction=True)
def test_the_words_go_with_the_project(user, observe_project, refunds):
    kept(observe_project, reading(observe_project, refunds, 1), user)

    soft_delete_projects(Project.all_objects.filter(pk=observe_project.pk), "observe")

    assert not TopicReadingVerdict.objects.exists()
