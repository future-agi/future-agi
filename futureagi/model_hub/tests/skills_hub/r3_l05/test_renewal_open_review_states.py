"""Reviewer renewal applies only to open reviews; a recorded receipt still
replays after the review closes."""

from uuid import uuid4

import pytest

from model_hub.models.skills_hub_r3 import HubSkillReleaseRequest
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.labels import set_label
from model_hub.services.skills_hub.r3.release_requests import (
    release_renewal_preview,
    renew_release_request,
)
from model_hub.tests.skills_hub.r3_l05 import test_release_requests as fixtures

actors = fixtures.actors
candidate = fixtures.candidate
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def stale_review(actors, hub_skill, candidate, hub_actor):
    """A pending review whose packet a label move has made stale, with the
    arguments of a renewal the assigned reviewer has previewed."""
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[1])
    submitted = fixtures.submit(author, reviewer, review)
    row = HubSkillReleaseRequest.objects.get(pk=submitted["id"])
    hub_skill.refresh_from_db()
    set_label(
        skill=hub_skill,
        actor=hub_actor,
        name="staging",
        version_number=candidate[0].number,
    )
    preview = release_renewal_preview(principal=reviewer, request_id=row.pk)
    return row, {
        "principal": reviewer,
        "request_id": row.pk,
        "revision": preview["revision"],
        "expected_fingerprint": preview["fingerprint"],
        "idempotency_key": uuid4(),
    }


@pytest.mark.parametrize("closed", ["changes_requested", "superseded", "released"])
def test_a_closed_review_refuses_renewal_preview_and_renewal(stale_review, closed):
    row, renewal = stale_review
    row.status = closed
    row.save(update_fields=["status"])

    with pytest.raises(SkillsHubError) as preview_error:
        release_renewal_preview(principal=renewal["principal"], request_id=row.pk)
    assert (preview_error.value.status, preview_error.value.code) == (
        409,
        "review_conflict",
    )
    with pytest.raises(SkillsHubError) as renewal_error:
        renew_release_request(**renewal)
    assert (renewal_error.value.status, renewal_error.value.code) == (
        409,
        "review_conflict",
    )
    row.refresh_from_db()
    assert (row.status, row.revision) == (closed, renewal["revision"])
    assert row.hub_skill_packets.count() == 1


def test_a_renewal_receipt_replays_after_the_review_closes(stale_review):
    row, renewal = stale_review
    receipt = renew_release_request(**renewal)
    assert receipt["revision"] == renewal["revision"] + 1
    row.status = "changes_requested"
    row.save(update_fields=["status"])

    assert renew_release_request(**renewal) == receipt
    row.refresh_from_db()
    assert (row.status, row.revision) == ("changes_requested", receipt["revision"])
    assert row.hub_skill_packets.count() == 2
