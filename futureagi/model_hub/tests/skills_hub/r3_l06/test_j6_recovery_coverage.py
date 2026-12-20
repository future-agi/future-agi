"""Recovery is a cohort assertion, never the most successful reporter's state."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from model_hub.models.skills_hub_v12 import (
    HubSkillContextCredential,
    HubSkillContextOperation,
    HubSkillContextReceipt,
    HubSkillContextResolution,
    HubSkillContextSession,
)
from model_hub.services.skills_hub.v12 import consumers
from model_hub.services.skills_hub.v12.consumers import (
    adoption_summary,
    append_receipt,
    check_session_access,
    open_context_session,
)
from model_hub.tests.skills_hub.r3_l06.test_consumers import (
    point,
    receipt_for,
    session_request,
)

pytestmark = pytest.mark.django_db


def summary(principal, context):
    return adoption_summary(principal=principal, context_id=context.pk, window={})[
        "results"
    ][0]


def report(principal, binding, receipt):
    return append_receipt(
        principal=principal, binding_id=binding["id"], receipt=receipt
    )


def assert_unrecovered(row, state="unknown"):
    assert state in row["states"]
    assert "matches_target" not in row["states"]
    assert "pinned_as_intended" not in row["states"]


def test_one_loaded_instance_does_not_hide_an_install_only_instance(
    principal, context, context_version, binding
):
    version = context_version(context)
    point(context, version)
    report(principal, binding, receipt_for(version, stage="instructions_delivered"))
    assert "matches_target" in summary(principal, context)["states"]
    report(principal, binding, receipt_for(version, stage="installed"))
    row = summary(principal, context)
    assert row["loaded"]["version_id"] == str(version.pk)
    assert_unrecovered(row)


def test_unobserved_retained_thread_cannot_be_hidden_by_another_reporter(
    principal, context, context_version, binding, credential
):
    version = context_version(context)
    point(context, version)
    request = session_request()
    opened = open_context_session(
        principal=credential(version),
        binding_id=binding["id"],
        request=request,
        idempotency_key=uuid4(),
    )
    report(principal, binding, receipt_for(version, stage="instructions_delivered"))
    assert_unrecovered(summary(principal, context))
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="instructions_delivered",
            session=opened["session_id"],
            instance=request["incarnation_id"],
        ),
    )
    assert "matches_target" in summary(principal, context)["states"]


def test_expired_unobserved_mapping_is_not_proof_of_thread_closure(
    principal, context, context_version, binding, credential
):
    version = context_version(context)
    point(context, version)
    opened = open_context_session(
        principal=credential(version),
        binding_id=binding["id"],
        request=session_request(),
        idempotency_key=uuid4(),
    )
    report(principal, binding, receipt_for(version, stage="instructions_delivered"))
    HubSkillContextSession.objects.filter(pk=opened["session_id"]).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert_unrecovered(summary(principal, context))


def test_failure_after_delivery_is_not_recovered_until_new_delivery(
    principal, context, context_version, binding
):
    version = context_version(context)
    point(context, version)
    instance = str(uuid4())
    report(
        principal,
        binding,
        receipt_for(version, stage="instructions_delivered", instance=instance),
    )
    report(
        principal,
        binding,
        receipt_for(version, stage="failed", instance=instance, sequence=1),
    )
    assert_unrecovered(summary(principal, context))
    report(
        principal,
        binding,
        receipt_for(
            version, stage="instructions_delivered", instance=instance, sequence=2
        ),
    )
    assert "matches_target" in summary(principal, context)["states"]


def failure_with_trace(version, instance, sequence):
    row = receipt_for(version, stage="failed", instance=instance, sequence=sequence)
    row["details"]["diagnostic_codes"] = ["refund_window_regression"]
    row["details"]["trace_ref"] = {
        "project_id": str(uuid4()),
        "trace_id": "j6-incident-trace",
        "span_id": "refund-decision",
        "start_time": timezone.now().isoformat(),
    }
    return row


def test_retained_incident_is_a_pointer_not_a_verdict_and_survives_recovery(
    principal, context, context_version, binding
):
    version = context_version(context)
    point(context, version)
    assert summary(principal, context)["latest_failure"] is None
    instance = str(uuid4())
    report(
        principal,
        binding,
        receipt_for(version, stage="instructions_delivered", instance=instance),
    )
    report(principal, binding, failure_with_trace(version, instance, 1))
    row = summary(principal, context)
    failure = row["latest_failure"]
    # Only bounded codes and the physical trace reference, never message text.
    assert failure["diagnostic_codes"] == ["refund_window_regression"]
    assert failure["trace_ref"]["trace_id"] == "j6-incident-trace"
    assert failure["version_id"] == str(version.pk)
    assert_unrecovered(row)
    # A later delivery recovers the state, but the incident pointer is retained
    # evidence: recovery never erases what failed.
    report(
        principal,
        binding,
        receipt_for(
            version, stage="instructions_delivered", instance=instance, sequence=2
        ),
    )
    row = summary(principal, context)
    assert "matches_target" in row["states"]
    assert row["latest_failure"]["trace_ref"]["trace_id"] == "j6-incident-trace"


@pytest.mark.parametrize("same_instance", [True, False])
def test_new_heartbeat_cannot_refresh_old_delivery(
    principal, context, context_version, binding, same_instance
):
    version = context_version(context)
    point(context, version)
    instance = str(uuid4())
    old_delivery = receipt_for(
        version, stage="instructions_delivered", instance=instance
    )
    old_delivery["observed_at"] = timezone.now() - timedelta(minutes=5)
    report(principal, binding, old_delivery)
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="resolved" if same_instance else "instructions_delivered",
            instance=instance if same_instance else str(uuid4()),
            sequence=1,
        ),
    )
    assert_unrecovered(summary(principal, context), "stale_observation")


@pytest.mark.parametrize(
    "fault",
    ["expired_credential", "revoked_credential", "expired_mapping", "lost_origin"],
)
def test_historical_delivery_is_not_recovery_of_an_unresumable_thread(
    principal, context, context_version, binding, credential, fault
):
    version = context_version(context)
    point(context, version)
    consumer = credential(version)
    request = session_request()
    opened = open_context_session(
        principal=consumer,
        binding_id=binding["id"],
        request=request,
        idempotency_key=uuid4(),
    )
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="instructions_delivered",
            session=opened["session_id"],
            instance=request["incarnation_id"],
        ),
    )
    assert "matches_target" in summary(principal, context)["states"]
    expired = timezone.now() - timedelta(seconds=1)
    if fault == "expired_credential":
        HubSkillContextCredential.objects.filter(pk=consumer.credential_id).update(
            expires_at=expired
        )
    elif fault == "revoked_credential":
        HubSkillContextCredential.objects.filter(pk=consumer.credential_id).update(
            revoked_at=expired
        )
    elif fault == "expired_mapping":
        HubSkillContextSession.objects.filter(pk=opened["session_id"]).update(
            expires_at=expired
        )
    else:
        HubSkillContextOperation.objects.filter(
            operation="open_session", result_resource_id=opened["session_id"]
        ).delete()
    row = summary(principal, context)
    # Preserve what was observed, without claiming the retained thread can run.
    assert row["loaded"]["version_id"] == str(version.pk)
    assert_unrecovered(row)
    assert row["next_action_code"] == "observe_runtime"


@pytest.mark.parametrize(
    "fault",
    [
        "lost_resolution",
        "wrong_resolution",
        "malformed_resolution",
        "missing_resolution",
        "removed_grant",
        "expanded_grant",
    ],
)
def test_original_grant_mapping_loss_suppresses_historical_target_match(
    principal, context, context_version, binding, credential, fault
):
    from model_hub.services.skills_hub.errors import SkillsHubError

    version = context_version(context)
    point(context, version)
    consumer = credential(version)
    request = session_request()
    opened = open_context_session(
        principal=consumer,
        binding_id=binding["id"],
        request=request,
        idempotency_key=uuid4(),
    )
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="instructions_delivered",
            session=opened["session_id"],
            instance=request["incarnation_id"],
        ),
    )
    assert "matches_target" in summary(principal, context)["states"]
    if fault == "lost_resolution":
        HubSkillContextResolution.objects.filter(pk=opened["resolution_id"]).delete()
    elif fault in {"wrong_resolution", "malformed_resolution", "missing_resolution"}:
        origin = HubSkillContextOperation.objects.get(
            operation="open_session", result_resource_id=opened["session_id"]
        )
        if fault == "missing_resolution":
            del origin.response["resolution_id"]
        else:
            origin.response["resolution_id"] = (
                str(uuid4()) if fault == "wrong_resolution" else "not-a-uuid"
            )
        origin.save(update_fields=["response"])
    else:
        grants = []
        if fault == "expanded_grant":
            # JSONB containment accepts a superset. Session authority instead
            # requires the exact original grant still to be a member.
            original = HubSkillContextResolution.objects.get(pk=opened["resolution_id"])
            grants = [
                {
                    **original.grant,
                    "version_ids": [*original.grant["version_ids"], str(uuid4())],
                }
            ]
        HubSkillContextCredential.objects.filter(pk=consumer.credential_id).update(
            grants=grants
        )
    # The same retained session is unusable at the real managed boundary.
    with pytest.raises(SkillsHubError):
        check_session_access(
            principal=consumer,
            session_id=opened["session_id"],
            binding_id=binding["id"],
        )
    row = summary(principal, context)
    assert row["loaded"]["version_id"] == str(version.pk)
    assert_unrecovered(row)


def test_expired_resolution_lease_does_not_expire_an_eligible_retained_thread(
    principal, context, context_version, binding, credential
):
    version = context_version(context)
    point(context, version)
    consumer = credential(version)
    request = session_request()
    opened = open_context_session(
        principal=consumer,
        binding_id=binding["id"],
        request=request,
        idempotency_key=uuid4(),
    )
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="instructions_delivered",
            session=opened["session_id"],
            instance=request["incarnation_id"],
        ),
    )
    HubSkillContextResolution.objects.filter(pk=opened["resolution_id"]).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    # Resolution lease expiry requires a new lease, not a new context/thread.
    check_session_access(
        principal=consumer, session_id=opened["session_id"], binding_id=binding["id"]
    )
    assert "matches_target" in summary(principal, context)["states"]


def test_closed_unobserved_thread_does_not_block_other_delivery(
    principal, context, context_version, binding, credential
):
    version = context_version(context)
    point(context, version)
    request = session_request()
    opened = open_context_session(
        principal=credential(version),
        binding_id=binding["id"],
        request=request,
        idempotency_key=uuid4(),
    )
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="closed",
            session=opened["session_id"],
            instance=request["incarnation_id"],
        ),
    )
    report(principal, binding, receipt_for(version, stage="instructions_delivered"))
    assert "matches_target" in summary(principal, context)["states"]


@pytest.mark.parametrize(
    "earlier_stages, after_close, recovered",
    [
        (["closed"], None, True),
        ([], None, False),
        (["closed", "installed"], None, False),
        # An expired close is no longer retained evidence that the thread ended.
        (["closed"], "expire", False),
        # A successful resume reopens the thread until it reports again.
        (["closed"], "resume", False),
    ],
)
def test_thread_closed_before_the_window_stays_closed(
    principal,
    context,
    context_version,
    binding,
    credential,
    earlier_stages,
    after_close,
    recovered,
):
    version = context_version(context)
    point(context, version)
    consumer = credential(version)
    old_request, new_request = session_request(), session_request()
    old, new = (
        open_context_session(
            principal=consumer,
            binding_id=binding["id"],
            request=request,
            idempotency_key=uuid4(),
        )
        for request in (old_request, new_request)
    )
    for sequence, stage in enumerate(earlier_stages):
        report(
            principal,
            binding,
            receipt_for(
                version,
                stage=stage,
                sequence=sequence,
                session=old["session_id"],
                instance=old_request["incarnation_id"],
            ),
        )
    # The old thread was opened nine days ago; its receipts were sent eight days ago.
    HubSkillContextSession.objects.filter(pk=old["session_id"]).update(
        last_seen_at=timezone.now() - timedelta(days=9)
    )
    HubSkillContextReceipt.objects.filter(session_id=old["session_id"]).update(
        created_at=timezone.now() - timedelta(days=8)
    )
    if after_close == "expire":
        # The row stays in the table; only its retention has lapsed.
        HubSkillContextReceipt.objects.filter(
            session_id=old["session_id"], stage="closed"
        ).update(expires_at=timezone.now() - timedelta(seconds=1))
    elif after_close == "resume":
        open_context_session(
            principal=consumer,
            binding_id=binding["id"],
            request={**old_request, "resume_session_id": old["session_id"]},
            idempotency_key=uuid4(),
        )
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="instructions_delivered",
            session=new["session_id"],
            instance=new_request["incarnation_id"],
        ),
    )
    for days in (7, 30):
        row = adoption_summary(
            principal=principal, context_id=context.pk, window={"window_days": days}
        )["results"][0]
        assert row["loaded"]["session_id"] == str(new["session_id"])
        if recovered:
            assert "matches_target" in row["states"]
            assert "unknown" not in row["states"]
        else:
            # A thread never closed, reporting or resumed after its close, or
            # whose close has expired, still blocks.
            assert_unrecovered(row)


@pytest.mark.parametrize("peer", [False, True])
def test_late_delivery_from_a_closed_thread_is_not_recovery(
    principal, context, context_version, binding, credential, peer
):
    version = context_version(context)
    point(context, version)
    consumer = credential(version)
    old_request = session_request()
    old = open_context_session(
        principal=consumer,
        binding_id=binding["id"],
        request=old_request,
        idempotency_key=uuid4(),
    )
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="closed",
            sequence=5,
            session=old["session_id"],
            instance=old_request["incarnation_id"],
        ),
    )
    # The thread was opened nine days ago and closed eight days ago.
    HubSkillContextSession.objects.filter(pk=old["session_id"]).update(
        last_seen_at=timezone.now() - timedelta(days=9)
    )
    HubSkillContextReceipt.objects.filter(session_id=old["session_id"]).update(
        created_at=timezone.now() - timedelta(days=8)
    )
    if peer:
        # Different client sessions may share an incarnation. Neither the old
        # close nor its late delivery may displace the open peer's delivery.
        new_request = {
            **session_request(),
            "incarnation_id": old_request["incarnation_id"],
        }
        new = open_context_session(
            principal=credential(version),
            binding_id=binding["id"],
            request=new_request,
            idempotency_key=uuid4(),
        )
        report(
            principal,
            binding,
            receipt_for(
                version,
                stage="instructions_delivered",
                session=new["session_id"],
                instance=new_request["incarnation_id"],
            ),
        )
    # An earlier, lower-sequence delivery from the closed thread arrives late,
    # inside both windows; its close still outranks it.
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="instructions_delivered",
            sequence=3,
            session=old["session_id"],
            instance=old_request["incarnation_id"],
        ),
    )
    HubSkillContextCredential.objects.filter(pk=consumer.credential_id).update(
        revoked_at=timezone.now()
    )
    for days in (7, 30):
        row = adoption_summary(
            principal=principal, context_id=context.pk, window={"window_days": days}
        )["results"][0]
        if peer:
            assert row["loaded"]["session_id"] == str(new["session_id"])
            assert "matches_target" in row["states"]
        else:
            assert row["loaded"] is None
            assert_unrecovered(row)


@pytest.mark.parametrize("days", [7, 30])
def test_instance_close_retires_session_bound_delivery(
    principal, context, context_version, binding, credential, days
):
    version = context_version(context)
    point(context, version)
    request = session_request()
    opened = open_context_session(
        principal=credential(version),
        binding_id=binding["id"],
        request=request,
        idempotency_key=uuid4(),
    )
    instance = request["incarnation_id"]
    report(
        principal,
        binding,
        receipt_for(
            version,
            stage="instructions_delivered",
            sequence=1,
            session=opened["session_id"],
            instance=instance,
        ),
    )
    row = adoption_summary(
        principal=principal, context_id=context.pk, window={"window_days": days}
    )["results"][0]
    assert "matches_target" in row["states"]
    # A sessionless close of the instance outranks its earlier delivery.
    report(
        principal,
        binding,
        receipt_for(version, stage="closed", sequence=2, instance=instance),
    )
    row = adoption_summary(
        principal=principal, context_id=context.pk, window={"window_days": days}
    )["results"][0]
    assert "matches_target" not in row["states"]


def test_summary_does_not_mix_earlier_delivery_with_later_closure(
    monkeypatch, principal, context, context_version, binding, credential
):
    version = context_version(context)
    point(context, version)
    consumer = credential(version)
    receipts = []
    for stage in ("failed", "closed"):
        request = session_request()
        opened = open_context_session(
            principal=consumer,
            binding_id=binding["id"],
            request=request,
            idempotency_key=uuid4(),
        )
        identity = {
            "instance": request["incarnation_id"],
            "session": opened["session_id"],
        }
        if stage == "failed":
            report(
                principal,
                binding,
                receipt_for(version, stage="instructions_delivered", **identity),
            )
        receipts.append(receipt_for(version, stage=stage, sequence=1, **identity))

    # Make both writes visible just after the summary reads the delivery. In
    # the earlier state the peer was unobserved; in the later one delivery failed.
    original = consumers._fact
    received_at = timezone.now()

    def interleave(row):
        monkeypatch.setattr(consumers, "_fact", original)
        for receipt in receipts:
            accepted = report(principal, binding, receipt)
            # Simulate inserts timestamped before as_of but committed after the
            # read. A timestamp cutoff across two queries is not a snapshot.
            HubSkillContextReceipt.objects.filter(pk=accepted["id"]).update(
                created_at=received_at
            )
        return original(row)

    monkeypatch.setattr(consumers, "_fact", interleave)
    early = summary(principal, context)
    assert early["loaded"] and early["latest_failure"] is None
    assert_unrecovered(early)
    late = summary(principal, context)
    assert late["latest_failure"] is not None
    assert_unrecovered(late)
