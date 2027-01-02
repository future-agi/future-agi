"""Live-DB tests for the gated, resumable ledger_legacy_backfill_repair command."""

from __future__ import annotations

import json
import uuid
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.services import managed_credits as mc

COMMAND = "ledger_legacy_backfill_repair"
WRITE_PREFIXES = (
    "insert ",
    "update ",
    "delete ",
    "truncate ",
    "alter ",
    "create ",
    "drop ",
)
DDL_PREFIXES = ("alter ", "create ", "drop ", "truncate ")

pytestmark = pytest.mark.integration


def _make_org(tag: str) -> Organization:
    return Organization.objects.create(name=f"repair-{tag}-{uuid.uuid4().hex[:6]}")


def _create_legacy_account_with_entries(org: Organization) -> ManagedCreditAccount:
    """Create a pre-0031 style account (buckets zeroed, entries with null splits)."""
    account = ManagedCreditAccount.objects.create(
        organization=org,
        granted_total_micros=8_000_000,
        settled_spend_micros=4_000_000,
        version=3,
    )
    ManagedCreditEntry.objects.create(
        organization=org,
        kind=ManagedCreditEntry.Kind.GRANT,
        amount_micros=3_000_000,
        idempotency_key=f"legacy:grant:{org.pk}",
    )
    ManagedCreditEntry.objects.create(
        organization=org,
        kind=ManagedCreditEntry.Kind.TOPUP,
        amount_micros=5_000_000,
        idempotency_key=f"legacy:topup:{org.pk}",
        stripe_ref=f"cs_legacy_{org.pk.hex[:8]}",
    )
    ManagedCreditEntry.objects.create(
        organization=org,
        kind=ManagedCreditEntry.Kind.SPEND,
        amount_micros=-4_000_000,
        idempotency_key=f"legacy:spend:{org.pk}",
    )
    return account


def _create_legacy_pi_topup(
    org: Organization,
    *,
    key: str,
    stripe_ref: str,
    pi: str = "",
    amount: int = 2_000_000,
) -> ManagedCreditEntry:
    return ManagedCreditEntry.objects.create(
        organization=org,
        kind=ManagedCreditEntry.Kind.TOPUP,
        amount_micros=amount,
        idempotency_key=key,
        stripe_ref=stripe_ref,
        stripe_payment_intent_id=pi,
    )


def _snapshot():
    return (
        sorted(
            ManagedCreditAccount.objects.values_list(
                "organization_id",
                "promo_balance_micros",
                "commit_balance_micros",
                "purchased_balance_micros",
                "debt_micros",
                "promo_total_micros",
                "purchased_total_micros",
                "entry_seq",
            )
        ),
        sorted(
            ManagedCreditEntry.objects.values_list(
                "id",
                "stripe_payment_intent_id",
                "amount_micros",
            )
        ),
    )


@pytest.mark.django_db
def test_dry_run_is_default_and_mutates_zero_rows():
    legacy_org = _make_org("dry-legacy")
    _create_legacy_account_with_entries(legacy_org)

    pi_org = _make_org("dry-pi")
    ManagedCreditAccount.objects.create(organization=pi_org)
    fillable = _create_legacy_pi_topup(
        pi_org,
        key="stripe_pi:pi_dryrun001",
        stripe_ref="pi_dryrun001",
    )
    already_filled = _create_legacy_pi_topup(
        pi_org,
        key="stripe_pi:pi_dryrun002",
        stripe_ref="pi_dryrun002",
        pi="pi_dryrun002",
    )
    bad_secret = _create_legacy_pi_topup(
        pi_org,
        key="stripe_pi:pi_dryrun_secret_DO_NOT_ECHO",
        stripe_ref="pi_dryrun_secret_DO_NOT_ECHO",
    )

    before = _snapshot()
    out = StringIO()
    with CaptureQueriesContext(connection) as queries:
        call_command(COMMAND, "--json", stdout=out)

    sql_list = [q["sql"].lstrip().lower() for q in queries.captured_queries]
    assert sql_list
    assert [
        s for s in sql_list if s.startswith(WRITE_PREFIXES) or " for update" in s
    ] == []
    assert _snapshot() == before

    payload = json.loads(out.getvalue())
    assert payload["mode"] == "dry_run"
    assert payload["totals"]["repaired"] == 0
    assert payload["totals"]["failed"] == 0
    assert payload["buckets"]["planned"] >= 1
    assert payload["payment_intents"]["planned"] >= 1
    assert payload["payment_intents"]["already_repaired"] >= 1
    assert payload["payment_intents"]["skipped"] >= 1
    assert "DO_NOT_ECHO" not in out.getvalue()

    fillable.refresh_from_db()
    already_filled.refresh_from_db()
    bad_secret.refresh_from_db()
    assert fillable.stripe_payment_intent_id == ""
    assert already_filled.stripe_payment_intent_id == "pi_dryrun002"
    assert bad_secret.stripe_payment_intent_id == ""


