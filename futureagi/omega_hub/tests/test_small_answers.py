"""Answers that tell a person what to do: mails, limits, search by reference, picks, a wrong id."""

from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from omega_hub import errors, rules
from omega_hub.models import EmailOutbox, Entry, Submission
from omega_hub.services import community, notify
from omega_hub.tests.flows import publish

pytestmark = pytest.mark.django_db

REVIEW = "/omega-hub/v1/review"
SIGNS = """The README says "2 cities" & the table isn't there: if (a < b) {}"""


def test_a_mail_shows_the_words_as_they_were_written(world):
    publish(world, token=world.token_c, publisher="c-test")
    path = f"{REVIEW}/versions/c-test/first-agent/1.0.0/yank"
    assert world.b.post(path, {"reason": SIGNS}, format="json").status_code == 200
    mail = EmailOutbox.objects.get(template="moderation")
    assert f"Reason: {SIGNS}" in mail.body
    assert "&quot;" not in mail.body + mail.subject


def test_a_mail_names_one_address_for_an_appeal(world):
    """The sender of our mails is often an address that nobody reads."""
    publish(world, token=world.token_c, publisher="c-test")
    upload = Submission.objects.get()
    upload.decision_reason = "No licence."
    upload.decision = "reject"
    notify.decision(upload, None)
    notify.moderation(
        "removed",
        publisher=upload.publisher,
        ref="c-test/first-agent",
        reason="quality",
    )
    names = {"restored": [], "off": [], "days": 90}
    left = ["c-test/first-agent"]
    notify.unsuspended(upload.publisher, removed=left, gone=[], **names)
    notify.unsuspended(upload.publisher, removed=[], gone=left, **names)
    address = rules.contacts()["security"]
    mails = EmailOutbox.objects.filter(
        template__in=("rejected", "moderation", "unsuspended")
    )
    assert mails.count() == 4
    for mail in mails:
        assert f"write to {address}" in mail.body.replace("Write", "write")
        assert "reply to" not in mail.body.lower() and "exists" not in mail.body


def test_the_publisher_hears_that_an_entry_is_ranked_again(world):
    publish(world, token=world.token_c, publisher="c-test")
    page = f"{REVIEW}/entries/c-test/first-agent"
    words = {"reason": "quality", "note": "Checked."}
    for action in ("unrank", "rerank"):
        assert world.b.post(f"{page}/{action}", words, format="json").status_code == 200
    subjects = EmailOutbox.objects.order_by("created_at").values_list(
        "subject", flat=True
    )
    assert subjects.last() == "Omega Hub: ranked again on c-test/first-agent"


def test_a_limit_is_told_with_its_number_and_a_time(world):
    answers = [
        world.c.post(
            "/omega-hub/v1/me/tokens",
            {"publisher": "c-test", "name": f"token {i}", "days": 30},
            format="json",
        )
        for i in range(11)
    ]
    assert [a.status_code for a in answers] == [201] * 10 + [429]
    said = answers[-1].json()["error"]["message"]
    assert said == "The limit is 10 per day. Try again in about 24 hours."
    assert int(answers[-1]["Retry-After"]) > 86000


@pytest.mark.parametrize(
    ("rate", "wait", "said"),
    [
        ("5/hour", 3600, "The limit is 5 per hour. Try again in about 60 minutes."),
        ("120/min", 42.2, "The limit is 120 per minute. Try again in 43 seconds."),
        ("", 7201, "Try again in about 3 hours."),
    ],
)
def test_the_words_of_a_limit(rate, wait, said):
    assert errors._limit_reached(rate, wait) == said


def _search(q: str) -> list[str]:
    answer = APIClient().get("/omega-hub/v1/entries", {"q": q})
    assert answer.status_code == 200, answer.content
    return [row["ref"] for row in answer.json()["results"]]


def test_a_copied_reference_finds_its_entry(world):
    publish(world)
    publish(world, token=world.token_c, publisher="c-test")
    ref = "future-agi/first-agent"
    for q in (ref, f"hub:{ref}", f"{ref}@1.0.0", f" hub:{ref}@1.0.0 "):
        assert _search(q) == [ref], q
    # Words that name no entry are looked for as words.
    assert _search("c-test/no-such-entry") == []
    assert set(_search("weather")) == {ref, "c-test/first-agent"}
    zero = APIClient().get("/omega-hub/v1/entries", {"q": "a\x00b"})
    assert zero.status_code == 400


def test_an_entry_that_nobody_can_use_is_no_pick(world):
    entry = publish(world, token=world.token_c, publisher="c-test")
    pick = {"entry": entry.ref, "why": "The shortest way to see an agent use a tool."}
    added = world.b.post(f"{REVIEW}/picks", pick, format="json")
    assert added.status_code == 201, added.content
    path = f"{REVIEW}/versions/c-test/first-agent/1.0.0/yank"
    assert world.b.post(path, {"reason": "It leaks."}, format="json").status_code == 200
    assert APIClient().get("/omega-hub/v1/picks").json() == []
    with pytest.raises(errors.HubError) as refused:
        community.add_pick(
            world.maint_b.user, Entry.objects.get(), week=None, why=pick["why"]
        )
    assert "yanked" in str(refused.value.message)


@pytest.mark.parametrize("organization", ["acme", 7, [1], "", None])
def test_an_organization_that_is_none_is_refused_with_words(world, organization):
    answer = world.b.post(
        "/omega-hub/v1/publishers",
        {
            "handle": "acme-tools",
            "kind": "organization",
            "displayName": "Acme",
            "organizationId": organization,
        },
        format="json",
    )
    assert answer.status_code == 403, answer.content
    assert "Admin or Owner" in answer.json()["error"]["message"]
