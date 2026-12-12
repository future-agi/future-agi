"""Reviewer renewal applies only to open reviews.

A request a reviewer declined, or one its author replaced with a newer
request, moves forward only through the author's new revision. The assigned
reviewer's renewal preview and renewal both answer 409 review_conflict for
it, and the inbox does not flag it as needing renewal. A renewal whose
receipt is already recorded still replays.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from django.utils import timezone

from model_hub.models.skills_hub_r3 import HubSkillReleaseRequest
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.labels import set_label
from model_hub.services.skills_hub.r3.release_requests import (
    decide_release_request,
    release_renewal_preview,
    renew_release_request,
)
from model_hub.services.skills_hub.r3.review_inbox import list_review_inbox
from model_hub.tests.skills_hub.r3_l05 import test_release_requests as fixtures

actors = fixtures.actors
candidate = fixtures.candidate
pytestmark = pytest.mark.django_db(transaction=True)


def _move_production_away_and_back(skill, actor, candidate):
    """Make every packet for this skill stale: production moves and returns."""
    for version in (candidate[1], candidate[0]):
        set_label(
            skill=skill,
            actor=actor,
            name="production",
            version_number=version.number,
        )


def _renewal_args(reviewer, request_id):
    """Arguments of a renewal the reviewer previewed while it was allowed."""
    preview = release_renewal_preview(principal=reviewer, request_id=request_id)
    return {
        "principal": reviewer,
        "request_id": request_id,
        "revision": preview["revision"],
        "expected_fingerprint": preview["fingerprint"],
        "idempotency_key": uuid4(),
    }


def _decline(reviewer, request_id, revision, fingerprint):
    return decide_release_request(
        principal=reviewer,
        request_id=request_id,
        revision=revision,
        expected_fingerprint=fingerprint,
        decision="request_changes",
        comment="Request a new packet.",
        idempotency_key=uuid4(),
    )


def _assert_renewal_refused(renewal, status):
    request_id = renewal["request_id"]
    with pytest.raises(SkillsHubError) as preview_error:
        release_renewal_preview(principal=renewal["principal"], request_id=request_id)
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
    row = HubSkillReleaseRequest.objects.get(pk=request_id)
    assert (row.status, row.revision) == (status, renewal["revision"])
    assert row.hub_skill_packets.count() == 1


def test_a_request_the_reviewer_declined_is_not_renewed(
    actors, hub_skill, candidate, hub_actor
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[0])
    request = fixtures.submit(author, reviewer, review)
    request_id = UUID(request["id"])
    _move_production_away_and_back(hub_skill, hub_actor, candidate)
    renewal = _renewal_args(reviewer, request_id)

    declined = _decline(
        reviewer, request_id, request["revision"], review["fingerprint"]
    )
    assert declined["status"] == "changes_requested"

    _assert_renewal_refused(renewal, "changes_requested")


def test_a_request_its_author_replaced_is_not_renewed(
    actors, hub_skill, candidate, hub_actor
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[0])
    replaced = fixtures.submit(author, reviewer, review)
    request_id = UUID(replaced["id"])
    _move_production_away_and_back(hub_skill, hub_actor, candidate)
    renewal = _renewal_args(reviewer, request_id)

    fresh_review = fixtures.preview(author, hub_skill, candidate[0])
    fixtures.submit(author, reviewer, fresh_review)
    assert HubSkillReleaseRequest.objects.get(pk=request_id).status == "superseded"

    _assert_renewal_refused(renewal, "superseded")


def test_a_recorded_renewal_replays_after_the_review_closes(
    actors, hub_skill, candidate, hub_actor
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[0])
    request = fixtures.submit(author, reviewer, review)
    request_id = UUID(request["id"])
    _move_production_away_and_back(hub_skill, hub_actor, candidate)
    renewal = _renewal_args(reviewer, request_id)
    receipt = renew_release_request(**renewal)
    assert receipt["revision"] == request["revision"] + 1

    _decline(reviewer, request_id, receipt["revision"], renewal["expected_fingerprint"])

    replayed = renew_release_request(**renewal)
    fields = ("id", "revision", "status", "renewed_by", "from_revision")
    assert [replayed[key] for key in fields] == [receipt[key] for key in fields]
    row = HubSkillReleaseRequest.objects.get(pk=request_id)
    assert (row.status, row.revision) == ("changes_requested", receipt["revision"])
    assert row.hub_skill_packets.count() == 2


def test_the_inbox_flags_expired_evidence_for_renewal_only_on_open_reviews(
    actors, hub_skill, candidate
):
    author, reviewer = actors
    run = fixtures.text_run(author, hub_skill, candidate[1])
    review = fixtures.preview(
        author,
        hub_skill,
        candidate[1],
        evidence=[
            {"source": "skills_text", "source_id": run.pk, "annotation_revision": 0}
        ],
    )
    request = fixtures.submit(author, reviewer, review)
    request_id = UUID(request["id"])
    _decline(reviewer, request_id, request["revision"], review["fingerprint"])
    run.payload_expires_at = timezone.now() - timedelta(seconds=1)
    run.save(update_fields=["payload_expires_at"])

    [row] = list_review_inbox(principal=reviewer)["results"]

    assert row["status"] == "changes_requested"
    assert row["renewal_required"] is False
