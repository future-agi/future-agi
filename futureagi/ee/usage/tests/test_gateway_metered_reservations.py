"""Managed routing bookkeeping never meters money; receipts survive worker loss."""

from contextlib import ExitStack
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from accounts.models import User
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from django.core.management import call_command
from django.db import OperationalError, connection, transaction
from django.utils import timezone

from ee.usage.models import ManagedReservation, ManagedSettlementReceipt
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.models.usage import CreditBalance, UsageEventLog
from ee.usage.services import managed_settlement as ms
from ee.usage.services.gateway_metered_ledger import (
    GatewayMeteredLedger,
    reconcile_managed_reservations,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def tenant():
    org = Organization.objects.create(name="Reservation test")
    user = User.objects.create(
        email=f"{uuid4().hex}@example.invalid", name="Test owner"
    )
    ws = Workspace.no_workspace_objects.create(
        organization=org, created_by=user, name="Reservation workspace"
    )
    return org, ws


def reserve(tenant, *, key=None):
    org, ws = tenant
    ledger = GatewayMeteredLedger()
    hold = ledger.hold(
        org=org,
        workspace=ws,
        amount_estimate=Decimal("0.01"),
        idempotency_key=key or f"dsx:{uuid4()}",
        purpose="dataset_run_prompt",
        metadata={"model": "test/model", "operation": "run_prompt"},
    )
    return ledger, hold


def record(tenant, hold=None, *, kind="spend", request_id="gw-receipt", **extra):
    org, ws = tenant
    fields = {
        "v": "1",
        "kind": kind,
        "org_id": str(org.pk),
        "request_id": request_id,
        "workspace_id": str(ws.pk),
        "request_origin": "fa_internal_service",
        "billed_micros": "12000",
        "markup_bps": "500",
        "model": "test/model",
    }
    if hold:
        fields["idempotency_key"] = ManagedReservation.objects.get(pk=hold).dispatch_id
    if kind == "void":
        fields["billed_micros"] = "0"
    return {**fields, **extra}


def run_record(tenant, fields, *, client=None):
    client = client or Mock()
    run = ms._Run(client, deadline=float("inf"))
    run._handle(str(tenant[0].pk), "1-0", fields)
    return run, client


def test_reservations_never_write_wallet_or_emit_billable_events(tenant):
    # The service choke point catches every grant/debit/refund path, and model
    # saves catch a direct write that bypasses it. Bulk money changes are checked
    # by the persisted balances/row counts as well.
    targets = (
        "ee.usage.services.managed_credits._write",
        "ee.usage.services.managed_credits.settle_spend",
        "ee.usage.services.managed_credits.debit_usage",
        "ee.usage.services.emitter.emit",
    )
    models = (ManagedCreditAccount, ManagedCreditEntry, CreditBalance, UsageEventLog)
    wallet_sql = Mock()

    def watch_writes(execute, sql, params, many, context):
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) and any(
            model._meta.db_table in sql for model in models
        ):
            wallet_sql(sql)
        return execute(sql, params, many, context)

    with ExitStack() as stack:
        stack.enter_context(connection.execute_wrapper(watch_writes))
        spies = [
            wallet_sql,
            *[stack.enter_context(patch(target)) for target in targets],
        ]
        spies += [stack.enter_context(patch.object(model, "save")) for model in models]
        ledger, hold = reserve(tenant)
        assert ledger.mark_sent(hold) is True
        ledger.link_response(
            hold, gateway_request_id="gw-no-debit", billed_cost_hint="0.12"
        )
        ledger.settle(hold, Decimal("500"), gateway_request_id="gw-no-debit")
        ledger.adjust_settled(hold, Decimal("0"))
        ledger.mark_pending_hold(hold, gateway_request_id="gw-no-debit")
        ledger.release(hold)
        reconcile_managed_reservations(now=timezone.now() + timedelta(days=2))
        for spy in spies:
            spy.assert_not_called()
    assert not ManagedCreditEntry.objects.filter(organization=tenant[0]).exists()
    assert not ManagedCreditAccount.objects.filter(organization=tenant[0]).exists()