@pytest.mark.django_db
def test_apply_repairs_legacy_buckets_and_payment_intents_idempotently():
    legacy_org = _make_org("apply-legacy")
    legacy_acct = _create_legacy_account_with_entries(legacy_org)

    modern_org = _make_org("apply-modern")
    mc.fulfil_topup(
        modern_org,
        payment=mc.TopupPayment(
            mc.TopupSource.PAYMENT_INTENT,
            "pi_modern_keep_001",
            4_000_000,
            mc.StripeMode.TEST,
        ),
    )
    modern_acct_before = ManagedCreditAccount.objects.get(organization=modern_org)

    pi_org = _make_org("apply-pi")
    fillable = _create_legacy_pi_topup(
        pi_org,
        key="stripe_pi:pi_apply_fill_001",
        stripe_ref="pi_apply_fill_001",
    )
    # Existing holder prevents duplicate PI fill.
    _create_legacy_pi_topup(
        pi_org,
        key="stripe:cs_holder_001",
        stripe_ref="cs_holder_001",
        pi="pi_apply_dup_001",
    )
    dup_row = _create_legacy_pi_topup(
        pi_org,
        key="stripe_pi:pi_apply_dup_001",
        stripe_ref="pi_apply_dup_001",
    )
    mismatch_row = _create_legacy_pi_topup(
        pi_org,
        key="stripe_pi:pi_apply_other_001",
        stripe_ref="pi_apply_wrong_001",
    )

    out1 = StringIO()
    with CaptureQueriesContext(connection) as queries:
        call_command(
            COMMAND,
            "--apply",
            "--lock-timeout-ms",
            "1500",
            "--statement-timeout-ms",
            "7500",
            "--json",
            stdout=out1,
        )

    sql_list = [q["sql"].lstrip().lower() for q in queries.captured_queries]
    assert [s for s in sql_list if s.startswith(DDL_PREFIXES)] == []
    assert any("set_config('lock_timeout'" in s for s in sql_list)
    assert any("set_config('statement_timeout'" in s for s in sql_list)

    first = json.loads(out1.getvalue())
    assert first["mode"] == "apply"
    assert first["totals"]["failed"] == 0
    assert first["buckets"]["repaired"] == 1
    assert first["buckets"]["skipped"] >= 1  # modern_org skipped safely
    assert first["payment_intents"]["repaired"] == 1
    assert first["payment_intents"]["skipped"] >= 2  # dup_row + mismatch_row

    # Verify exact 0032 replay arithmetic: 3M grant (promo) + 5M topup (purchased)
    # - 4M spend -> draws 3M promo + 1M purchased => promo=0, purchased=4M, debt=0.
    legacy_acct.refresh_from_db()
    assert legacy_acct.promo_balance_micros == 0
    assert legacy_acct.commit_balance_micros == 0
    assert legacy_acct.purchased_balance_micros == 4_000_000
    assert legacy_acct.debt_micros == 0
    assert legacy_acct.promo_total_micros == 3_000_000
    assert legacy_acct.purchased_total_micros == 5_000_000
    assert legacy_acct.entry_seq == 3

    # Modern account was never overwritten.
    modern_acct_after = ManagedCreditAccount.objects.get(organization=modern_org)
    assert (
        modern_acct_after.purchased_balance_micros
        == modern_acct_before.purchased_balance_micros
    )
    assert modern_acct_after.entry_seq == modern_acct_before.entry_seq

    # PaymentIntent row filled; duplicate and mismatched left blank.
    fillable.refresh_from_db()
    dup_row.refresh_from_db()
    mismatch_row.refresh_from_db()
    assert fillable.stripe_payment_intent_id == "pi_apply_fill_001"
    assert dup_row.stripe_payment_intent_id == ""
    assert mismatch_row.stripe_payment_intent_id == ""

    # Second --apply run is completely idempotent: zero writes!
    before_second = _snapshot()
    out2 = StringIO()
    with CaptureQueriesContext(connection) as second_queries:
        call_command(COMMAND, "--apply", "--json", stdout=out2)
    second_sql = [q["sql"].lstrip().lower() for q in second_queries.captured_queries]
    assert [s for s in second_sql if s.startswith(WRITE_PREFIXES)] == []
    assert _snapshot() == before_second
    second = json.loads(out2.getvalue())
    assert second["totals"]["repaired"] == 0
    assert second["totals"]["planned"] == 0
    assert second["buckets"]["already_repaired"] >= 1
    assert second["payment_intents"]["already_repaired"] >= 1


