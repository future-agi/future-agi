"""Unrank, moves, the blocklist, reserved words, appeals and picks (SPEC §2.3, §3.3, §3.4, §5.5)."""

import json
from datetime import timedelta

import pytest
from django.utils import timezone

from omega_hub import reserved
from omega_hub.models import (
    AuditEvent,
    BlockedDigest,
    DownloadDaily,
    Entry,
    Like,
    Publisher,
    Report,
    Submission,
    Version,
)
from omega_hub.services import moderation
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import entry_files, submit, token_client

pytestmark = pytest.mark.django_db
VENDORED_RESERVED = (
    reserved.RESERVED_FILE.parents[3]
    / "services"
    / "omega-hub-checker"
    / "vendor"
    / "reserved.json"
)


def two_entries(world):
    first = publish(world, "first-agent")
    notes = publish(world, "notes-plugin")
    return first, notes


def refs_of(client, query=""):
    return [
        card["ref"]
        for card in client.get(f"/omega-hub/v1/entries{query}").json()["results"]
    ]


def test_unranked_entry_leaves_every_sort_and_picks_but_stays_in_search_and_installable(
    world,
):
    first, notes = two_entries(world)
    world.b.post(
        "/omega-hub/v1/review/picks",
        {"entry": "future-agi/notes-plugin", "why": "A clean example of a plugin."},
        format="json",
    )
    response = world.b.post(
        "/omega-hub/v1/review/entries/future-agi/notes-plugin/unrank",
        {"reason": "quality", "note": "Thin README."},
        format="json",
    )
    assert response.status_code == 200, response.content
    for sort in ("trending", "new", "likes", "installs"):
        assert refs_of(world.c, f"?sort={sort}") == ["future-agi/first-agent"], sort
    assert world.c.get("/omega-hub/v1/picks").json() == []
    found = refs_of(world.c, "?q=agent")
    assert found[-1] == "future-agi/notes-plugin" and "future-agi/first-agent" in found
    assert (
        world.c.get(
            "/omega-hub/v1/entries/future-agi/notes-plugin/versions/1.0.0/bundle"
        ).status_code
        == 200
    )
    page = world.c.get("/omega-hub/v1/entries/future-agi/notes-plugin").json()
    assert page["ranked"] is False and page["unrankedReason"] == "quality"
    export = world.c.get("/omega-hub/v1/export").json()
    assert (
        next(e for e in export["entries"] if e["name"] == "notes-plugin")["ranked"]
        is False
    )
    world.b.post(
        "/omega-hub/v1/review/entries/future-agi/notes-plugin/rerank",
        {"note": "README fixed."},
        format="json",
    )
    assert "future-agi/notes-plugin" in refs_of(world.c, "?sort=new")


def test_move_keeps_counts_and_redirects_every_old_path(world):
    entry = publish(world, "first-agent")
    world.c.post("/omega-hub/v1/entries/future-agi/first-agent/like")
    world.c.get("/omega-hub/v1/entries/future-agi/first-agent/versions/1.0.0/bundle")
    moved = world.b.post(
        "/omega-hub/v1/review/entries/future-agi/first-agent/move",
        {"toName": "weather-agent", "note": "Publisher asked for a clearer name."},
        format="json",
    )
    assert moved.status_code == 200, moved.content
    for suffix in ("", "/versions", "/versions/1.0.0", "/versions/1.0.0/bundle"):
        response = world.c.get(f"/omega-hub/v1/entries/future-agi/first-agent{suffix}")
        assert response.status_code == 301, suffix
        assert (
            response["Location"]
            == f"/omega-hub/v1/entries/future-agi/weather-agent{suffix}"
        )
        assert response.json() == {"movedTo": "future-agi/weather-agent"}
    entry.refresh_from_db()
    assert entry.name == "weather-agent" and entry.like_count == 1
    assert Like.objects.filter(entry=entry).count() == 1
    assert DownloadDaily.objects.get(version__entry=entry).count == 1
    export = world.c.get("/omega-hub/v1/export").json()
    assert {
        "from": "future-agi/first-agent",
        "to": "future-agi/weather-agent",
    } in export["redirects"]
    # the old reference is never reused
    taken = submit(
        token_client(world.token_a),
        "future-agi",
        entry_files("first-agent", manifest={"version": "1.0.1"}),
        name="first-agent",
        version="1.0.1",
    )
    assert (
        taken.status_code == 409
        and taken.json()["error"]["code"] == "OMEGA_HUB_REF_TAKEN"
    )
    again = world.b.post(
        "/omega-hub/v1/review/entries/future-agi/weather-agent/move",
        {"toName": "first-agent", "note": "Back to the old name."},
        format="json",
    )
    assert (
        again.status_code == 409
        and again.json()["error"]["code"] == "OMEGA_HUB_REF_TAKEN"
    )


