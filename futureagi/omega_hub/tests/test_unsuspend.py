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
    event = AuditEvent.objects.get(action="publisher.unsuspended")
    assert event.data["entriesRemoved"] == 2 and event.data["entriesRestored"] == 0


def test_a_suspension_from_before_the_state_was_written_down(world, monkeypatch):
    _three_entries(world)
    record = moderation.audit.record

    def without_state(action, **fields):
        (fields.get("data") or {}).pop("was", None)
        return record(action, **fields)

    monkeypatch.setattr(moderation.audit, "record", without_state)
    _act(world, "suspend")
    _act(world, "unsuspend", restoreEntries=True)
    assert _states()["first-agent"] == "listed"
    assert _states()["notes-plugin"] == "unlisted"


def test_entries_whose_files_may_be_gone_are_not_offered(world):
    _three_entries(world)
    _act(world, "suspend")
    long_ago = timezone.now() - timedelta(days=moderation.REMOVED_DAYS)
    Publisher.objects.filter(handle="c-test").update(suspended_at=long_ago)
    assert _row(world)["removedBySuspension"] == []
    _act(world, "unsuspend", restoreEntries=True)
    assert set(_states().values()) == {"removed"}