@pytest.mark.django_db
def test_resumable_cursor_and_batch_size_pagination():
    org = _make_org("resume-pi")
    created_entries = [
        _create_legacy_pi_topup(
            org,
            key=f"stripe_pi:pi_resume_{i:03d}",
            stripe_ref=f"pi_resume_{i:03d}",
        )
        for i in range(4)
    ]
    ordered_ids = sorted(e.id for e in created_entries)

    # First page: limit 2, batch-size 1.
    out1 = StringIO()
    call_command(
        COMMAND,
        "--apply",
        "--phase",
        "payment-intents",
        "--org-id",
        str(org.pk),
        "--batch-size",
        "1",
        "--limit",
        "2",
        "--json",
        stdout=out1,
    )
    page1 = json.loads(out1.getvalue())["payment_intents"]
    assert page1["inspected"] == 2
    assert page1["repaired"] == 2
    assert page1["next_cursor"] == str(ordered_ids[1])

    # Confirm only the first two rows are filled so far.
    filled_after_page1 = set(
        ManagedCreditEntry.objects.filter(
            organization=org, stripe_payment_intent_id__gt=""
        ).values_list("id", flat=True)
    )
    assert filled_after_page1 == {ordered_ids[0], ordered_ids[1]}

    # Second page: resume strictly after next_cursor.
    out2 = StringIO()
    call_command(
        COMMAND,
        "--apply",
        "--phase",
        "payment-intents",
        "--org-id",
        str(org.pk),
        "--cursor",
        page1["next_cursor"],
        "--batch-size",
        "1",
        "--limit",
        "2",
        "--json",
        stdout=out2,
    )
    page2 = json.loads(out2.getvalue())["payment_intents"]
    assert page2["inspected"] == 2
    assert page2["repaired"] == 2
    assert page2["next_cursor"] == str(ordered_ids[3])

    filled_after_page2 = set(
        ManagedCreditEntry.objects.filter(
            organization=org, stripe_payment_intent_id__gt=""
        ).values_list("id", flat=True)
    )
    assert filled_after_page2 == set(ordered_ids)

    # Resumable pagination for buckets phase across multiple orgs.
    orgs = [_make_org(f"resume-b-{i}") for i in range(3)]
    for item in orgs:
        _create_legacy_account_with_entries(item)
    ordered_org_ids = sorted(item.pk for item in orgs)

    b_out1 = StringIO()
    call_command(
        COMMAND,
        "--apply",
        "--phase",
        "buckets",
        "--batch-size",
        "1",
        "--limit",
        "1",
        "--json",
        stdout=b_out1,
    )
    b1 = json.loads(b_out1.getvalue())["buckets"]
    assert b1["inspected"] == 1
    assert b1["next_cursor"] is not None

    b_out2 = StringIO()
    call_command(
        COMMAND,
        "--apply",
        "--phase",
        "buckets",
        "--cursor",
        b1["next_cursor"],
        "--batch-size",
        "1",
        "--json",
        stdout=b_out2,
    )
    b2 = json.loads(b_out2.getvalue())["buckets"]
    assert b2["inspected"] >= 2
    for item_id in ordered_org_ids:
        acct = ManagedCreditAccount.objects.get(organization_id=item_id)
        assert acct.entry_seq == 3
        assert acct.purchased_balance_micros == 4_000_000


