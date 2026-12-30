"""Ending a suspension can bring back what the suspension removed, as it was."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from omega_hub.models import (
    AuditEvent,
    BlockedDigest,
    EmailOutbox,
    Entry,
    Publisher,
    Version,
)
from omega_hub.services import community, moderation
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import make_person

pytestmark = pytest.mark.django_db

PUBLISHERS = "/omega-hub/v1/review/publishers"
NOTE = {"note": "The wrong publisher."}


def _act(world, action, handle="c-test", **data):
    answer = world.b.post(
        f"{PUBLISHERS}/{handle}/{action}", {**NOTE, **data}, format="json"
    )
    assert answer.status_code == 200, answer.content
    return answer.json()


def _row(world, handle="c-test") -> dict:
    return next(
        row for row in world.b.get(PUBLISHERS).json() if row["handle"] == handle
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


def _moved_while_suspended(world) -> None:
    _three_entries(world)
    _act(world, "suspend")
    moved = world.b.post(
        "/omega-hub/v1/review/entries/c-test/first-agent/move",
        {"toPublisher": "future-agi", **NOTE},
        format="json",
    )
    assert moved.status_code == 200, moved.content


def _status(name: str) -> str:
    return Entry.objects.get(name=name).status


def test_an_entry_that_moved_during_the_suspension_comes_back_where_it_is(world):
    _moved_while_suspended(world)
    assert _row(world)["removedBySuspension"] == [
        "future-agi/first-agent",
        "notes-plugin",
    ]
    _act(world, "unsuspend", restoreEntries=True)
    assert (_status("first-agent"), _status("notes-plugin")) == ("listed", "unlisted")
    public = world.c.get("/omega-hub/v1/entries/future-agi/first-agent")
    assert public.status_code == 200, public.content
    data = AuditEvent.objects.get(action="publisher.unsuspended").data
    assert (data["entriesRemoved"], data["entriesRestored"]) == (2, 2)
    # It belongs to somebody else now, so the publisher's email does not speak of it.
    body = EmailOutbox.objects.get(template="unsuspended").body
    assert "c-test/notes-plugin" in body and "first-agent" not in body


def test_an_entry_that_moved_is_named_when_nothing_was_brought_back(world):
    _moved_while_suspended(world)
    _act(world, "unsuspend")
    assert _status("first-agent") == "removed"
    publisher = Publisher.objects.get(handle="c-test")
    assert community.appealed("publisher", str(publisher.pk))["nextStep"] == (
        "Restore the entries that the suspension removed, each on its page: "
        "future-agi/first-agent, notes-plugin."
    )


def test_a_suspension_of_the_new_publisher_does_not_stop_the_end_of_this_one(world):
    _moved_while_suspended(world)
    new = Publisher.objects.filter(handle="future-agi")
    new.update(suspended_at=timezone.now())
    assert _row(world)["removedBySuspension"] == ["notes-plugin"]
    _act(world, "unsuspend", restoreEntries=True)
    assert (_status("first-agent"), _status("notes-plugin")) == ("removed", "unlisted")


def test_an_entry_with_blocked_files_stays_removed_and_is_named(world):
    _three_entries(world)
    _act(world, "suspend")
    # The blocks of the removals themselves do not count, also not when two entries share files.
    assert _row(world)["removedBySuspension"] == ["first-agent", "notes-plugin"]
    blocked = Version.objects.get(entry__name="first-agent")
    BlockedDigest.objects.create(digest=blocked.digest, category="security issue")
    row = _row(world)
    assert row["removedBySuspension"] == ["notes-plugin"]
    assert row["blockedFromComingBack"] == ["first-agent"]
    _act(world, "unsuspend", restoreEntries=True)
    assert _states()["first-agent"] == "removed"
    assert _states()["notes-plugin"] == "unlisted"
    data = AuditEvent.objects.get(action="publisher.unsuspended").data
    assert (data["entriesRemoved"], data["entriesRestored"]) == (2, 1)
    still = EmailOutbox.objects.get(template="unsuspended").body.split("still removed")
    assert "c-test/notes-plugin" in still[0] and "c-test/first-agent" in still[1]


def _active(version: Version) -> int:
    """How many blocks there are on the files of a version."""
    return BlockedDigest.objects.filter(
        digest=version.digest, lifted_at__isnull=True
    ).count()


def _give_the_files_of(version: Version, other: str) -> None:
    Version.objects.filter(entry__name=other).update(
        digest=version.digest, bundle_sha256=version.bundle_sha256
    )


def _the_same_files_at_two_publishers(world, *more) -> Version:
    """first-agent of c-test and notes-plugin of d-test."""
    for name in ("first-agent", "notes-plugin", *more):
        publish(world, name, token=world.token_c, publisher="c-test")
    files = Version.objects.get(entry__name="first-agent")
    _give_the_files_of(files, "notes-plugin")
    other = Publisher.objects.create(
        handle="d-test", kind="user", owner_user=make_person("dora").user
    )
    Entry.objects.filter(name="notes-plugin").update(publisher=other)
    return files


def _suspend_both(world) -> None:
    for handle in ("c-test", "d-test"):
        _act(world, "suspend", handle=handle)


@pytest.mark.parametrize("first", ["c-test", "d-test"])
def test_the_same_files_at_two_suspended_publishers(world, first):
    """The block of the other suspension counts while that one lasts, and not after it."""
    files = _the_same_files_at_two_publishers(world)
    _suspend_both(world)
    names = {"c-test": "first-agent", "d-test": "notes-plugin"}
    second = next(handle for handle in names if handle != first)
    assert _row(world, first)["blockedFromComingBack"] == [names[first]]
    # Nothing can come back, so the page has no box to tick and sends no choice.
    _act(world, "unsuspend", handle=first)
    assert _status(names[first]) == "removed"
    row = _row(world, second)
    assert row["removedBySuspension"] == [names[second]]
    assert row["freeAfterThis"] == [f"{first}/{names[first]}"]
    _act(world, "unsuspend", handle=second, restoreEntries=True)
    assert (_status(names[first]), _status(names[second])) == ("removed", "listed")
    assert _active(files) == 0
    # Each of the two entries has its own line in the audit list.
    lifted = {
        row.data["ref"]: row.data.get("restored")
        for row in AuditEvent.objects.filter(action="blocklist.lifted")
    }
    ref = f"{second}/{names[second]}"
    assert lifted == {ref: None, f"{first}/{names[first]}": ref}
    page = f"/omega-hub/v1/review/entries/{first}/{names[first]}/restore"
    assert world.b.post(page, NOTE, format="json").status_code == 200
    assert _status(names[first]) == "listed"


@pytest.mark.parametrize("how", ["suspended again", "moved to a suspended publisher"])
def test_nothing_of_a_suspended_publisher_is_freed(world, how):
    """Its suspension from before has ended. The one that lasts now counts."""
    files = _the_same_files_at_two_publishers(world)
    _suspend_both(world)
    if how == "suspended again":
        _act(world, "unsuspend")
        _act(world, "suspend")
    else:
        Publisher.objects.create(
            handle="e-test", kind="organization", owner_org=world.maint_org
        )
        move = "/omega-hub/v1/review/entries/c-test/first-agent/move"
        moved = world.b.post(move, {"toPublisher": "e-test", **NOTE}, format="json")
        assert moved.status_code == 200, moved.content
        _act(world, "suspend", handle="e-test")
        _act(world, "unsuspend")
    row = _row(world, "d-test")
    assert (row["blockedFromComingBack"], row["freeAfterThis"]) == (
        ["notes-plugin"],
        [],
    )
    _act(world, "unsuspend", handle="d-test", restoreEntries=True)
    assert (_status("notes-plugin"), _active(files)) == ("removed", 2)


@pytest.mark.parametrize("written_down", [True, False])
def test_a_block_that_was_left_on_purpose_still_counts(
    world, monkeypatch, written_down
):
    """The maintainer cleared the box; also when the suspension ended before that was kept."""
    files = _the_same_files_at_two_publishers(world)
    record = moderation.audit.record

    def before(action, **fields):
        if action == "entry.left_removed":
            return None
        (fields.get("data") or {}).pop("leftOnPurpose", None)
        return record(action, **fields)

    _act(world, "suspend")
    assert _row(world)["removedBySuspension"] == ["first-agent"]
    with monkeypatch.context() as patch:
        if not written_down:
            patch.setattr(moderation.audit, "record", before)
        _act(world, "unsuspend", restoreEntries=False)
    end = AuditEvent.objects.get(action="publisher.unsuspended")
    assert end.data.get("leftOnPurpose") == (1 if written_down else None)
    _act(world, "suspend", handle="d-test")
    assert _row(world, "d-test")["blockedFromComingBack"] == ["notes-plugin"]
    _act(world, "unsuspend", handle="d-test")
    assert (_status("notes-plugin"), _active(files)) == ("removed", 2)


def test_only_what_could_come_back_is_left_on_purpose(world):
    """The box was cleared for engineering-team. first-agent was only named as blocked."""
    files = _the_same_files_at_two_publishers(world, "engineering-team")
    _suspend_both(world)
    row = _row(world)
    assert row["removedBySuspension"] == ["engineering-team"]
    assert row["blockedFromComingBack"] == ["first-agent"]
    _act(world, "unsuspend", restoreEntries=False)
    left = AuditEvent.objects.filter(action="entry.left_removed")
    assert [row.data["ref"] for row in left] == ["c-test/engineering-team"]
    _act(world, "unsuspend", handle="d-test", restoreEntries=True)
    assert (_status("notes-plugin"), _active(files)) == ("listed", 0)


def _end_d_after_c(world, **data):
    """d-test, decided on a page from before the suspension of c-test ended."""
    _the_same_files_at_two_publishers(world)
    _suspend_both(world)
    shown = _row(world, "d-test")["removedBySuspension"]
    assert shown == []
    _act(world, "unsuspend", shownEntries=[])
    if data.pop("named", False):
        data["shownEntries"] = shown
    return world.b.post(
        f"{PUBLISHERS}/d-test/unsuspend", {**NOTE, **data}, format="json"
    )


def test_an_end_is_refused_when_the_page_offered_other_entries(world):
    late = _end_d_after_c(world, named=True)
    assert late.status_code == 409, late.content
    assert "has changed since you opened" in late.json()["error"]["message"]
    assert Publisher.objects.get(handle="d-test").suspended_at
    row = _row(world, "d-test")
    assert row["removedBySuspension"] == ["notes-plugin"]
    assert row["freeAfterThis"] == ["c-test/first-agent"]
    choice = {"restoreEntries": True, "shownEntries": row["removedBySuspension"]}
    _act(world, "unsuspend", handle="d-test", **choice)
    assert _status("notes-plugin") == "listed"


def test_without_a_choice_nothing_is_left_on_purpose(world):
    assert _end_d_after_c(world).status_code == 200
    assert {_status("first-agent"), _status("notes-plugin")} == {"removed"}
    assert not AuditEvent.objects.filter(action="entry.left_removed").exists()
    # So neither of the two keeps the other one away.
    for ref in ("c-test/first-agent", "d-test/notes-plugin"):
        page = f"/omega-hub/v1/review/entries/{ref}/restore"
        assert world.b.post(page, NOTE, format="json").status_code == 200


def test_an_entry_that_only_waited_is_named_when_nothing_comes_back(world):
    _the_same_files_at_two_publishers(world, "engineering-team")
    newer = Version.objects.filter(entry__name="engineering-team")
    BlockedDigest.objects.create(digest=newer.get().digest, category="security issue")
    newer.update(entry=Entry.objects.get(name="notes-plugin"), version="1.1.0")
    _suspend_both(world)
    row = _row(world, "d-test")
    assert (row["blockedFromComingBack"], row["freeAfterThis"]) == (
        ["notes-plugin"],
        [],
    )
    _act(world, "unsuspend", restoreEntries=True)
    row = _row(world, "d-test")
    assert (row["removedBySuspension"], row["blockedFromComingBack"]) == (
        [],
        ["notes-plugin"],
    )
    assert row["freeAfterThis"] == row["freeIfLeftRemoved"] == ["c-test/first-agent"]
    _act(world, "unsuspend", handle="d-test", shownEntries=[])
    page = "/omega-hub/v1/review/entries/c-test/first-agent/restore"
    assert world.b.post(page, NOTE, format="json").status_code == 200
    assert _status("first-agent") == "listed"


@pytest.mark.parametrize("restore", [True, False])
def test_an_entry_that_moved_to_a_suspended_publisher_waits_for_that_one(
    world, restore
):
    _moved_while_suspended(world)
    new = Publisher.objects.create(
        handle="d-test", kind="user", owner_user=make_person("dora").user
    )
    Entry.objects.filter(name="first-agent").update(publisher=new)
    _act(world, "suspend", handle="d-test")
    row = _row(world)
    assert row["removedBySuspension"] == ["notes-plugin"]
    assert row["waitingElsewhere"] == ["d-test/first-agent"]
    # Not while the suspension that removed it goes on.
    assert _row(world, "d-test")["removedBySuspension"] == []
    _act(world, "unsuspend", restoreEntries=restore)
    assert _status("first-agent") == "removed"
    assert _row(world, "d-test")["removedBySuspension"] == ["first-agent"]
    _act(world, "unsuspend", handle="d-test", restoreEntries=True)
    assert _status("first-agent") == "listed"


def _two_versions(world) -> tuple[Version, Version]:
    for version in ("1.0.0", "1.1.0"):
        manifest = {"version": version}
        publish(world, token=world.token_c, publisher="c-test", manifest=manifest)
    old, new = Version.objects.order_by("version")
    assert old.digest != new.digest
    return old, new


def test_blocked_files_of_a_yanked_version_do_not_keep_the_entry_away(world):
    old, new = _two_versions(world)
    yank = "/omega-hub/v1/review/versions/c-test/first-agent/1.0.0/yank"
    assert world.b.post(yank, {"reason": "It leaks."}, format="json").status_code == 200
    BlockedDigest.objects.create(digest=old.digest, category="security issue")
    _act(world, "suspend")
    row = _row(world)
    assert row["removedBySuspension"] == ["first-agent"]
    assert row["blockedYankedVersions"] == ["first-agent 1.0.0"]
    _act(world, "unsuspend", restoreEntries=True)
    states = dict(Version.objects.values_list("version", "status"))
    assert states == {"1.0.0": "removed", "1.1.0": "approved"}
    assert (_status("first-agent"), _active(old), _active(new)) == ("listed", 1, 0)
    mail = EmailOutbox.objects.get(template="unsuspended").body
    assert mail.index("back as they were") < mail.index("their files are blocked:")
    assert "- c-test/first-agent@1.0.0\n" in mail


def test_an_entry_that_stays_removed_leaves_no_block_on_one_that_comes_back(world):
    old, new = _two_versions(world)
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    _give_the_files_of(old, "notes-plugin")
    BlockedDigest.objects.create(digest=new.digest, category="security issue")
    _act(world, "suspend")
    _act(world, "unsuspend", restoreEntries=True)
    assert _states() == {"first-agent": "removed", "notes-plugin": "listed"}
    assert (_active(old), _active(new)) == (0, 2)
