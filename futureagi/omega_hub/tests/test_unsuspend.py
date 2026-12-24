"""Ending a suspension can bring back what the suspension removed, as it was."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from omega_hub.models import AuditEvent, EmailOutbox, Entry, Publisher
from omega_hub.services import moderation
from omega_hub.tests.flows import publish

pytestmark = pytest.mark.django_db

PUBLISHERS = "/omega-hub/v1/review/publishers"
NOTE = {"note": "The wrong publisher."}


def _act(world, action, **data):
    answer = world.b.post(
        f"{PUBLISHERS}/c-test/{action}", {**NOTE, **data}, format="json"
    )
    assert answer.status_code == 200, answer.content
    return answer.json()


def _row(world) -> dict:
    return next(
        row for row in world.b.get(PUBLISHERS).json() if row["handle"] == "c-test"
    )


def _states() -> dict[str, str]:
    return dict(
        Entry.objects.filter(publisher__handle="c-test").values_list("name", "status")
    )


def _three_entries(world) -> None:
    """One listed, one the publisher unlisted, one a maintainer removed earlier."""
    for name in ("first-agent", "notes-plugin", "engineering-team"):
        publish(world, name, token=world.token_c, publisher="c-test")
    unlisted = world.c.post(
        "/omega-hub/v1/entries/c-test/notes-plugin/unlist", {}, format="json"
    )
    assert unlisted.status_code == 200, unlisted.content
    removed = world.b.post(
        "/omega-hub/v1/review/entries/c-test/engineering-team/remove",
        {"category": "licence issue", "note": "No licence."},
        format="json",
    )
    assert removed.status_code == 200, removed.content


def test_what_the_suspension_removed_comes_back_as_it_was(world):
    _three_entries(world)
    assert _row(world)["removedBySuspension"] == []
    _act(world, "suspend")
    assert set(_states().values()) == {"removed"}
    marks = AuditEvent.objects.filter(action="entry.removed").order_by("at")
    ours = str(Publisher.objects.get(handle="c-test").pk)
    assert {
        (row.data["ref"], row.data["was"], row.data["suspended"]) for row in marks
    } == {
        ("c-test/engineering-team", "listed", None),
        ("c-test/first-agent", "listed", ours),
        ("c-test/notes-plugin", "unlisted", ours),
    }
    # Not the entry that was removed before for its own reason.
    assert _row(world)["removedBySuspension"] == ["first-agent", "notes-plugin"]

    _act(world, "unsuspend", restoreEntries=True)
    assert _states() == {
        "first-agent": "listed",
        "notes-plugin": "unlisted",
        "engineering-team": "removed",
    }
    path = "/omega-hub/v1/entries/c-test/first-agent"
    assert world.c.get(f"{path}/versions/1.0.0/bundle").status_code == 200
    blocked = world.c.get("/omega-hub/v1/blocklist").json()["entries"]
    assert [row["ref"] for row in blocked] == ["c-test/engineering-team"]
    assert _row(world)["removedBySuspension"] == []

    email = EmailOutbox.objects.get(template="unsuspended")
    assert email.recipients == [world.carol.email]
    assert "no longer suspended" in email.subject
    back = email.body.split("are back as they were")[1]
    assert "c-test/first-agent" in back and "c-test/notes-plugin" in back
    assert "engineering-team" not in email.body and NOTE["note"] not in email.body
    assert "tokens" in email.body


def test_without_the_choice_the_entries_stay_removed_and_the_email_says_so(world):
    _three_entries(world)
    _act(world, "suspend")
    _act(world, "unsuspend")
    assert set(_states().values()) == {"removed"}
    body = EmailOutbox.objects.get(template="unsuspended").body
    assert "still removed" in body.split("c-test/first-agent")[0]
    assert "90 days after the suspension began" in " ".join(body.split())
    event = AuditEvent.objects.get(action="publisher.unsuspended")
    assert event.data["entriesRemoved"] == 2 and event.data["entriesRestored"] == 0


def test_a_second_suspension_does_not_bring_back_what_the_first_left_removed(world):
    _three_entries(world)
    _act(world, "suspend")
    _act(world, "unsuspend")
    restored = world.b.post(
        "/omega-hub/v1/review/entries/c-test/first-agent/restore", NOTE, format="json"
    )
    assert restored.status_code == 200, restored.content
    _act(world, "suspend")
    assert _row(world)["removedBySuspension"] == ["first-agent"]
    _act(world, "unsuspend", restoreEntries=True)
    assert _states() == {
        "first-agent": "listed",
        "notes-plugin": "removed",
        "engineering-team": "removed",
    }


@pytest.fixture
def before_the_marks(monkeypatch):
    """The audit log as it was before a removal wrote down the state and the suspension."""
    record = moderation.audit.record

    def without_marks(action, **fields):
        for mark in ("was", "suspended"):
            (fields.get("data") or {}).pop(mark, None)
        return record(action, **fields)

    monkeypatch.setattr(moderation.audit, "record", without_marks)


def test_a_suspension_from_before_the_state_was_written_down(world, before_the_marks):
    _three_entries(world)
    _act(world, "suspend")
    _act(world, "unsuspend", restoreEntries=True)
    assert _states()["first-agent"] == "listed"
    assert _states()["notes-plugin"] == "unlisted"


def _unlisted_and_listed_again(world) -> None:
    """One that a new version lists again, and one that a maintainer restores."""
    for name in ("first-agent", "notes-plugin"):
        publish(world, name, token=world.token_c, publisher="c-test")
        unlist = f"/omega-hub/v1/entries/c-test/{name}/unlist"
        assert world.c.post(unlist, {}, format="json").status_code == 200
    publish(
        world,
        "first-agent",
        token=world.token_c,
        publisher="c-test",
        manifest={"version": "1.1.0"},
    )
    restore = "/omega-hub/v1/review/entries/c-test/notes-plugin/restore"
    assert world.b.post(restore, NOTE, format="json").status_code == 200
    assert set(_states().values()) == {"listed"}


def test_an_entry_that_was_listed_again_comes_back_listed(world):
    _unlisted_and_listed_again(world)
    _act(world, "suspend")
    _act(world, "unsuspend", restoreEntries=True)
    assert _states() == {"first-agent": "listed", "notes-plugin": "listed"}


def test_the_same_for_a_suspension_from_before_the_marks(world, before_the_marks):
    _unlisted_and_listed_again(world)
    _act(world, "suspend")
    _act(world, "unsuspend", restoreEntries=True)
    assert _states() == {"first-agent": "listed", "notes-plugin": "listed"}


def _removed_for_its_own_reason_stays(world) -> None:
    _three_entries(world)
    _act(world, "suspend")
    # The time of the removal alone does not make it part of the suspension.
    Entry.objects.filter(name="engineering-team").update(removed_at=timezone.now())
    assert _row(world)["removedBySuspension"] == ["first-agent", "notes-plugin"]
    _act(world, "unsuspend", restoreEntries=True)
    assert _states()["engineering-team"] == "removed"
    assert _states()["first-agent"] == "listed"


def test_an_entry_removed_for_its_own_reason_stays_removed(world):
    _removed_for_its_own_reason_stays(world)


def test_also_for_a_suspension_from_before_the_marks(world, before_the_marks):
    _removed_for_its_own_reason_stays(world)


def test_only_the_publisher_it_was_removed_from_counts(world, before_the_marks):
    """Two suspensions can overlap and carry the same words."""
    _three_entries(world)
    _act(world, "suspend")
    other = Publisher.objects.exclude(handle="c-test").first()
    assert other is not None
    Publisher.objects.filter(pk=other.pk).update(
        suspended_at=timezone.now() - timedelta(days=1), suspended_reason=NOTE["note"]
    )
    Entry.objects.filter(name="first-agent").update(publisher=other)
    other.refresh_from_db()
    assert moderation.removed_by_suspension(other) == []
    assert _row(world)["removedBySuspension"] == ["notes-plugin"]


def test_entries_whose_files_may_be_gone_are_named_and_stay_removed(world):
    _three_entries(world)
    _act(world, "suspend")
    long_ago = timezone.now() - timedelta(days=moderation.REMOVED_DAYS)
    Publisher.objects.filter(handle="c-test").update(suspended_at=long_ago)
    row = _row(world)
    assert row["removedBySuspension"] == []
    assert row["tooLateToBringBack"] == ["first-agent", "notes-plugin"]
    _act(world, "unsuspend", restoreEntries=True)
    assert set(_states().values()) == {"removed"}
    body = EmailOutbox.objects.get(template="unsuspended").body
    gone = body.split("their files may be deleted")[1]
    assert "c-test/first-agent" in gone and "c-test/notes-plugin" in gone
    assert "engineering-team" not in body and "still removed" not in body
    data = AuditEvent.objects.get(action="publisher.unsuspended").data
    assert (data["entriesRemoved"], data["entriesRestored"]) == (2, 0)
