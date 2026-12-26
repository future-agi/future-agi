"""READINESS 3.22 on Postgres: deleting a workspace or an organization writes an outbox
row in the deleting transaction on every path, the relay sends ``workspace.deleted`` or
``org.deleted`` in a body of its own, keeps asking while EE answers ``pending``, and records
EE's receipt in ``audit_log`` (workspace) and ``OmegaPurgeReceipt`` (both). Two tenants
throughout. Needs the test Postgres (the triggers are Postgres-only).
"""

import json
import time

import pytest
from django.db import transaction
from django.utils import timezone
from rest_framework import status

from accounts.host_events import relay
from accounts.host_events.transport import SendResult
from accounts.lifecycle.interpret import EVENT_ORG_DELETED, EVENT_WORKSPACE_DELETED
from accounts.lifecycle.receipts import ACTION_WORKSPACE_PURGED, RECEIPT_SCHEMA
from accounts.models.audit_log import AuditLog
from accounts.models.host_event_outbox import HostEventOutbox, HostEventStatus
from accounts.models.omega_purge_receipt import OmegaPurgeReceipt
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.host_events_support import ReadyConfig, make_tenants
from tfc.utils.audit import mute_audit_signals

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenants(user, organization, workspace):
    return make_tenants(user, organization, workspace)


class PurgingEE:
    """Stands in for transport.send_batch: answers each lifecycle event ``pending`` for its
    first ``pending_rounds`` deliveries, then ``applied`` with a receipt for that exact event.
    """

    def __init__(self, pending_rounds=1):
        self.pending_rounds = pending_rounds
        self.bodies = []
        self.asked = {}

    def send(self, config, body, event_ids):
        document = json.loads(body)
        self.bodies.append(document["events"])
        outcomes, receipts, delivered = {}, {}, set()
        for event in document["events"]:
            if event["type"] not in (EVENT_WORKSPACE_DELETED, EVENT_ORG_DELETED):
                outcomes[event["id"]] = "applied"
                delivered.add(event["id"])
                continue
            asked = self.asked[event["id"]] = self.asked.get(event["id"], 0) + 1
            if asked <= self.pending_rounds:
                continue
            delivered.add(event["id"])
            outcomes[event["id"]] = "applied"
            receipts[event["id"]] = receipt_for(event)
        missing = set(event_ids) - delivered
        return SendResult(
            frozenset(delivered),
            "ee_purge_pending" if missing else "",
            int(time.time() * 1000),
            outcomes,
            receipts,
        )


def receipt_for(event):
    return {
        "schemaVersion": RECEIPT_SCHEMA,
        "purgeId": "purge_test_0001",
        "eventId": event["id"],
        "kind": event["type"],
        "hostOrgId": event["organizationId"],
        "hostWorkspaceId": event["workspaceId"],
        "requestedAtMs": event["occurredAtMs"],
        "acceptedAtMs": event["occurredAtMs"] + 10,
        "completedAtMs": event["occurredAtMs"] + 900,
        "tenants": 1,
        "bindingsClosed": 2,
        "stores": {
            "agents": {"erased": 0, "retired": 2, "retained": ["kept by design"]},
            "sandboxes": {"erased": 3, "retired": 0, "retained": []},
            "deployments": {"erased": 1, "retired": 0, "retained": []},
        },
        "audit": [{"entryId": "wa_0123456789abcdef_0", "hash": "c" * 64}],
    }


def _drain(ee):
    # Every row is due now: the test's clock waits out neither the backoff nor the hold.
    now = timezone.now()
    HostEventOutbox.objects.filter(status=HostEventStatus.PENDING).update(
        next_attempt_at=now,
        lease_until=None,
        captured_at=now - relay.WORKSPACE_PURGE_HOLD,
    )
    return relay.drain(config=ReadyConfig(), send=ee.send, purge_old=False)


def _lifecycle_rows():
    return list(
        HostEventOutbox.objects.filter(
            source__in=("workspace", "organization")
        ).order_by("id")
    )