def test_durable_dispatch_claim_is_once_and_does_not_claim_send(tenant):
    ledger, hold = reserve(tenant)
    row = ManagedReservation.objects.get(pk=hold)
    assert ledger.claim_dispatch_once(row.dispatch_id) is True
    assert GatewayMeteredLedger().claim_dispatch_once(row.dispatch_id) is False
    row.refresh_from_db()
    assert row.state == "OPEN"
    with transaction.atomic(), pytest.raises(RuntimeError):
        ledger.claim_dispatch_once(row.dispatch_id)
    assert ledger.mark_sent(hold) is True
    assert GatewayMeteredLedger().mark_sent(hold) is False


@pytest.mark.parametrize(
    "terminal", ["CLOSED_SETTLED", "CLOSED_VOID", "CLOSED_REFUSED", "CLOSED_RELEASED"]
)
def test_terminal_states_ignore_late_link_and_unknown(tenant, terminal):
    ledger, hold = reserve(tenant)
    ManagedReservation.objects.filter(pk=hold).update(state=terminal)
    assert ledger.link_response(hold, gateway_request_id="gw-late") is False
    ledger.mark_pending_hold(hold, gateway_request_id="gw-late")
    ledger.release(hold)
    assert ManagedReservation.objects.get(pk=hold).state == terminal


def test_release_distinguishes_never_sent_and_proven_refusal(tenant):
    ledger, unopened = reserve(tenant)
    ledger.release(unopened)
    ledger, refused = reserve(tenant)
    ledger.mark_sent(refused)
    ledger.release(refused)
    assert ManagedReservation.objects.get(pk=unopened).state == "CLOSED_RELEASED"
    assert ManagedReservation.objects.get(pk=refused).state == "CLOSED_REFUSED"


@pytest.mark.parametrize("state", ["SENT", "LINKED", "UNKNOWN"])
@pytest.mark.parametrize(
    "kind,terminal", [("spend", "CLOSED_SETTLED"), ("void", "CLOSED_VOID")]
)
def test_receipt_and_close_commit_before_ack_even_before_link(
    tenant, state, kind, terminal
):
    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    ManagedReservation.objects.filter(pk=hold).update(state=state)
    client = Mock()

    def ack(*args):
        assert not transaction.get_connection().in_atomic_block
        assert ManagedReservation.objects.get(pk=hold).state == terminal
        receipt = ManagedSettlementReceipt.objects.get(organization=tenant[0])
        assert receipt.gateway_request_id == "gw-receipt"
        assert receipt.workspace_id == tenant[1].pk
        assert receipt.kind == kind
        assert receipt.amount_micros == (12000 if kind == "spend" else 0)

    client.xack.side_effect = ack
    fields = record(tenant, hold, kind=kind)
    first, _ = run_record(tenant, fields, client=client)
    run_record(tenant, fields, client=client)
    assert first.counts.dead == 0
    assert ManagedSettlementReceipt.objects.filter(organization=tenant[0]).count() == 1
    assert ManagedCreditEntry.objects.filter(organization=tenant[0]).count() == (
        kind == "spend"
    )
    assert (
        GatewayMeteredLedger().link_response(hold, gateway_request_id="gw-receipt")
        is False
    )
    assert ManagedReservation.objects.get(pk=hold).state == terminal
    assert client.xack.call_count == 2


def test_workspace_record_then_reservation_then_request_log(tenant):
    from agentcc.models.request_log import AgentccRequestLog

    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    fields = record(tenant, hold)
    AgentccRequestLog.no_workspace_objects.create(
        organization=tenant[0], workspace=tenant[1], request_id="gw-log", model="m"
    )
    assert ms._workspace_id(str(tenant[0].pk), fields) == str(tenant[1].pk)
    fields.pop("workspace_id")
    assert ms._workspace_id(str(tenant[0].pk), fields) == str(tenant[1].pk)
    assert ms._workspace_id(str(tenant[0].pk), {"request_id": "gw-log"}) == str(
        tenant[1].pk
    )


def test_service_record_without_workspace_is_dead_lettered_not_charged(tenant):
    fields = record(tenant, workspace_id="")
    with patch.object(ms, "settle_spend") as spend:
        run, client = run_record(tenant, fields)
    spend.assert_not_called()
    assert run.counts.dead == 1
    dead = client.pipeline.return_value.xadd.call_args.args[1]
    assert dead[ms.DEAD_ERROR] == "workspace_missing"
    assert not ManagedSettlementReceipt.objects.exists()


