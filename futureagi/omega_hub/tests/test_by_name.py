"""What maintainers may ask for by name: the audit log of an entry, a version, a publisher or a
person, and an appeal with the name that our own mail quotes."""

import pytest

from omega_hub.models import AuditEvent, Entry, Publisher, Submission, Version
from omega_hub.services import community, moderation
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import entry_files, submit, token_client

pytestmark = pytest.mark.django_db

AUDIT = "/omega-hub/v1/review/audit"
APPEALS = "/omega-hub/v1/review/appeals"
ENTRY = "/omega-hub/v1/review/entries/future-agi/first-agent"


def rows(world, **params) -> list[dict]:
    response = world.a.get(AUDIT, {**params, "page_size": 100})
    assert response.status_code == 200, response.content
    return response.json()["results"]


def actions(world, **params) -> list[str]:
    return sorted(row["action"] for row in rows(world, **params))


def upload(world, name="notes-plugin") -> Submission:
    created = submit(token_client(world.token_a), "future-agi", entry_files(name))
    assert created.status_code == 201, created.content
    return Submission.objects.get(pk=created.json()["id"])


def test_an_entrys_name_finds_all_that_happened_to_it(world):
    entry = publish(world, "first-agent")
    upload(world, "notes-plugin")
    world.b.post(
        f"{ENTRY}/remove", {"category": "security issue", "note": "n"}, format="json"
    )
    found = actions(world, about="future-agi/first-agent")
    for action in (
        "submission.received",
        "check.claimed",
        "check.passed",
        "review.approved",
        "version.published",
        "blocklist.added",
        "entry.removed",
    ):
        assert action in found, action
    every = rows(world, about="future-agi/first-agent")
    assert {row["about"] for row in every} == {
        "future-agi/first-agent",
        "future-agi/first-agent@1.0.0",
    }
    # The same rows by the other names of it; without the entry's own by its version.
    assert actions(world, about="hub:future-agi/first-agent") == found
    assert actions(world, about="first-agent") == found
    assert actions(world, about=str(entry.pk)) == ["blocklist.added", "entry.removed"]
    of_version = actions(world, about="future-agi/first-agent@1.0.0")
    assert "review.approved" in of_version and "entry.removed" not in of_version
    assert rows(world, about="future-agi/first-agent@2.0.0") == []


def test_a_former_name_finds_the_rows_and_each_row_has_the_present_one(world):
    publish(world, "first-agent")
    moved = world.b.post(
        f"{ENTRY}/move", {"toName": "tide", "note": "n"}, format="json"
    )
    assert moved.status_code == 200, moved.content
    before = rows(world, about="future-agi/first-agent")
    assert "entry.moved" in {row["action"] for row in before}
    assert {row["about"] for row in before if row["targetType"] == "entry"} == {
        "future-agi/tide"
    }
    assert {row["id"] for row in rows(world, about="future-agi/tide")} == {
        row["id"] for row in before
    }


def test_a_publisher_and_a_person_are_found_by_name(world):
    publish(world, "first-agent")
    mine = rows(world, about="future-agi")
    assert "token.created" in {row["action"] for row in mine}
    assert "c-test" not in {row["about"] for row in mine}
    decided = rows(world, about=world.maint_b.email.upper())
    assert {row["actor"] for row in decided} == {world.maint_b.email}
    for nobody in ("nobody@example.com", "nobody/at-all", "nobody"):
        assert rows(world, about=nobody) == []


def test_a_part_of_an_action_is_enough(world):
    publish(world, "first-agent")
    assert actions(world, action="REVIEW") == ["review.approved"]
    assert actions(world, action="review.approved") == ["review.approved"]


def test_a_row_of_a_waiting_upload_has_the_name_that_was_sent(world):
    created = submit(
        token_client(world.token_a),
        "future-agi",
        entry_files("notes-plugin"),
        name="notes-plugin",
        version="1.0.0",
    ).json()["id"]
    [row] = rows(world, targetId=created)
    assert row["about"] == "future-agi/notes-plugin@1.0.0"


def appeal(client, target_type, target, outcome="granted"):
    return client.post(
        APPEALS,
        {
            "targetType": target_type,
            "targetId": target,
            "outcome": outcome,
            "note": "By mail.",
        },
        format="json",
    )


def test_an_appeal_is_recorded_with_the_name_from_the_mail(world):
    entry = publish(world, "first-agent")
    version = entry.latest_version
    moderation.yank_version(world.maint_b.user, version, "Broken.", by_maintainer=True)
    moderation.remove_entry(world.maint_b.user, entry, "security issue", "n")
    for target_type, name, target in (
        ("version", "future-agi/first-agent@1.0.0", version),
        ("entry", "future-agi/first-agent", entry),
    ):
        assert appeal(world.b, target_type, name).status_code == 403
        recorded = appeal(world.a, target_type, name)
        assert recorded.status_code == 201, recorded.content
        event = AuditEvent.objects.get(pk=recorded.json()["id"])
        assert event.target_id == str(target.pk)