def test_the_workspace_delete_endpoint_purges_in_ee_and_audits_the_receipt(
    auth_client, tenants
):
    response = auth_client.delete(f"/accounts/workspaces/{tenants['a_side'].id}/")
    assert response.status_code == status.HTTP_200_OK, response.json()
    rows = _lifecycle_rows()
    assert [(row.source, row.workspace_id) for row in rows] == [
        ("workspace", tenants["a_side"].id)
    ]

    ee = PurgingEE(pending_rounds=1)
    first = _drain(ee)
    # EE is still purging: the row stays pending, quietly, and nothing is audited yet.
    rows[0].refresh_from_db()
    assert rows[0].status == HostEventStatus.PENDING
    assert rows[0].last_error == "ee_purge_pending"
    assert first["retrying"] >= 1
    assert not OmegaPurgeReceipt.objects.exists()
    _drain(ee)
    rows[0].refresh_from_db()
    assert rows[0].status == HostEventStatus.DELIVERED

    # The lifecycle event travelled in a body of its own; the members' removals in another.
    lifecycle_bodies = [
        b for b in ee.bodies if any(e["type"] == EVENT_WORKSPACE_DELETED for e in b)
    ]
    assert all(len(body) == 1 for body in lifecycle_bodies)
    sent = lifecycle_bodies[-1][0]
    assert sent == {
        "id": str(rows[0].event_id),
        "occurredAtMs": sent["occurredAtMs"],
        "type": EVENT_WORKSPACE_DELETED,
        "subject": None,
        "organizationId": str(tenants["a"].id),
        "workspaceId": str(tenants["a_side"].id),
        "role": None,
    }
    receipt = OmegaPurgeReceipt.objects.get()
    assert (receipt.kind, receipt.outcome, receipt.workspace_id) == (
        EVENT_WORKSPACE_DELETED,
        "purged",
        tenants["a_side"].id,
    )
    assert receipt.receipt["stores"]["sandboxes"]["erased"] == 3
    audit = AuditLog.objects.get(action=ACTION_WORKSPACE_PURGED)
    assert audit.organization_id == tenants["a"].id
    assert audit.target_id == tenants["a_side"].id
    assert audit.actor_id is None
    assert audit.changes["stores"]["agents"] == {
        "erased": 0,
        "retired": 2,
        "retained": ["kept by design"],
    }
    assert audit.metadata["purgeId"] == "purge_test_0001"
    # Delivered once; asking again changes nothing.
    _drain(ee)
    assert OmegaPurgeReceipt.objects.count() == 1
    assert AuditLog.objects.filter(action=ACTION_WORKSPACE_PURGED).count() == 1
    # Tenant B was never named.
    assert all(
        e["organizationId"] != str(tenants["b"].id) for b in ee.bodies for e in b
    )


def test_every_soft_delete_path_is_captured_and_nothing_else_is(tenants):
    side = tenants["a_side"]
    # A bulk update of the deleted flag (no signal) is captured like the endpoint's soft delete.
    Workspace.no_workspace_objects.filter(id=side.id).update(deleted=True)
    assert [row.workspace_id for row in _lifecycle_rows()] == [side.id]
    HostEventOutbox.objects.all().delete()
    # Renaming a live workspace, or changing an already deleted one (even re-activating it),
    # writes nothing: EE already has its deletion.
    Workspace.no_workspace_objects.filter(id=tenants["a_main"].id).update(
        name="renamed"
    )
    Workspace.all_objects.filter(id=side.id).update(deleted=False, is_active=False)
    Workspace.all_objects.filter(id=side.id).update(is_active=True)
    assert _lifecycle_rows() == []
    # Hard-deleting a live workspace (an admin, a cascade) is captured too.
    Workspace.all_objects.filter(id=side.id).delete()
    assert [(row.operation, row.workspace_id) for row in _lifecycle_rows()] == [
        ("DELETE", side.id)
    ]