def test_void_validates_org_and_never_writes_wallet(tenant):
    fields = record(tenant, kind="void", org_id=str(uuid4()))
    with patch.object(ms, "settle_spend") as spend:
        run, _ = run_record(tenant, fields)
    assert run.counts.dead == 1
    spend.assert_not_called()
    assert not ManagedSettlementReceipt.objects.exists()


def test_receipt_failure_rolls_back_spend_and_leaves_record_pending(tenant):
    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    with patch.object(
        ManagedSettlementReceipt.objects, "get_or_create", side_effect=OperationalError
    ):
        client = Mock()
        with pytest.raises(OperationalError):
            run_record(tenant, record(tenant, hold), client=client)
    client.xack.assert_not_called()
    assert not ManagedCreditEntry.objects.filter(organization=tenant[0]).exists()
    assert ManagedReservation.objects.get(pk=hold).state == "SENT"


@pytest.mark.parametrize("state", ["SENT", "LINKED", "UNKNOWN"])
def test_reconcile_sent_calls_never_ttl_release_and_late_receipt_closes(tenant, state):
    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    ManagedReservation.objects.filter(pk=hold).update(
        state=state, created_at=timezone.now() - timedelta(days=2)
    )
    with patch("ee.usage.services.gateway_metered_ledger.logger") as log:
        result = reconcile_managed_reservations()
    assert result["alerted"] == 1
    assert ManagedReservation.objects.get(pk=hold).state == state
    log.error.assert_called()
    fields = record(tenant, hold, kind="void")
    # Simulate a restart / receipt predating reservation correlation.
    ManagedSettlementReceipt.objects.create(
        organization=tenant[0],
        workspace=tenant[1],
        gateway_request_id=fields["request_id"],
        dispatch_id=fields["idempotency_key"],
        kind="void",
        amount_micros=0,
    )
    assert reconcile_managed_reservations()["closed"] == 1
    assert ManagedReservation.objects.get(pk=hold).state == "CLOSED_VOID"


def test_reconcile_never_sent_open_release_and_reader_failure(tenant):
    ledger, hold = reserve(tenant)
    ManagedReservation.objects.filter(pk=hold).update(
        created_at=timezone.now() - timedelta(hours=2)
    )
    assert reconcile_managed_reservations()["released"] == 1
    assert ManagedReservation.objects.get(pk=hold).state == "CLOSED_RELEASED"
    ledger, sent = reserve(tenant)
    ledger.mark_sent(sent)
    ManagedReservation.objects.filter(pk=sent).update(
        created_at=timezone.now() - timedelta(hours=2)
    )
    with patch.object(
        ManagedSettlementReceipt.objects, "filter", side_effect=OperationalError
    ):
        assert reconcile_managed_reservations()["errors"] == 1
    assert ManagedReservation.objects.get(pk=sent).state == "SENT"
    # The legacy reconciler must never apply its 24-hour release to these rows.
    assert ledger.list_pending_holds(timezone.now() + timedelta(days=3)) == []


def test_receipts_are_org_scoped(tenant):
    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    row = ManagedReservation.objects.get(pk=hold)
    ManagedReservation.objects.filter(pk=hold).update(
        created_at=timezone.now() - timedelta(hours=2)
    )
    other = Organization.objects.create(name="Other receipt org")
    ManagedSettlementReceipt.objects.create(
        organization=other,
        gateway_request_id="gw-receipt",
        dispatch_id=row.dispatch_id,
        kind="void",
        amount_micros=0,
    )
    assert reconcile_managed_reservations()["closed"] == 0
    assert ManagedReservation.objects.get(pk=hold).state == "SENT"


def test_command_and_fifteen_minute_temporal_schedule(tenant):
    agentcc_managed = pytest.importorskip("tfc.temporal.schedules.agentcc_managed")
    AGENTCC_MANAGED_SCHEDULES = agentcc_managed.AGENTCC_MANAGED_SCHEDULES

    schedule = next(
        s
        for s in AGENTCC_MANAGED_SCHEDULES
        if s.schedule_id == "agentcc-managed-reservations-reconcile"
    )
    assert schedule.interval_seconds == 900
    assert schedule.activity_name == "reconcile_managed_reservations_activity"
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tfc.temporal.schedules import ALL_SCHEDULES

    assert schedule in ALL_SCHEDULES
    assert schedule.activity_name in _ACTIVITY_REGISTRY
    call_command("reconcile_managed_reservations")