def test_a_rejected_upload_is_appealed_by_its_name(world):
    first, second = upload(world), upload(world, "first-agent")
    for row in (first, second):
        row.name, row.version = "tide", "1.0.0"
        row.save(update_fields=["name", "version"])
    first.status, first.decided_by = Submission.Status.REJECTED, world.maint_b.user
    first.save(update_fields=["status", "decided_by"])
    # The mail was about the rejected one, not about the newer upload.
    recorded = appeal(world.a, "submission", "future-agi/tide@1.0.0")
    assert recorded.status_code == 201, recorded.content
    assert AuditEvent.objects.get(pk=recorded.json()["id"]).target_id == str(first.pk)


@pytest.mark.parametrize(
    ("target_type", "target", "status"),
    [
        ("submission", "tide", 400),
        ("submission", "future-agi/tide", 400),
        ("submission", "future-agi/tide@1.0.0", 404),
        ("version", "future-agi/tide", 400),
        ("entry", "two words", 400),
        ("entry", "future-agi/tide", 404),
        ("publisher", "nobody", 404),
        ("publisher", None, 404),
        ("else", "future-agi", 400),
        ("submission", "00000000-0000-4000-8000-000000000000", 404),
    ],
)
def test_an_appeal_about_nothing_is_refused_with_words(
    world, target_type, target, status
):
    answer = appeal(world.a, target_type, target)
    assert answer.status_code == status, answer.content
    assert answer.json()["error"]["message"]


def test_a_move_a_rename_and_a_lost_badge_can_be_appealed(world):
    publish(world, "first-agent")
    entry = Entry.objects.get()
    world.b.post(f"{ENTRY}/move", {"toName": "tide", "note": "n"}, format="json")
    of_move = appeal(world.a, "entry", "future-agi/first-agent").json()
    assert of_move["state"] == "listed" and of_move["nextStep"].startswith(
        "Move or rename"
    )
    assert appeal(world.b, "entry", str(entry.pk)).status_code == 403

    publisher = "/omega-hub/v1/review/publishers/c-test"
    for step in ("verify", "unverify"):
        done = world.b.post(f"{publisher}/{step}", {"note": "n"}, format="json")
        assert done.status_code == 200, done.content
    lost = appeal(world.a, "publisher", "c-test").json()
    assert lost["nextStep"] == "Verify the publisher on the Publishers page."


def test_the_decision_that_still_stands_is_the_appealed_one(world):
    """A second maintainer renamed the publisher after the first one had suspended it."""
    base = "/omega-hub/v1/review/publishers/c-test"
    assert (
        world.b.post(f"{base}/suspend", {"note": "n"}, format="json").status_code == 200
    )
    renamed = world.a.post(
        f"{base}/rename", {"toHandle": "c-new", "note": "n"}, format="json"
    )
    assert renamed.status_code == 200, renamed.content
    event = community._decision("publisher", str(world.c_pub.pk))
    assert (event.action, event.actor_id) == (
        "publisher.suspended",
        world.maint_b.user.pk,
    )
    # Each of them made a decision that can be appealed, and nobody says which one is meant.
    for decider in (world.a, world.b):
        assert appeal(decider, "publisher", "c-new").status_code == 403


def test_a_block_by_hand_is_found_by_the_name_of_its_version(world):
    publish(world, "first-agent")
    version = Version.objects.get()
    data = {"digest": version.digest, "category": "security issue", "note": "n"}
    block = world.b.post("/omega-hub/v1/review/blocklist", data, format="json").json()
    lift = f"/omega-hub/v1/review/blocklist/{block['id']}/lift"
    assert world.b.post(lift, {}, format="json").status_code == 200
    for name in ("future-agi/first-agent", "future-agi/first-agent@1.0.0"):
        found = rows(world, about=name, targetType="blocked_digest")
        assert [row["action"] for row in found] == [
            "blocklist.lifted",
            "blocklist.added",
        ]
        assert {row["about"] for row in found} == {"future-agi/first-agent@1.0.0"}
    refused = appeal(world.b, "version", "future-agi/first-agent@1.0.0")
    assert refused.status_code == 403


def test_a_publishers_name_finds_the_appeals(world):
    publish(world, "first-agent")
    moderation.unrank(world.maint_b.user, Entry.objects.get(), "quality", "n")
    assert appeal(world.a, "entry", "future-agi/first-agent").status_code == 201
    assert "appeal.granted" in actions(world, about="future-agi")


def test_a_handle_that_looks_like_an_id_is_a_handle_first(world):
    other = str(world.official.pk).replace("-", "")
    handle = f"a{other[1:]}"
    Publisher.objects.filter(pk=world.c_pub.pk).update(handle=handle)
    suspend = f"/omega-hub/v1/review/publishers/{handle}/suspend"
    assert world.b.post(suspend, {"note": "n"}, format="json").status_code == 200
    recorded = appeal(world.a, "publisher", handle)
    assert recorded.status_code == 201, recorded.content
    event = AuditEvent.objects.get(pk=recorded.json()["id"])
    assert event.target_id == str(world.c_pub.pk)
    assert "publisher.suspended" in actions(world, about=handle)


def test_a_filter_with_a_zero_character_is_refused(world):
    for field in ("about", "action", "targetId"):
        assert world.a.get(AUDIT, {field: "a\x00b"}).status_code == 400
