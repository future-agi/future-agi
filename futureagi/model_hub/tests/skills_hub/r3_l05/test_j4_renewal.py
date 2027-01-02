"""J4: explicit reviewer renewal after precondition races (synthetic fixtures).

A race makes an approved packet stale. The assigned reviewer explicitly renews:
the next immutable revision keeps the author's candidate, label, target binding
and evidence selection, reports every changed precondition, starts pending and
can only execute after a new decision. Nothing is refreshed silently.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from model_hub.models.skills_hub_r3 import (
    HubSkillReleasePacket,
    HubSkillReleaseRequest,
)
from model_hub.models.skills_hub_v12 import HubSkillContextBinding
from model_hub.serializers.skills_hub import SkillsConflictError, SkillsError
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.labels import set_label
from model_hub.services.skills_hub.r3.human_review import append_annotation
from model_hub.services.skills_hub.r3.release_requests import (
    decide_release_request,
    execute_release_request,
    get_release_request,
    release_renewal_preview,
    renew_release_request,
)
from model_hub.services.skills_hub.r3.review_inbox import (
    list_review_inbox,
    mark_review_seen,
)
from model_hub.services.skills_hub.v11.governance import set_label_protection
from model_hub.services.skills_hub.v12.credentials import canonical_digest
from model_hub.tests.skills_hub.r3_l05 import test_release_requests as fixtures

actors = fixtures.actors
candidate = fixtures.candidate
pytestmark = pytest.mark.django_db(transaction=True)


def _binding(author, skill, config):
    return HubSkillContextBinding.objects.create(
        organization_id=author.scope.organization_id,
        workspace_id=author.scope.workspace_id,
        context=skill,
        name="runtime",
        kind="runtime",
        selector={"label": "production"},
        update_mode="new_thread",
        profile="test",
        profile_version="1",
        configuration=config,
        configuration_digest=canonical_digest(config),
        expected_report_interval_seconds=60,
    )


def _approved(actors, skill, version, runs, binding=None):
    author, reviewer = actors
    target = (
        {
            "binding_id": str(binding.pk),
            "environment_id": None,
            "revision": binding.revision,
            "configuration_digest": binding.configuration_digest,
        }
        if binding
        else None
    )
    review = fixtures.preview(
        author,
        skill,
        version,
        target=target,
        evidence=[
            {"source": "skills_text", "source_id": run.pk, "annotation_revision": 0}
            for run in runs
        ],
    )
    request = fixtures.submit(author, reviewer, review)
    fixtures.approve(reviewer, request, review)
    return request, review


def _renew(reviewer, request_id):
    preview = release_renewal_preview(principal=reviewer, request_id=request_id)
    receipt = renew_release_request(
        principal=reviewer,
        request_id=request_id,
        revision=preview["revision"],
        expected_fingerprint=preview["fingerprint"],
        idempotency_key=uuid4(),
    )
    return preview, receipt


def _items(changes):
    return sorted(
        change["item"].split(".")[0] + "." + change["item"].split(".")[-1]
        for change in changes
    )


@pytest.mark.parametrize("race", ["annotation", "configuration", "policy"])
def test_reviewer_renewal_after_race_requires_new_decision(
    actors, hub_skill, candidate, hub_actor, race
):
    author, reviewer = actors
    run = fixtures.text_run(author, hub_skill, candidate[1])
    binding = _binding(author, hub_skill, {"fixture": "v1"})
    request, review = _approved(actors, hub_skill, candidate[1], [run], binding)
    request_id = UUID(request["id"])
    if race == "annotation":
        append_annotation(
            principal=author,
            source="skills_text",
            source_id=run.pk,
            annotation_revision=0,
            verdict="agree",
            check_id=None,
            attempt_id=None,
            cited_text="",
            comment="Late confirmation.",
        )
    elif race == "configuration":
        binding.configuration = {"fixture": "v2"}
        binding.configuration_digest = canonical_digest(binding.configuration)
        binding.revision += 1
        binding.save()
    else:
        hub_skill.refresh_from_db()
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="staging",
            version_number=candidate[0].number,
        )
    with pytest.raises(SkillsHubError):
        fixtures.execute(reviewer, request, review)
    preview, receipt = _renew(reviewer, request_id)
    expected = {
        "annotation": {"evidence.annotation_revision"},
        "configuration": {"transition.expected_impact_fingerprint", "target.target"},
        "policy": {"transition.expected_release_revision"},
    }[race]
    assert set(_items(preview["changes"])) == expected
    assert preview["removed_evidence"] == []
    assert receipt["revision"] == request["revision"] + 1
    assert receipt["status"] == "pending"
    assert receipt["renewed_by"] == str(reviewer.user_id)
    packet = HubSkillReleasePacket.objects.get(
        request_id=request_id, revision=receipt["revision"]
    )
    # The author's selections survive; only preconditions are rebased.
    assert packet.packet["candidate_version_id"] == str(candidate[1].pk)
    assert packet.packet["target"]["binding_id"] == str(binding.pk)
    assert [ref["source_id"] for ref in packet.packet["evidence"]] == [str(run.pk)]
    # The old approval never carries forward.
    with pytest.raises(SkillsHubError) as old:
        fixtures.execute(reviewer, request, review)
    assert old.value.code == "review_conflict"
    renewed = {"id": request["id"], "revision": receipt["revision"]}
    current = {"fingerprint": preview["fingerprint"]}
    with pytest.raises(SkillsHubError) as unapproved:
        fixtures.execute(reviewer, renewed, current)
    assert unapproved.value.code == "review_conflict"
    fixtures.approve(reviewer, renewed, current)
    result = fixtures.execute(reviewer, renewed, current)
    assert result["post_move_state"]["version"] == candidate[1].number
    assert (
        result["currentness_at_action"]["packet_fingerprint"] == preview["fingerprint"]
    )


def test_expiry_keeps_metadata_row_and_renewal_removes_only_expired_evidence(
    actors, hub_skill, candidate
):
    author, reviewer = actors
    older = fixtures.text_run(author, hub_skill, candidate[1])
    newer = fixtures.text_run(author, hub_skill, candidate[1])
    request, review = _approved(actors, hub_skill, candidate[1], [older, newer])
    request_id = UUID(request["id"])
    older.payload_expires_at = timezone.now() - timedelta(seconds=1)
    older.save(update_fields=["payload_expires_at"])
    with pytest.raises(SkillsHubError) as refused:
        fixtures.execute(reviewer, request, review)
    assert refused.value.code == "evidence_expired"
    inbox = list_review_inbox(principal=reviewer)
    assert inbox["count"] == 1
    row = inbox["results"][0]
    assert row["renewal_required"] is True
    assert "packet" not in row
    mark_review_seen(principal=reviewer, request_id=request_id, revision=1)
    preview, receipt = _renew(reviewer, request_id)
    assert preview["removed_evidence"] == [
        {
            "source": "skills_text",
            "source_id": str(older.pk),
            "reason": "evidence_expired",
        }
    ]
    assert [ref["source_id"] for ref in preview["packet"]["evidence"]] == [
        str(newer.pk)
    ]
    assert (
        list_review_inbox(principal=reviewer)["results"][0]["renewal_required"] is False
    )
    renewed = {"id": request["id"], "revision": receipt["revision"]}
    current = {"fingerprint": preview["fingerprint"]}
    fixtures.approve(reviewer, renewed, current)
    assert fixtures.execute(reviewer, renewed, current)["post_move_state"][
        "version"
    ] == (candidate[1].number)


def test_inbox_marks_approved_request_paused_after_rule_change(
    actors, hub_skill, candidate
):
    _, reviewer = actors
    request, _ = _approved(actors, hub_skill, candidate[1], [])

    def assigned_row(status):
        [row] = list_review_inbox(principal=reviewer, status=status)["results"]
        assert row["id"] == request["id"]
        return row

    assert not assigned_row("approved")["renewal_required"]
    hub_skill.refresh_from_db()
    original = list(hub_skill.protected_label_names)
    changed = set_label_protection(
        principal=reviewer,
        skill_id=hub_skill.pk,
        protected_label_names=[*original, "inbox-guard"],
        expected_release_revision=hub_skill.release_revision,
    )
    set_label_protection(
        principal=reviewer,
        skill_id=hub_skill.pk,
        protected_label_names=original,
        expected_release_revision=changed["release_revision"],
    )
    # The visible rule is back at its old value, but the decision is not current.
    assert assigned_row("approved")["renewal_required"]
    _renew(reviewer, UUID(request["id"]))
    assert not assigned_row("pending")["renewal_required"]


def test_renewal_actor_currentness_and_cas(actors, hub_skill, candidate, hub_actor):
    author, reviewer = actors
    request, review = _approved(actors, hub_skill, candidate[1], [])
    request_id = UUID(request["id"])
    with pytest.raises(SkillsHubError) as current:
        release_renewal_preview(principal=reviewer, request_id=request_id)
    assert current.value.code == "review_current"
    hub_skill.refresh_from_db()
    set_label(skill=hub_skill, actor=hub_actor, name="staging", version_number=1)
    with pytest.raises(SkillsHubError) as own:
        release_renewal_preview(principal=author, request_id=request_id)
    assert own.value.code == "permission_denied"
    preview = release_renewal_preview(principal=reviewer, request_id=request_id)
    hub_skill.refresh_from_db()
    set_label(skill=hub_skill, actor=hub_actor, name="canary", version_number=1)
    with pytest.raises(SkillsHubError) as moved:
        renew_release_request(
            principal=reviewer,
            request_id=request_id,
            revision=preview["revision"],
            expected_fingerprint=preview["fingerprint"],
            idempotency_key=uuid4(),
        )
    assert moved.value.code == "review_stale"
    with pytest.raises(SkillsHubError) as revision:
        renew_release_request(
            principal=reviewer,
            request_id=request_id,
            revision=preview["revision"] + 1,
            expected_fingerprint=preview["fingerprint"],
            idempotency_key=uuid4(),
        )
    assert revision.value.code == "review_conflict"
    key = uuid4()
    again = release_renewal_preview(principal=reviewer, request_id=request_id)
    body = {
        "principal": reviewer,
        "request_id": request_id,
        "revision": again["revision"],
        "expected_fingerprint": again["fingerprint"],
    }
    first = renew_release_request(**body, idempotency_key=key)
    assert renew_release_request(**body, idempotency_key=key) == first
    assert HubSkillReleasePacket.objects.filter(request_id=request_id).count() == 2


def test_renewal_http_contract(actors, hub_skill, candidate, organization, workspace):
    author, reviewer = actors
    run = fixtures.text_run(author, hub_skill, candidate[1])
    request, _ = _approved(actors, hub_skill, candidate[1], [run])
    append_annotation(
        principal=author,
        source="skills_text",
        source_id=run.pk,
        annotation_revision=0,
        verdict="agree",
        check_id=None,
        attempt_id=None,
        cited_text="",
        comment="Late confirmation.",
    )
    key = OrgApiKey.objects.create(
        name="Synthetic reviewer",
        type="user",
        user_id=reviewer.user_id,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    path = f"/model-hub/skills/release-requests/{request['id']}/renewal/"
    shown = client.get(path)
    assert shown.status_code == 200, shown.data
    body = shown.data["result"]
    assert body["status"] == "approved"
    assert body["subject_id"] == str(hub_skill.pk)
    assert [change["after"] for change in body["changes"]] == [1]
    renewed = client.post(
        path,
        {"revision": body["revision"], "expected_fingerprint": body["fingerprint"]},
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert renewed.status_code == 200, renewed.data
    assert renewed.data["result"]["revision"] == body["revision"] + 1
    assert renewed.data["result"]["status"] == "pending"


def test_review_responses_are_never_cacheable(
    actors, hub_skill, candidate, organization, workspace
):
    # A heuristically cached 410 detail would hide the renewed revision from
    # the reviewer's browser; success and error responses are both no-store.
    author, reviewer = actors
    older = fixtures.text_run(author, hub_skill, candidate[1])
    newer = fixtures.text_run(author, hub_skill, candidate[1])
    request, _ = _approved(actors, hub_skill, candidate[1], [older, newer])
    key = OrgApiKey.objects.create(
        name="Synthetic reviewer",
        type="user",
        user_id=reviewer.user_id,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    path = f"/model-hub/skills/release-requests/{request['id']}/"
    current = client.get(path)
    assert current.status_code == 200, current.data
    assert current["Cache-Control"] == "private, no-store"
    older.payload_expires_at = timezone.now() - timedelta(seconds=1)
    older.save(update_fields=["payload_expires_at"])
    expired = client.get(path)
    assert expired.status_code == 410
    assert expired["Cache-Control"] == "private, no-store"
    renewal = client.get(path + "renewal/")
    assert renewal["Cache-Control"] == "private, no-store"
    body = renewal.data["result"]
    renewed = client.post(
        path + "renewal/",
        {"revision": body["revision"], "expected_fingerprint": body["fingerprint"]},
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert renewed.status_code == 200, renewed.data
    after = client.get(path)
    assert after.status_code == 200, after.data
    assert after["Cache-Control"] == "private, no-store"
    assert [ref["source_id"] for ref in after.data["result"]["packet"]["evidence"]] == [
        str(newer.pk)
    ]


@pytest.mark.parametrize(
    "closed_status", ["changes_requested", "superseded", "released"]
)
def test_closed_release_requests_cannot_be_renewed_or_flagged_for_renewal(
    actors, hub_skill, candidate, hub_actor, closed_status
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
    if closed_status == "changes_requested":
        decide_release_request(
            principal=reviewer,
            request_id=request_id,
            revision=request["revision"],
            expected_fingerprint=review["fingerprint"],
            decision="request_changes",
            comment="Close this request; author should submit a fresh one.",
            idempotency_key=uuid4(),
        )
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="production",
            version_number=candidate[0].number,
        )
    elif closed_status == "released":
        decide_release_request(
            principal=reviewer,
            request_id=request_id,
            revision=request["revision"],
            expected_fingerprint=review["fingerprint"],
            decision="approve",
            comment="Approved for release.",
            idempotency_key=uuid4(),
        )
        execute_release_request(
            principal=reviewer,
            request_id=request_id,
            revision=request["revision"],
            expected_fingerprint=review["fingerprint"],
            idempotency_key=uuid4(),
        )
    else:
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="production",
            version_number=candidate[0].number,
        )
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="production",
            version_number=candidate[1].number,
        )
        fresh_review = fixtures.preview(
            author,
            hub_skill,
            candidate[1],
            evidence=[
                {"source": "skills_text", "source_id": run.pk, "annotation_revision": 0}
            ],
        )
        fixtures.submit(author, reviewer, fresh_review)

    # Expire the attached evidence so review_inbox hits the retention-expiry path.
    run.payload_expires_at = timezone.now() - timedelta(seconds=1)
    run.save(update_fields=["payload_expires_at"])

    before = HubSkillReleaseRequest.objects.get(pk=request_id)
    assert before.status == closed_status

    with pytest.raises(SkillsHubError) as preview_err:
        release_renewal_preview(principal=reviewer, request_id=request_id)
    assert (preview_err.value.code, preview_err.value.status) == (
        "review_conflict",
        409,
    )
    assert preview_err.value.detail == {
        "request_id": str(request_id),
        "revision": before.revision,
        "status": closed_status,
        "subject_id": str(hub_skill.pk),
        "subject_kind": hub_skill.kind,
        "name": hub_skill.name,
        "author_id": str(author.user_id),
    }

    for actor in (author, reviewer):
        with pytest.raises(SkillsHubError) as detail_err:
            get_release_request(principal=actor, request_id=request_id)
        assert (detail_err.value.code, detail_err.value.status) == (
            "evidence_expired",
            410,
        )
        assert detail_err.value.detail == preview_err.value.detail

    with pytest.raises(SkillsHubError) as renew_err:
        renew_release_request(
            principal=reviewer,
            request_id=request_id,
            revision=before.revision,
            expected_fingerprint=review["fingerprint"],
            idempotency_key=uuid4(),
        )
    assert (renew_err.value.code, renew_err.value.status) == ("review_conflict", 409)

    after = HubSkillReleaseRequest.objects.get(pk=request_id)
    assert after.status == closed_status
    assert after.revision == before.revision

    inbox = list_review_inbox(principal=reviewer, status=closed_status)
    matching = [row for row in inbox["results"] if row["id"] == str(request_id)]
    assert len(matching) == 1
    assert matching[0]["renewal_required"] is False


def test_closed_release_request_http_errors_match_openapi_serializers(
    actors, hub_skill, candidate, organization, workspace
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
    decide_release_request(
        principal=reviewer,
        request_id=request_id,
        revision=request["revision"],
        expected_fingerprint=review["fingerprint"],
        decision="request_changes",
        comment="Close this request before evidence expires.",
        idempotency_key=uuid4(),
    )
    run.payload_expires_at = timezone.now() - timedelta(seconds=1)
    run.save(update_fields=["payload_expires_at"])

    key = OrgApiKey.objects.create(
        name="Synthetic reviewer",
        type="user",
        user_id=reviewer.user_id,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    path = f"/model-hub/skills/release-requests/{request_id}/"

    expired = client.get(path)
    assert expired.status_code == 410
    assert SkillsError(data=expired.data).is_valid(raise_exception=True)
    assert expired.data["detail"]["status"] == "changes_requested"

    conflict = client.get(path + "renewal/")
    assert conflict.status_code == 409
    assert SkillsConflictError(data=conflict.data).is_valid(raise_exception=True)
    assert conflict.data["detail"]["status"] == "changes_requested"


def test_a_recorded_renewal_replays_after_the_review_closes(
    actors, hub_skill, candidate, hub_actor
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[0])
    request = fixtures.submit(author, reviewer, review)
    request_id = UUID(request["id"])
    for version in (candidate[1], candidate[0]):
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="production",
            version_number=version.number,
        )
    preview = release_renewal_preview(principal=reviewer, request_id=request_id)
    renewal = {
        "principal": reviewer,
        "request_id": request_id,
        "revision": preview["revision"],
        "expected_fingerprint": preview["fingerprint"],
        "idempotency_key": uuid4(),
    }
    receipt = renew_release_request(**renewal)
    assert receipt["revision"] == request["revision"] + 1

    decide_release_request(
        principal=reviewer,
        request_id=request_id,
        revision=receipt["revision"],
        expected_fingerprint=renewal["expected_fingerprint"],
        decision="request_changes",
        comment="Request a new packet.",
        idempotency_key=uuid4(),
    )

    replayed = renew_release_request(**renewal)
    fields = ("id", "revision", "status", "renewed_by", "from_revision")
    assert [replayed[key] for key in fields] == [receipt[key] for key in fields]
    row = HubSkillReleaseRequest.objects.get(pk=request_id)
    assert (row.status, row.revision) == ("changes_requested", receipt["revision"])
    assert row.hub_skill_packets.count() == 2