def test_a_submission_whose_manifest_uses_a_moved_name_gets_moved_to_in_context(world):
    publish(world, "first-agent")
    world.b.post(
        "/omega-hub/v1/review/entries/future-agi/first-agent/move",
        {"toName": "weather-agent", "note": "Rename."},
        format="json",
    )
    files = entry_files("first-agent", manifest={"version": "1.0.1"})
    submit(
        token_client(world.token_a), "future-agi", files
    )  # no hint: the checker finds the id
    from omega_hub.tests.helpers import checker_client

    checker = checker_client()
    job = checker.post("/omega-hub/internal/checker/claim").json()
    ctx = checker.post(
        job["contextUrl"], {"name": "first-agent", "version": "1.0.1"}, format="json"
    ).json()
    assert (
        ctx["movedTo"] == "future-agi/weather-agent"
    )  # the checker turns this into U8


def test_publisher_rename_redirects_and_frees_nothing(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    renamed = world.b.post(
        "/omega-hub/v1/review/publishers/c-test/rename",
        {"toHandle": "carol-labs", "note": "Asked."},
        format="json",
    )
    assert renamed.status_code == 200, renamed.content
    assert world.c.get("/omega-hub/v1/entries/c-test/notes-plugin")[
        "Location"
    ].endswith("/entries/carol-labs/notes-plugin")
    assert world.c.get("/omega-hub/v1/publishers/c-test").status_code == 301
    claim = world.c.post(
        "/omega-hub/v1/publishers",
        {"handle": "c-test", "kind": "user", "displayName": "X"},
        format="json",
    )
    assert claim.status_code in (409,)


def test_removal_blocks_every_digest_and_restore_lifts_them(world):
    entry = publish(world, "first-agent")
    version = entry.latest_version
    world.b.post(
        "/omega-hub/v1/review/entries/future-agi/first-agent/remove",
        {"category": "licence issue", "note": "Copied GPL code."},
        format="json",
    )
    blocklist = world.c.get("/omega-hub/v1/blocklist")
    body = blocklist.json()
    assert body["schema"] == "omega-hub-blocklist/v1"
    assert body["entries"][0]["digests"] == [version.digest]
    assert body["entries"][0]["bundleSha256"] == [version.bundle_sha256]
    assert (
        "GPL" not in blocklist.content.decode()
        and world.maint_b.email not in blocklist.content.decode()
    )
    assert (
        world.c.get(
            "/omega-hub/v1/blocklist", HTTP_IF_NONE_MATCH=blocklist["ETag"]
        ).status_code
        == 304
    )
    tomb = world.c.get("/omega-hub/v1/export").json()["tombstones"]
    assert (
        tomb[0]["ref"] == "future-agi/first-agent"
        and tomb[0]["category"] == "licence issue"
    )
    world.b.post(
        "/omega-hub/v1/review/entries/future-agi/first-agent/restore",
        {"note": "Licence fixed."},
        format="json",
    )
    assert world.c.get("/omega-hub/v1/blocklist").json()["entries"] == []
    assert (
        world.c.get("/omega-hub/v1/entries/future-agi/first-agent").status_code == 200
    )


def test_bare_digest_blocklist(world):
    digest = "sha256:" + "a" * 64
    added = world.b.post(
        "/omega-hub/v1/review/blocklist",
        {
            "digest": digest,
            "category": "security issue",
            "note": "Malicious copy on a forum.",
        },
        format="json",
    )
    assert added.status_code == 201
    assert (
        world.c.get("/omega-hub/v1/blocklist").json()["digests"][0]["digest"] == digest
    )
    world.b.post(f"/omega-hub/v1/review/blocklist/{added.json()['id']}/lift")
    assert world.c.get("/omega-hub/v1/blocklist").json()["digests"] == []


@pytest.mark.parametrize(
    "handle",
    [
        "verified-tools",
        "acme-official",
        "official",
        "staff-pick",
        "review",
        "future-agi",
    ],
)
def test_reserved_handles_are_refused(world, handle):
    response = world.c.post(
        "/omega-hub/v1/publishers",
        {"handle": handle, "kind": "user", "displayName": "X"},
        format="json",
    )
    assert response.status_code in (400, 409)
    assert response.json()["error"]["code"] in (
        "OMEGA_HUB_HANDLE_RESERVED",
        "OMEGA_HUB_HANDLE_TAKEN",
    )


def test_reserved_display_name_and_tags(world):
    response = world.c.patch(
        "/omega-hub/v1/publishers/c-test",
        {"displayName": "Acme Official"},
        format="json",
    )
    assert (
        response.status_code == 400
        and response.json()["error"]["code"] == "OMEGA_HUB_DISPLAY_NAME_RESERVED"
    )
    assert reserved.tag_is_reserved("staff pick") and reserved.tag_is_reserved(
        "Staff_Pick"
    )
    assert reserved.tag_is_reserved("community") and not reserved.tag_is_reserved(
        "weather"
    )
    assert not reserved.reserved_word_in("Future AGI Official", "future-agi")


def test_reserved_json_is_vendored_byte_for_byte_into_the_checker():
    if not VENDORED_RESERVED.exists():
        pytest.skip("services/omega-hub-checker not present in this slice")
    assert VENDORED_RESERVED.read_bytes() == reserved.RESERVED_FILE.read_bytes()


def test_the_maintainer_who_decided_cannot_record_the_appeal(world):
    publish(world, "first-agent")
    world.b.post(
        "/omega-hub/v1/review/entries/future-agi/first-agent/unrank",
        {"reason": "misleading listing", "note": "Claims it books flights."},
        format="json",
    )
    entry_id = str(Entry.objects.get().pk)
    own = world.b.post(
        "/omega-hub/v1/review/appeals",
        {
            "targetType": "entry",
            "targetId": entry_id,
            "outcome": "granted",
            "note": "I changed my mind.",
        },
        format="json",
    )
    assert (
        own.status_code == 403
        and own.json()["error"]["code"] == "OMEGA_HUB_APPEAL_SELF"
    )
    other = world.a.post(
        "/omega-hub/v1/review/appeals",
        {
            "targetType": "entry",
            "targetId": entry_id,
            "outcome": "upheld",
            "note": "The listing still misleads.",
        },
        format="json",
    )
    assert other.status_code == 201 and other.json()["action"] == "appeal.upheld"
    assert (other.json()["state"], other.json()["nextStep"]) == ("unranked", None)


def _appeal(client, target_type, target_id, outcome="granted"):
    data = {"targetType": target_type, "targetId": str(target_id), "outcome": outcome}
    response = client.post(
        "/omega-hub/v1/review/appeals", {**data, "note": "A mistake."}, format="json"
    )
    assert response.status_code == 201, response.content
    return response.json()["state"], response.json()["nextStep"]


def test_a_granted_appeal_says_what_is_still_to_do(world):
    """Recording it changes nothing by itself, so the answer names the state and the next step."""
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    entry = Entry.objects.select_related("publisher").get()
    page = "/omega-hub/v1/review/entries/c-test/notes-plugin"
    note = {"note": "It sends mail."}

    world.b.post(
        f"{page}/unrank", {**note, "reason": "misleading listing"}, format="json"
    )
    assert _appeal(world.a, "entry", entry.pk) == (
        "unranked",
        "Rank the entry again on its page.",
    )
    world.b.post(
        f"{page}/remove", {**note, "category": "breaks Hub rules"}, format="json"
    )
    removed = ("removed", "Restore the entry on its page.")
    assert _appeal(world.a, "entry", entry.pk) == removed
    assert _appeal(world.a, "entry", entry.pk, "upheld") == ("removed", None)
    assert Entry.objects.get().status == "removed"
    assert world.a.post(f"{page}/restore", note, format="json").status_code == 200
    state, step = _appeal(world.a, "entry", entry.pk)
    assert state != "removed" and step != removed[1]

    publisher = "/omega-hub/v1/review/publishers/c-test"
    world.b.post(f"{publisher}/suspend", note, format="json")
    assert _appeal(world.a, "publisher", entry.publisher_id) == (
        "suspended",
        "Unsuspend the publisher on the Publishers page.",
    )
    unsuspend = {**note, "restoreEntries": True}
    world.a.post(f"{publisher}/unsuspend", unsuspend, format="json")
    assert _appeal(world.a, "publisher", entry.publisher_id) == ("active", None)


def test_an_ended_suspension_names_the_entries_that_are_still_removed(world):
    for name in ("notes-plugin", "first-agent"):
        publish(world, name, token=world.token_c, publisher="c-test")
    publisher = Entry.objects.first().publisher_id
    note = {"note": "It sends mail."}
    page = "/omega-hub/v1/review/publishers/c-test"
    world.b.post(f"{page}/suspend", note, format="json")
    world.a.post(f"{page}/unsuspend", note, format="json")
    step = "Restore the entries that the suspension removed, each on its page: "
    assert _appeal(world.a, "publisher", publisher) == (
        "active",
        f"{step}first-agent, notes-plugin.",
    )
    entries = "/omega-hub/v1/review/entries/c-test"
    world.a.post(f"{entries}/first-agent/restore", note, format="json")
    assert _appeal(world.a, "publisher", publisher)[1] == f"{step}notes-plugin."
    # Files that may be gone cannot be brought back.
    Entry.objects.filter(name="notes-plugin").update(
        removed_at=timezone.now() - timedelta(days=moderation.REMOVED_DAYS)
    )
    assert _appeal(world.a, "publisher", publisher) == ("active", None)


def test_an_entry_of_a_suspended_publisher_waits_for_the_publisher(world):
    for name in ("notes-plugin", "first-agent"):
        publish(world, name, token=world.token_c, publisher="c-test")
    ids = dict(Entry.objects.values_list("name", "pk"))
    note = {"note": "It sends mail."}
    entries = "/omega-hub/v1/review/entries/c-test"
    remove = {**note, "category": "breaks Hub rules"}
    world.b.post(f"{entries}/first-agent/remove", remove, format="json")
    page = "/omega-hub/v1/review/publishers/c-test"
    world.b.post(f"{page}/suspend", note, format="json")
    first = "Unsuspend the publisher on the Publishers page"
    assert _appeal(world.a, "entry", ids["notes-plugin"]) == (
        "removed",
        f"{first} and bring back the entries there.",
    )
    assert _appeal(world.a, "entry", ids["first-agent"]) == (
        "removed",
        f"{first}, then restore the entry on its page.",
    )
    refused = world.a.post(f"{entries}/first-agent/restore", note, format="json")
    assert refused.status_code == 409


def test_an_unlisted_entry_keeps_its_lower_rank(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    entry = Entry.objects.get()
    page = "/omega-hub/v1/review/entries/c-test/notes-plugin"
    reason = {"note": "It sends mail.", "reason": "misleading listing"}
    world.b.post(f"{page}/unrank", reason, format="json")
    moderation.unlist_entry(world.carol.user, entry)
    assert _appeal(world.a, "entry", entry.pk) == (
        "unlisted",
        "Rank the entry again on its page when it is public again.",
    )
    ranked = world.a.post(f"{page}/rerank", reason, format="json")
    assert ranked.status_code == 200, ranked.content
    assert _appeal(world.a, "entry", entry.pk) == ("unlisted", None)


C_PAGE = "/omega-hub/v1/review/publishers/c-test"
C_ENTRY = "/omega-hub/v1/review/entries/c-test/notes-plugin"
WHY = {"note": "It sends mail.", "reason": "It sends mail."}


def _done(client, path, **data):
    response = client.post(path, {**WHY, **data}, format="json")
    assert response.status_code == 200, response.content
    return response.json()


def test_a_restore_brings_back_what_was_there_before_the_removal(world):
    """The publisher had unlisted it, so the restore must not make it public."""
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    public = "/omega-hub/v1/entries/c-test/notes-plugin"
    publisher = Entry.objects.get().publisher_id
    _done(world.c, f"{public}/unlist")
    _done(world.b, f"{C_PAGE}/suspend")
    _done(world.a, f"{C_PAGE}/unsuspend")
    assert _appeal(world.a, "publisher", publisher)[1].endswith(": notes-plugin.")
    assert _done(world.a, f"{C_ENTRY}/restore")["status"] == "unlisted"
    assert world.c.get(public).status_code == 410
    assert world.c.get("/omega-hub/v1/blocklist").json()["entries"] == []
    assert _appeal(world.a, "publisher", publisher) == ("active", None)
    # A restore of the unlisted entry still lists it.
    assert _done(world.a, f"{C_ENTRY}/restore")["status"] == "listed"
    assert world.c.get(public).status_code == 200
    _done(world.b, f"{C_ENTRY}/remove", category="breaks Hub rules")
    assert _done(world.a, f"{C_ENTRY}/restore")["status"] == "listed"


def test_no_browser_keeps_the_answer_for_a_removed_or_a_moved_entry(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    public = "/omega-hub/v1/entries/c-test/notes-plugin"
    _done(world.b, f"{C_ENTRY}/remove", category="breaks Hub rules")
    gone = world.c.get(public)
    assert (gone.status_code, gone["Cache-Control"]) == (410, "no-store")
    _done(world.a, f"{C_ENTRY}/restore")
    _done(world.a, f"{C_ENTRY}/move", toPublisher="c-test", toName="notes-writer")
    moved = world.c.get(public)
    assert (moved.status_code, moved["Cache-Control"]) == (301, "no-store")


def test_the_steps_for_a_version_whose_entry_is_not_public(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    version = Version.objects.select_related("entry").get()
    undo = "Undo the yank on the entry's page"
    _done(world.b, "/omega-hub/v1/review/versions/c-test/notes-plugin/1.0.0/yank")
    moderation.unlist_entry(world.carol.user, version.entry)
    assert _appeal(world.a, "version", version.pk) == (
        "yanked",
        f"{undo} when it is public again.",
    )
    _done(world.a, f"{C_ENTRY}/restore")
    _done(world.b, f"{C_ENTRY}/remove", category="breaks Hub rules")
    assert _appeal(world.a, "version", version.pk) == (
        "removed",
        f"Restore the entry on its page. {undo}.",
    )
    # The restore lifts the block of the removal, not one with another reason.
    block = BlockedDigest.objects.create(
        digest=version.digest, category="security issue"
    )
    lift = "Lift its block on the Blocklist page."
    assert _appeal(world.a, "version", version.pk)[1] == (
        f"Restore the entry on its page. {lift} {undo}."
    )
    block.delete()
    _done(world.a, f"{C_ENTRY}/restore")
    # Off the Hub before the removal, so it is off after the restore too.
    moderation.unlist_entry(world.carol.user, Entry.objects.get())
    _done(world.b, f"{C_ENTRY}/remove", category="breaks Hub rules")
    assert _appeal(world.a, "version", version.pk)[1] == (
        f"Restore the entry on its page. {undo} when it is public again."
    )
    _done(world.a, f"{C_ENTRY}/restore")
    _done(world.a, f"{C_ENTRY}/restore")
    _done(world.b, f"{C_PAGE}/suspend")
    first = "Unsuspend the publisher on the Publishers page"
    assert _appeal(world.a, "version", version.pk) == (
        "removed",
        f"{first} and bring back the entries there. {undo}.",
    )


def test_the_step_for_an_entry_names_another_block_on_its_files(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    version = Version.objects.select_related("entry").get()
    entry, publisher = version.entry_id, version.entry.publisher_id
    _done(world.b, f"{C_PAGE}/suspend")
    first = "Unsuspend the publisher on the Publishers page"
    assert _appeal(world.a, "entry", entry) == (
        "removed",
        f"{first} and bring back the entries there.",
    )
    BlockedDigest.objects.create(digest=version.digest, category="security issue")
    blocked = (
        "The files of notes-plugin are on the blocklist for another reason. "
        "Lift the block if it is wrong. Otherwise a restore leaves the blocked version off the Hub."
    )
    assert _appeal(world.a, "entry", entry) == (
        "removed",
        f"{first}, then restore the entry on its page. {blocked}",
    )
    _done(world.a, f"{C_PAGE}/unsuspend", restoreEntries=True)
    assert _appeal(world.a, "entry", entry) == (
        "removed",
        f"Restore the entry on its page. {blocked}",
    )
    assert _appeal(world.a, "publisher", publisher) == (
        "active",
        "Restore the entries that the suspension removed, each on its page: "
        f"notes-plugin. {blocked}",
    )


def test_the_step_for_a_rejected_upload_is_not_refused(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    Submission.objects.update(status="rejected", decided_by=world.maint_b.user)
    upload = Submission.objects.get()
    taken = "upload it with a new version number, because this one is taken."
    assert _appeal(world.a, "submission", upload.pk) == (
        "rejected",
        f"The publisher can {taken}",
    )
    _done(world.b, f"{C_PAGE}/suspend")
    first = "Unsuspend the publisher on the Publishers page"
    back = f"{first} and bring back the entries there. Then the publisher can"
    assert _appeal(world.a, "submission", upload.pk)[1] == f"{back} {taken}"
    Submission.objects.update(version="1.0.1")
    again = "upload the version again."
    assert _appeal(world.a, "submission", upload.pk)[1] == f"{back} {again}"
    Submission.objects.update(name="another-plugin")
    assert _appeal(world.a, "submission", upload.pk)[1] == (
        f"{first}, then the publisher can {again}"
    )


def _uploads(world, name, version):
    files = entry_files("notes-plugin", manifest={"id": name, "version": version})
    return submit(
        token_client(world.token_c), "c-test", files, name=name, version=version
    )


def test_the_step_for_a_rejected_upload_looks_at_its_entry(world):
    """Each step is taken, and the upload it speaks of is not refused then."""
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    Submission.objects.update(
        status="rejected", decided_by=world.maint_b.user, version="1.0.1"
    )
    upload = Submission.objects.get()

    def step():
        return _appeal(world.a, "submission", upload.pk)[1]

    _done(world.b, f"{C_ENTRY}/remove", category="breaks Hub rules")
    assert step() == (
        "Restore the entry on its page. Then the publisher can upload the version again."
    )
    assert _uploads(world, "notes-plugin", "1.0.1").status_code == 410
    _done(world.a, f"{C_ENTRY}/restore")
    _done(world.a, f"{C_ENTRY}/move", toPublisher="c-test", toName="notes-writer")
    assert step() == (
        "The publisher can upload the version again as c-test/notes-writer."
    )
    assert _uploads(world, "notes-plugin", "1.0.1").status_code == 409
    assert _uploads(world, "notes-writer", "1.0.1").status_code in (200, 201, 202)
    Submission.objects.filter(pk=upload.pk).update(version="1.0.0")
    assert step() == (
        "The publisher can upload it as c-test/notes-writer with a new version number, "
        "because this one is taken."
    )
    writer = "/omega-hub/v1/review/entries/c-test/notes-writer"
    _done(world.a, f"{writer}/move", toPublisher="future-agi", toName="notes-writer")
    assert step() == (
        "The publisher can upload it under another name, because the entry belongs to "
        "@future-agi now."
    )
    Publisher.objects.filter(handle="c-test").update(erased_at=timezone.now())
    assert step() is None


def _unlisted_then_removed(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    public = "/omega-hub/v1/entries/c-test/notes-plugin"
    _done(world.c, f"{public}/unlist")
    _done(world.b, f"{C_ENTRY}/remove", category="breaks Hub rules")
    return public


def test_a_restore_decided_on_an_old_page_is_refused(world):
    public = _unlisted_then_removed(world)
    read = world.c.get(public).json()["tombstone"]["at"]
    assert _done(world.a, f"{C_ENTRY}/restore", removedAt=read)["status"] == "unlisted"
    late = world.b.post(f"{C_ENTRY}/restore", {**WHY, "removedAt": read}, format="json")
    assert late.status_code == 409, late.content
    assert "This entry has changed since you opened" in late.json()["error"]["message"]
    assert Entry.objects.get().status == "unlisted"
    read = world.c.get(public).json()["tombstone"]["at"]
    assert _done(world.b, f"{C_ENTRY}/restore", removedAt=read)["status"] == "listed"


def test_a_restore_keeps_when_and_by_whom_the_entry_was_unlisted(world):
    public = _unlisted_then_removed(world)
    for _ in range(2):
        _done(world.a, f"{C_ENTRY}/restore")
        stone = world.c.get(public).json()["tombstone"]
        assert (stone["category"], stone["at"]) == (
            "publisher's request",
            AuditEvent.objects.get(action="entry.unlisted").at.isoformat(),
        )
        _done(world.b, f"{C_ENTRY}/remove", category="breaks Hub rules")
    assert AuditEvent.objects.get(action="entry.unlisted").actor == world.carol.user


def test_a_report_says_that_its_restore_left_the_entry_off(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    report = Report.objects.create(
        entry=Entry.objects.get(), reason="other", details="It sends mail to strangers."
    )
    _done(world.c, "/omega-hub/v1/entries/c-test/notes-plugin/unlist")
    _done(world.b, f"{C_ENTRY}/remove", category="breaks Hub rules")
    path = f"/omega-hub/v1/review/reports/{report.pk}/resolve"
    answer = _done(world.a, path, action="restore")
    assert (answer["status"], answer["entryStatus"]) == ("actioned", "unlisted")
    assert answer["publisherDeleted"] is False


def test_a_second_report_does_not_make_an_unlisted_entry_public(world):
    _unlisted_then_removed(world)
    first, second = (
        Report.objects.create(
            entry=Entry.objects.get(), reason="other", details="It sends mail."
        )
        for _ in range(2)
    )
    reports = "/omega-hub/v1/review/reports"
    _done(world.a, f"{reports}/{first.pk}/resolve", action="restore")
    assert Entry.objects.get().status == "unlisted"
    late = world.b.post(
        f"{reports}/{second.pk}/resolve", {**WHY, "action": "restore"}, format="json"
    )
    assert late.status_code == 409, late.content
    assert "publisher had unlisted it" in late.json()["error"]["message"]
    assert Entry.objects.get().status == "unlisted"
    second.refresh_from_db()
    assert second.status == "open"


def test_the_steps_for_a_version_and_an_upload(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    version = Version.objects.get()
    yanked = world.b.post(
        "/omega-hub/v1/review/versions/c-test/notes-plugin/1.0.0/yank",
        {"reason": "It sends mail."},
        format="json",
    )
    assert yanked.status_code == 200, yanked.content
    assert _appeal(world.a, "version", version.pk) == (
        "yanked",
        "Undo the yank on the entry's page.",
    )
    block = BlockedDigest.objects.create(
        digest=version.digest, category="security issue"
    )
    assert _appeal(world.a, "version", version.pk) == (
        "yanked",
        "Lift its block on the Blocklist page. Undo the yank on the entry's page.",
    )
    block.delete()
    undone = world.b.post(
        "/omega-hub/v1/review/versions/c-test/notes-plugin/1.0.0/unyank",
        {"note": "The appeal was granted."},
        format="json",
    )
    assert undone.status_code == 200, undone.content
    assert _appeal(world.a, "version", version.pk) == ("approved", None)
    Submission.objects.update(
        status="rejected", decided_by=world.maint_b.user, version="1.0.1"
    )
    assert _appeal(world.a, "submission", Submission.objects.get().pk) == (
        "rejected",
        "The publisher can upload the version again.",
    )


def test_suspension_removes_entries_and_revokes_tokens(world):
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    response = world.b.post(
        "/omega-hub/v1/review/publishers/c-test/suspend",
        {"note": "Malware in 1.0.0."},
        format="json",
    )
    assert response.status_code == 200, response.content
    assert world.c.get("/omega-hub/v1/entries/c-test/notes-plugin").status_code == 410
    assert token_client(world.token_c).get("/omega-hub/v1/me").status_code in (401, 403)
    assert (
        world.c.get("/omega-hub/v1/blocklist").json()["entries"][0]["category"]
        == "breaks Hub rules"
    )


def test_a_removed_pick_can_be_picked_again_the_same_week(world):
    publish(world, "first-agent")
    path = "/omega-hub/v1/review/picks"
    first = {
        "entry": "future-agi/first-agent",
        "week": "2027-03-01",
        "why": "It reads a table and explains it.",
    }
    pick = world.b.post(path, first, format="json")
    assert pick.status_code == 201, pick.content
    assert world.b.delete(f"{path}/{pick.json()['id']}").status_code == 204
    assert world.b.get(path).json() == []
    again = {**first, "why": "It is the clearest first agent."}
    assert world.b.post(path, again, format="json").status_code == 201
    (row,) = world.b.get(path).json()
    assert row["why"] == again["why"]
    assert world.b.post(path, again, format="json").status_code == 409


def test_picks_cap_at_six_a_week(world):
    names = ["first-agent", "notes-plugin", "engineering-team"]
    for name in names:
        publish(world, name)
    for name in names:
        ok = world.b.post(
            "/omega-hub/v1/review/picks",
            {"entry": f"future-agi/{name}", "why": "Worth a look this week."},
            format="json",
        )
        assert ok.status_code == 201, ok.content
    picks = world.c.get("/omega-hub/v1/picks").json()
    assert {p["ref"] for p in picks} == {f"future-agi/{n}" for n in names}
    assert json.dumps(picks).count("Worth a look") == 3


YANK = "/omega-hub/v1/review/versions/future-agi/first-agent/1.0.0"


def yanked_first_agent(world):
    publish(world, "first-agent")
    response = world.b.post(
        f"{YANK}/yank", {"reason": "the wrong version"}, format="json"
    )
    assert response.status_code == 200, response.content


def test_a_maintainer_undoes_a_yank_and_the_same_version_is_latest_again(world):
    yanked_first_agent(world)
    assert refs_of(world.c) == []
    assert world.b.post(f"{YANK}/unyank", {}, format="json").status_code == 400
    undone = world.b.post(f"{YANK}/unyank", {"note": "Wrong one."}, format="json")
    assert undone.status_code == 200, undone.content
    assert undone.json() == {"version": "1.0.0", "status": "approved"}
    assert refs_of(world.c) == ["future-agi/first-agent"]
    entry = Entry.objects.get()
    version = entry.latest_version
    assert version.version == "1.0.0"
    assert (version.yanked_reason, version.yanked_by, version.yanked_at) == (
        "",
        None,
        None,
    )
    detail = world.c.get("/omega-hub/v1/entries/future-agi/first-agent/versions/1.0.0")
    assert detail.json()["status"] == "approved"
    assert detail.json()["yankedReason"] is None
    event = AuditEvent.objects.get(action="version.unyanked")
    assert event.data["ref"] == "future-agi/first-agent@1.0.0"
    again = world.b.post(f"{YANK}/unyank", {"note": "Again."}, format="json")
    assert again.status_code == 409
    assert "Somebody may have undone it" in again.json()["error"]["message"]


def test_an_undone_yank_stays_undone_when_the_entry_is_removed_and_restored(world):
    yanked_first_agent(world)
    world.b.post(f"{YANK}/unyank", {"note": "Wrong one."}, format="json")
    base = "/omega-hub/v1/review/entries/future-agi/first-agent"
    world.b.post(
        f"{base}/remove", {"category": "licence issue", "note": "Asked."}, format="json"
    )
    restored = world.b.post(f"{base}/restore", {"note": "Cleared."}, format="json")
    assert restored.status_code == 200, restored.content
    assert Entry.objects.get().latest_version.version == "1.0.0"


def test_a_publisher_yanks_their_own_version_and_cannot_undo_it(world):
    publish(world, "first-agent", token=world.token_c, publisher="c-test")
    yanked = world.c.post(
        "/omega-hub/v1/entries/c-test/first-agent/versions/1.0.0/yank",
        {"reason": "it holds a key"},
        format="json",
    )
    assert yanked.status_code == 200, yanked.content
    undo = "/omega-hub/v1/review/versions/c-test/first-agent/1.0.0/unyank"
    for client in (world.c, token_client(world.token_c)):
        refused = client.post(undo, {"note": "Mine."}, format="json")
        assert refused.status_code in (401, 403), refused.content
    assert Entry.objects.get().latest_version is None


def test_a_blocked_version_stays_yanked(world):
    yanked_first_agent(world)
    version = Entry.objects.get().versions.get()
    BlockedDigest.objects.create(
        digest=version.digest,
        bundle_sha256=version.bundle_sha256,
        category="security issue",
    )
    refused = world.b.post(f"{YANK}/unyank", {"note": "Undo."}, format="json")
    assert refused.status_code == 409, refused.content
    assert "on the blocklist" in refused.json()["error"]["message"]
    assert Entry.objects.get().latest_version is None