def _switch(workspace, *, on):
    Workspace.all_objects.filter(id=workspace.id).update(is_active=on)


def _purges(ee):
    return [
        event["workspaceId"]
        for body in ee.bodies
        for event in body
        if event["type"] == EVENT_WORKSPACE_DELETED
    ]


def test_a_switched_off_workspace_is_purged_only_after_the_hold(tenants):
    side = tenants["a_side"]
    _switch(side, on=False)
    ee = PurgingEE(pending_rounds=0)
    relay.drain(config=ReadyConfig(), send=ee.send, purge_old=False)
    row = _lifecycle_rows()[0]
    assert ee.bodies == []
    assert (row.status, row.attempts) == (HostEventStatus.PENDING, 0)
    # The hold leaves EE time before the overdue alert.
    assert relay.WORKSPACE_PURGE_HOLD.total_seconds() < relay.PURGE_ALERT_SECONDS

    _drain(ee)
    row.refresh_from_db()
    assert row.status == HostEventStatus.DELIVERED
    assert _purges(ee) == [str(side.id)]


def test_a_workspace_switched_back_on_during_the_hold_is_never_purged(tenants):
    side = tenants["a_side"]
    _switch(side, on=False)
    _switch(side, on=True)
    ee = PurgingEE(pending_rounds=0)
    _drain(ee)
    assert ee.bodies == []
    assert _lifecycle_rows()[0].status == HostEventStatus.SKIPPED
    assert not OmegaPurgeReceipt.objects.exists()


def test_switching_a_workspace_off_again_starts_a_new_hold(tenants):
    side = tenants["a_side"]
    _switch(side, on=False)
    HostEventOutbox.objects.update(
        captured_at=timezone.now() - relay.WORKSPACE_PURGE_HOLD
    )
    _switch(side, on=True)
    _switch(side, on=False)
    ee = PurgingEE(pending_rounds=0)
    relay.drain(config=ReadyConfig(), send=ee.send, purge_old=False)
    assert ee.bodies == []
    assert [row.status for row in _lifecycle_rows()] == [
        HostEventStatus.SKIPPED,
        HostEventStatus.PENDING,
    ]
    _drain(ee)
    assert _purges(ee) == [str(side.id)]


def test_a_purge_ee_never_took_is_dropped_once_the_workspace_is_back(tenants):
    side = tenants["a_side"]
    _switch(side, on=False)

    def refused(config, body, event_ids):
        return SendResult(frozenset(), "ee_http_400")

    _drain(SimpleSend(refused))
    row = _lifecycle_rows()[0]
    assert (row.status, row.last_error) == (HostEventStatus.PENDING, "ee_http_400")

    _switch(side, on=True)
    ee = PurgingEE(pending_rounds=0)
    _drain(ee)
    row.refresh_from_db()
    assert ee.bodies == []
    assert row.status == HostEventStatus.SKIPPED


@pytest.mark.parametrize(
    "last_error", ["ee_purge_pending", "ee_receipt_invalid", "receipt_not_recorded"]
)
def test_a_purge_ee_has_begun_still_gets_its_receipt(tenants, last_error):
    side = tenants["a_side"]
    _switch(side, on=False)
    ee = PurgingEE(pending_rounds=1)
    _drain(ee)
    assert _lifecycle_rows()[0].last_error == "ee_purge_pending"
    HostEventOutbox.objects.update(last_error=last_error)
    _switch(side, on=True)
    _drain(ee)
    assert _lifecycle_rows()[0].status == HostEventStatus.DELIVERED
    assert OmegaPurgeReceipt.objects.get().workspace_id == side.id


def test_a_hard_deleted_workspace_is_purged_without_the_hold(tenants):
    side_id = tenants["a_side"].id
    Workspace.all_objects.filter(id=side_id).delete()
    ee = PurgingEE(pending_rounds=0)
    relay.drain(config=ReadyConfig(), send=ee.send, purge_old=False)
    assert _purges(ee) == [str(side_id)]
    assert _lifecycle_rows()[0].status == HostEventStatus.DELIVERED