@pytest.mark.parametrize(
    "hint,expected",
    [
        ("0", Decimal("0")),
        ("0.12", Decimal("0.12")),
        (None, None),
        ("NaN", None),
        ("-1", None),
    ],
)
def test_billed_cost_is_only_a_nullable_hint(tenant, hint, expected):
    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    assert ledger.link_response(
        hold, gateway_request_id="gw-hint", billed_cost_hint=hint
    )
    row = ManagedReservation.objects.get(pk=hold)
    assert row.state == "LINKED"
    assert row.billed_cost_hint == expected
    assert not ManagedCreditEntry.objects.filter(organization=tenant[0]).exists()


def test_unknown_copy_and_durable_restart(tenant):
    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    ledger.mark_pending_hold(hold, gateway_request_id=None)
    restored = GatewayMeteredLedger().get_hold(hold)
    assert restored["state"] == "UNKNOWN"
    assert (
        restored["message"]
        == "This call may have been charged; its outcome is being checked"
    )


def test_workspace_record_precedes_log_and_rejects_foreign_workspace(tenant):
    from agentcc.models.request_log import AgentccRequestLog

    other_ws = Workspace.no_workspace_objects.create(
        name="Other same-org workspace",
        organization=tenant[0],
        created_by=tenant[1].created_by,
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=tenant[0], workspace=other_ws, request_id="gw-receipt", model="m"
    )
    run, _ = run_record(tenant, record(tenant))
    assert run.counts.settled == 1
    assert (
        ManagedCreditEntry.objects.get(organization=tenant[0]).workspace_id
        == tenant[1].pk
    )
    other_org = Organization.objects.create(name="Foreign organization")
    foreign_ws = Workspace.no_workspace_objects.create(
        name="Foreign workspace",
        organization=other_org,
        created_by=tenant[1].created_by,
    )
    with patch.object(ms, "settle_spend") as spend:
        run, _ = run_record(
            tenant,
            record(tenant, request_id="gw-foreign", workspace_id=str(foreign_ws.pk)),
        )
    spend.assert_not_called()
    assert run.counts.dead == 1


def test_void_receipt_conflict_cannot_add_a_spend(tenant):
    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    run_record(tenant, record(tenant, hold, kind="void"))
    result, _ = run_record(tenant, record(tenant, hold, kind="spend"))
    assert result.counts.dead == 1
    assert not ManagedCreditEntry.objects.filter(organization=tenant[0]).exists()
    assert ManagedReservation.objects.get(pk=hold).state == "CLOSED_VOID"


def test_operator_retry_uses_drain_and_removes_only_successful_dead_letter(tenant):
    ledger, hold = reserve(tenant)
    ledger.mark_sent(hold)
    fields = record(tenant, hold, kind="void")
    client = Mock()
    client.xrange.return_value = [
        ("2-0", {**fields, ms.DEAD_SOURCE: "1-0", ms.DEAD_ERROR: "old failure"})
    ]
    assert ms.retry_managed_dead_letter(str(tenant[0].pk), "2-0", client=client)
    client.xdel.assert_called_once_with(ms.dead_key(str(tenant[0].pk)), "2-0")
    assert ManagedReservation.objects.get(pk=hold).state == "CLOSED_VOID"
    client.reset_mock()
    client.xrange.return_value = [
        ("3-0", {**fields, "workspace_id": "invalid", ms.DEAD_SOURCE: "1-0"})
    ]
    assert not ms.retry_managed_dead_letter(str(tenant[0].pk), "3-0", client=client)
    client.xdel.assert_not_called()


@pytest.mark.parametrize("crash", ["after_claim", "after_send", "abandoned_409"])
def test_crash_or_abandoned_inflight_retains_sent_until_receipt(tenant, crash):
    ledger, hold = reserve(tenant)
    row = ManagedReservation.objects.get(pk=hold)
    if crash == "after_claim":
        assert ledger.claim_dispatch_once(row.dispatch_id)
    assert ledger.mark_sent(hold)
    ManagedReservation.objects.filter(pk=hold).update(
        created_at=timezone.now() - timedelta(days=2)
    )
    assert reconcile_managed_reservations()["alerted"] == 1
    assert GatewayMeteredLedger().get_hold(hold)["state"] == "SENT"
    run_record(tenant, record(tenant, hold, kind="void"))
    assert GatewayMeteredLedger().get_hold(hold)["state"] == "CLOSED_VOID"