@pytest.mark.django_db
def test_preflight_validation_and_schema_failure_exit_nonzero_without_mutating():
    org = _make_org("preflight-fail")
    _create_legacy_account_with_entries(org)
    _create_legacy_pi_topup(
        org, key="stripe_pi:pi_preflight_001", stripe_ref="pi_preflight_001"
    )
    before = _snapshot()

    invalid_invocations = [
        ("--apply", "--batch-size", "0"),
        ("--apply", "--limit", "-1"),
        ("--apply", "--lock-timeout-ms", "0"),
        ("--apply", "--statement-timeout-ms", "9999999"),
        ("--apply", "--org-id", "not-a-uuid"),
        ("--apply", "--cursor", str(uuid.uuid4())),  # cursor with --phase=all
        ("--apply", "--database", "nonexistent_alias"),
    ]
    for args in invalid_invocations:
        with pytest.raises(CommandError):
            call_command(COMMAND, *args, stdout=StringIO())

    # Simulate missing table during preflight schema check.
    with (
        patch.object(
            connection.introspection,
            "table_names",
            return_value=["usage_managedcreditaccount"],
        ),
        pytest.raises(CommandError, match="usage_managedcreditentry"),
    ):
        call_command(COMMAND, "--apply", stdout=StringIO())

    assert _snapshot() == before


@pytest.mark.django_db
def test_db_error_and_fail_on_skipped_exit_nonzero():
    org = _make_org("err-org")
    _create_legacy_pi_topup(
        org, key="stripe_pi:pi_fail_batch_001", stripe_ref="pi_fail_batch_001"
    )
    _create_legacy_pi_topup(
        org, key="stripe_pi:pi_secret_LEAKGUARD", stripe_ref="pi_secret_LEAKGUARD"
    )

    # --fail-on-skipped exits non-zero in dry-run without mutating.
    before = _snapshot()
    out_skip = StringIO()
    with pytest.raises(CommandError, match="skipped"):
        call_command(
            COMMAND,
            "--phase",
            "payment-intents",
            "--org-id",
            str(org.pk),
            "--fail-on-skipped",
            stdout=out_skip,
        )
    assert "LEAKGUARD" not in out_skip.getvalue()
    assert _snapshot() == before

    # Simulated database failure during apply increments failed and raises CommandError.
    out_err = StringIO()
    with (
        patch(
            "ee.usage.management.commands.ledger_legacy_backfill_repair._set_local_timeouts",
            side_effect=DatabaseError("simulated lock timeout"),
        ),
        pytest.raises(CommandError, match="failure"),
    ):
        call_command(
            COMMAND,
            "--apply",
            "--phase",
            "payment-intents",
            "--org-id",
            str(org.pk),
            "--json",
            stdout=out_err,
        )
    err_payload = json.loads(out_err.getvalue())
    assert err_payload["payment_intents"]["failed"] == 1
    assert err_payload["payment_intents"]["repaired"] == 0
