"""A restore never makes files public that are on the blocklist for another reason, and says so first."""

from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from omega_hub.models import (
    AuditEvent,
    BlockedDigest,
    EmailOutbox,
    Entry,
    Report,
    Version,
)
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import saved

pytestmark = pytest.mark.django_db

PUBLIC = "/omega-hub/v1/entries/c-test/first-agent"
REVIEW = "/omega-hub/v1/review"
PAGE = f"{REVIEW}/entries/c-test/first-agent"
NOTE = {"note": "The appeal was granted."}


def _post(world, path, **data):
    with saved():
        return world.b.post(path, {**NOTE, **data}, format="json")


def _done(world, path, **data):
    answer = _post(world, path, **data)
    assert answer.status_code == 200, answer.content
    return answer.json()


def _refused(world, path, **data) -> str:
    answer = _post(world, path, **data)
    assert answer.status_code == 409, answer.content
    return answer.json()["error"]["message"]


def _states() -> dict[str, str]:
    return dict(Version.objects.values_list("version", "status"))


def _bundle(version) -> int:
    return APIClient().get(f"{PUBLIC}/versions/{version}/bundle").status_code


@pytest.fixture
def blocked(world) -> BlockedDigest:
    """Two versions, the first one blocked for its own reason, and the entry is removed."""
    for version in ("1.0.0", "1.1.0"):
        manifest = {"version": version}
        publish(world, token=world.token_c, publisher="c-test", manifest=manifest)
    old = Version.objects.get(version="1.0.0")
    block = BlockedDigest.objects.create(digest=old.digest, category="security issue")
    _done(world, f"{PAGE}/remove", category="breaks Hub rules")
    return block


def test_the_page_names_the_version_and_the_restore_leaves_it_off(world, blocked):
    tombstone = world.b.get(PUBLIC).json()["tombstone"]
    assert (tombstone["blockedVersions"], tombstone["allBlocked"]) == (["1.0.0"], False)
    # Only a maintainer reads that.
    assert "blockedVersions" not in world.c.get(PUBLIC).json()["tombstone"]
    unsaid = _refused(world, f"{PAGE}/restore")
    assert unsaid.startswith("The files of 1.0.0 are on the blocklist")
    assert _states() == {"1.0.0": "removed", "1.1.0": "removed"}
    assert _done(world, f"{PAGE}/restore", blockedVersions=["1.0.0"])["status"] == (
        "listed"
    )
    assert _states() == {"1.0.0": "removed", "1.1.0": "approved"}
    assert (_bundle("1.0.0"), _bundle("1.1.0")) == (410, 200)
    gone = APIClient().get(f"{PUBLIC}/versions/1.0.0").json()["tombstone"]
    assert gone["category"] == "security issue"
    row = AuditEvent.objects.get(action="entry.restored")
    assert row.data["blockedVersions"] == ["1.0.0"]
    mail = EmailOutbox.objects.get(subject__contains="restored")
    assert mail.subject == "Omega Hub: restored on c-test/first-agent"
    assert "Still off the Hub, its files are blocked: 1.0.0." in mail.body


@pytest.mark.parametrize("yanked", [False, True])
def test_the_lift_of_the_last_block_brings_the_version_back(world, blocked, yanked):
    if yanked:
        _done(world, f"{PAGE}/restore", blockedVersions=["1.0.0"])
        _done(world, f"{REVIEW}/blocklist/{blocked.pk}/lift")
        version = f"{REVIEW}/versions/c-test/first-agent/1.0.0"
        _done(world, f"{version}/yank", reason="It leaks.")
        old = Version.objects.get(version="1.0.0")
        blocked = BlockedDigest.objects.create(
            digest=old.digest, category="security issue"
        )
        _done(world, f"{PAGE}/remove", category="breaks Hub rules")
    second = BlockedDigest.objects.create(
        bundle_sha256=Version.objects.get(version="1.0.0").bundle_sha256,
        category="licence issue",
    )
    _done(world, f"{PAGE}/restore", blockedVersions=["1.0.0"])
    _done(world, f"{REVIEW}/blocklist/{blocked.pk}/lift")
    assert _states()["1.0.0"] == "removed"
    _done(world, f"{REVIEW}/blocklist/{second.pk}/lift")
    assert _states() == {
        "1.0.0": "yanked" if yanked else "approved",
        "1.1.0": "approved",
    }
    assert Entry.objects.get().latest_version.version == "1.1.0"


def test_nothing_is_restored_when_every_version_is_blocked(world, blocked):
    new = Version.objects.get(version="1.1.0")
    second = BlockedDigest.objects.create(digest=new.digest, category="licence issue")
    tombstone = world.b.get(PUBLIC).json()["tombstone"]
    assert tombstone["allBlocked"] is True
    both = ["1.0.0", "1.1.0"]
    assert tombstone["blockedVersions"] == both
    said = _refused(world, f"{PAGE}/restore", blockedVersions=both)
    assert said.endswith("Lift that block on the Blocklist page first.")
    # The entry is removed, so the lift alone brings nothing back.
    _done(world, f"{REVIEW}/blocklist/{second.pk}/lift")
    assert set(_states().values()) == {"removed"}
    # The page that named both is old now.
    old = _refused(world, f"{PAGE}/restore", blockedVersions=both)
    assert old.startswith("The files of 1.0.0 are on the blocklist")
    _done(world, f"{REVIEW}/blocklist/{blocked.pk}/lift")
    old = _refused(world, f"{PAGE}/restore", blockedVersions=["1.0.0"])
    assert old.startswith("The blocklist has changed since you opened this page.")
    _done(world, f"{PAGE}/restore")
    assert set(_states().values()) == {"approved"}


def test_an_unlisted_entry_and_the_reports_desk_keep_to_it_too(world, blocked):
    _done(world, f"{PAGE}/restore", blockedVersions=["1.0.0"])
    unlisted = world.c.post(f"{PUBLIC}/unlist", {}, format="json")
    assert unlisted.status_code == 200, unlisted.content
    report = Report.objects.create(
        entry=Entry.objects.get(),
        reporter=world.carol.user,
        reason="other",
        details="Please bring it back.",
    )
    resolve = f"{REVIEW}/reports/{report.pk}/resolve"
    said = _refused(world, resolve, action="restore")
    assert "Restore the entry on its page, which names them." in said
    assert Entry.objects.get().status == "unlisted"
    _done(world, f"{PAGE}/restore", blockedVersions=["1.0.0"])
    assert _states() == {"1.0.0": "removed", "1.1.0": "approved"}


def test_a_version_also_comes_back_when_a_restore_elsewhere_lifts_its_block(world):
    """The block that kept it off was of an entry with the same files, which is restored now."""
    for version in ("1.0.0", "1.1.0"):
        manifest = {"version": version}
        publish(world, token=world.token_c, publisher="c-test", manifest=manifest)
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    old = Version.objects.get(version="1.0.0", entry__name="first-agent")
    Version.objects.filter(entry__name="notes-plugin").update(
        digest=old.digest, bundle_sha256=old.bundle_sha256
    )
    other = f"{REVIEW}/entries/c-test/notes-plugin"
    for page in (PAGE, other):
        _done(world, f"{page}/remove", category="breaks Hub rules")
    _done(world, f"{PAGE}/restore", blockedVersions=["1.0.0"])
    old.refresh_from_db()
    assert old.status == "removed"
    _done(world, f"{other}/restore")
    old.refresh_from_db()
    assert old.status == "approved"