def test_a_rolled_back_deletion_leaves_no_row(tenants):
    with pytest.raises(RuntimeError), transaction.atomic():
        Workspace.no_workspace_objects.filter(id=tenants["a_side"].id).update(
            is_active=False
        )
        raise RuntimeError("abort")
    assert _lifecycle_rows() == []


def test_deleting_an_organization_sends_one_org_deletion_and_keeps_its_receipt(tenants):
    b = tenants["b"]
    # Muted: the members' removal audits would name the organization being deleted.
    with mute_audit_signals():
        Organization.objects.filter(id=b.id).delete()
    sources = sorted({row.source for row in HostEventOutbox.objects.all()})
    assert "organization" in sources and "workspace" in sources
    ee = PurgingEE(pending_rounds=0)
    _drain(ee)
    lifecycle = [
        e
        for body in ee.bodies
        for e in body
        if e["type"] in (EVENT_ORG_DELETED, EVENT_WORKSPACE_DELETED)
    ]
    # Django's cascade deleted B's workspace first; the org deletion covers it.
    assert [(e["type"], e["organizationId"]) for e in lifecycle] == [
        (EVENT_ORG_DELETED, str(b.id))
    ]
    receipt = OmegaPurgeReceipt.objects.get()
    assert (receipt.kind, receipt.organization_id, receipt.workspace_id) == (
        EVENT_ORG_DELETED,
        b.id,
        None,
    )
    # Its audit_log went with the organization; the receipt row outlives it.
    assert not AuditLog.objects.filter(organization_id=b.id).exists()
    assert all(
        row.status != HostEventStatus.PENDING for row in HostEventOutbox.objects.all()
    )


def test_ignored_is_recorded_as_ignored_and_a_bad_receipt_stays_pending(tenants):
    Workspace.no_workspace_objects.filter(id=tenants["a_side"].id).update(
        is_active=False
    )
    row = _lifecycle_rows()[0]

    def bad(config, body, event_ids):
        event = json.loads(body)["events"][0]
        wrong = {**receipt_for(event), "hostWorkspaceId": str(tenants["a_main"].id)}
        return SendResult(
            frozenset(event_ids),
            "",
            1,
            {event_ids[0]: "applied"},
            {event_ids[0]: wrong},
        )

    _drain(SimpleSend(bad))
    row.refresh_from_db()
    assert (row.status, row.last_error) == (
        HostEventStatus.PENDING,
        "ee_receipt_invalid",
    )
    assert not OmegaPurgeReceipt.objects.exists()

    def ignored(config, body, event_ids):
        return SendResult(frozenset(event_ids), "", 1, {event_ids[0]: "ignored"}, {})

    _drain(SimpleSend(ignored))
    row.refresh_from_db()
    assert row.status == HostEventStatus.DELIVERED
    receipt = OmegaPurgeReceipt.objects.get()
    assert (receipt.outcome, receipt.receipt, receipt.completed_at) == (
        "ignored",
        {},
        None,
    )
    assert (
        AuditLog.objects.get(action=ACTION_WORKSPACE_PURGED).changes["outcome"]
        == "ignored"
    )


class SimpleSend:
    def __init__(self, send):
        self.send = send


def test_a_pending_purge_is_its_own_backlog_and_alerts_at_45_minutes(tenants):
    Workspace.no_workspace_objects.filter(id=tenants["a_side"].id).update(
        is_active=False
    )
    HostEventOutbox.objects.update(
        captured_at=timezone.now() - timezone.timedelta(minutes=50)
    )
    assert relay.backlog_seconds() == 0
    assert relay.backlog_seconds(purges=True) > 45 * 60
    stats = relay.drain(
        config=ReadyConfig(), send=PurgingEE(pending_rounds=5).send, purge_old=False
    )
    assert stats["purge_backlog_seconds"] > relay.PURGE_ALERT_SECONDS
