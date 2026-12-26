"""Gated, resumable, idempotent preflight and repair for legacy ledger rows.

Migrations ``usage/0032_ledger_opening_buckets`` and
``usage/0033_backfill_topup_payment_intent`` are explicit no-ops during deploy
so rollouts never block on unbounded table scans. This management command runs
the same frozen repair rules safely on demand:

- **Dry-run by default:** never executes ``INSERT``, ``UPDATE``, ``DELETE``,
  ``SELECT ... FOR UPDATE``, or DDL unless ``--apply`` is explicitly passed.
- **Preflight first:** validates CLI flags, database alias, and required tables
  and columns (read-only) before inspecting or mutating any row, exiting
  non-zero on failure without mutating data.
- **Resumable & bounded:** keyset-paginated by primary key (``--cursor``),
  chunked by ``--batch-size``, optionally capped by ``--limit``, with per-batch
  PostgreSQL ``SET LOCAL lock_timeout`` and ``SET LOCAL statement_timeout``.
- **Idempotent:** already-repaired accounts and PaymentIntent-linked top-ups
  are counted under ``already_repaired`` and left untouched; re-running
  ``--apply`` produces zero additional writes.

Phases:
- ``buckets`` (0032 semantics): replays legacy entries in
  ``(occurred_at, created_at, id)`` order to seed wallet bucket balances,
  gross totals, and ``entry_seq`` on ``ManagedCreditAccount``. Accounts that
  already carry phase-2a funded splits or post-legacy entry kinds are skipped
  without modification.
- ``payment-intents`` (0033 semantics): populates blank
  ``stripe_payment_intent_id`` from ``stripe_ref`` on ``topup`` entries whose
  ``idempotency_key`` is ``stripe_pi:<stripe_ref>`` using the append-only
  model queryset helper ``fill_payment_intent``. Invalid refs, client secrets
  (never echoed), and duplicate PaymentIntents held by another top-up are
  skipped safely.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass

import structlog
from django.core.management.base import BaseCommand, CommandError
from django.db import (
    DEFAULT_DB_ALIAS,
    DatabaseError,
    IntegrityError,
    connections,
    transaction,
)

logger = structlog.get_logger(__name__)

_STRIPE_PI_PREFIX = "stripe_pi:"
_PAYMENT_INTENT_ID = re.compile(r"pi_[A-Za-z0-9_]+")
_CLIENT_SECRET = re.compile(r"_secret_", re.IGNORECASE)

_LEGACY_BUCKET_KINDS = frozenset(
    {"topup", "grant", "spend", "refund", "adjustment", "expiry"}
)

_MIN_BATCH_SIZE = 1
_MAX_BATCH_SIZE = 5000
_MIN_LOCK_TIMEOUT_MS = 1
_MAX_LOCK_TIMEOUT_MS = 60_000
_MIN_STATEMENT_TIMEOUT_MS = 1
_MAX_STATEMENT_TIMEOUT_MS = 300_000

_REQUIRED_SCHEMA: dict[str, frozenset[str]] = {
    "usage_managedcreditaccount": frozenset(
        {
            "organization_id",
            "promo_balance_micros",
            "commit_balance_micros",
            "purchased_balance_micros",
            "debt_micros",
            "promo_total_micros",
            "purchased_total_micros",
            "entry_seq",
        }
    ),
    "usage_managedcreditentry": frozenset(
        {
            "id",
            "organization_id",
            "kind",
            "amount_micros",
            "idempotency_key",
            "stripe_ref",
            "stripe_payment_intent_id",
            "occurred_at",
            "created_at",
            "funded_promo_micros",
            "funded_commit_micros",
            "funded_purchased_micros",
            "funded_debt_micros",
        }
    ),
}


@dataclass(frozen=True)
class RepairOptions:
    apply: bool
    phase: str
    org_id: uuid.UUID | None
    cursor: uuid.UUID | None
    batch_size: int
    limit: int
    lock_timeout_ms: int
    statement_timeout_ms: int
    database: str
    as_json: bool
    fail_on_skipped: bool


@dataclass(frozen=True)
class BucketReplay:
    promo: int
    commit: int
    purchased: int
    debt: int
    promo_total: int
    purchased_total: int
    entry_seq: int


@dataclass
class PhaseCounters:
    phase: str
    inspected: int = 0
    planned: int = 0
    repaired: int = 0
    already_repaired: int = 0
    skipped: int = 0
    failed: int = 0
    next_cursor: str | None = None


@dataclass(frozen=True)
class RepairReport:
    mode: str
    phase: str
    database: str
    batch_size: int
    limit: int
    lock_timeout_ms: int
    statement_timeout_ms: int
    buckets: PhaseCounters | None
    payment_intents: PhaseCounters | None

    @property
    def total_repaired(self) -> int:
        return (self.buckets.repaired if self.buckets else 0) + (
            self.payment_intents.repaired if self.payment_intents else 0
        )

    @property
    def total_planned(self) -> int:
        return (self.buckets.planned if self.buckets else 0) + (
            self.payment_intents.planned if self.payment_intents else 0
        )

    @property
    def total_already_repaired(self) -> int:
        return (self.buckets.already_repaired if self.buckets else 0) + (
            self.payment_intents.already_repaired if self.payment_intents else 0
        )

    @property
    def total_skipped(self) -> int:
        return (self.buckets.skipped if self.buckets else 0) + (
            self.payment_intents.skipped if self.payment_intents else 0
        )

    @property
    def total_failed(self) -> int:
        return (self.buckets.failed if self.buckets else 0) + (
            self.payment_intents.failed if self.payment_intents else 0
        )


def _parse_optional_uuid(raw: str, flag_name: str) -> uuid.UUID | None:
    value = raw.strip()
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise CommandError(f"{flag_name} must be a valid UUID") from exc


def _validate_bounded_int(value: int, flag_name: str, low: int, high: int) -> int:
    if value < low or value > high:
        raise CommandError(f"{flag_name} must be between {low} and {high}")
    return value


def _validate_options(
    *,
    apply: bool,
    phase: str,
    org_id_raw: str,
    cursor_raw: str,
    batch_size: int,
    limit: int,
    lock_timeout_ms: int,
    statement_timeout_ms: int,
    database: str,
    as_json: bool,
    fail_on_skipped: bool,
) -> RepairOptions:
    if phase not in ("all", "buckets", "payment-intents"):
        raise CommandError(f"unsupported --phase: {phase}")
    org_id = _parse_optional_uuid(org_id_raw, "--org-id")
    cursor = _parse_optional_uuid(cursor_raw, "--cursor")
    if cursor is not None and phase == "all":
        raise CommandError(
            "--cursor requires an explicit --phase (buckets or payment-intents)"
        )
    _validate_bounded_int(batch_size, "--batch-size", _MIN_BATCH_SIZE, _MAX_BATCH_SIZE)
    if limit < 0:
        raise CommandError("--limit must be >= 0")
    _validate_bounded_int(
        lock_timeout_ms,
        "--lock-timeout-ms",
        _MIN_LOCK_TIMEOUT_MS,
        _MAX_LOCK_TIMEOUT_MS,
    )
    _validate_bounded_int(
        statement_timeout_ms,
        "--statement-timeout-ms",
        _MIN_STATEMENT_TIMEOUT_MS,
        _MAX_STATEMENT_TIMEOUT_MS,
    )
    if database not in connections.databases:
        raise CommandError(f"unknown --database alias: {database}")

    return RepairOptions(
        apply=apply,
        phase=phase,
        org_id=org_id,
        cursor=cursor,
        batch_size=batch_size,
        limit=limit,
        lock_timeout_ms=lock_timeout_ms,
        statement_timeout_ms=statement_timeout_ms,
        database=database,
        as_json=as_json,
        fail_on_skipped=fail_on_skipped,
    )


def _preflight_schema(database: str) -> None:
    """Verify required tables and columns exist (read-only; zero DDL)."""
    conn = connections[database]
    try:
        with conn.cursor() as cursor:
            existing_tables = set(conn.introspection.table_names(cursor))
            for table_name, required_cols in _REQUIRED_SCHEMA.items():
                if table_name not in existing_tables:
                    raise CommandError(
                        f"preflight failed: required table {table_name} does not exist"
                    )
                cols = {
                    col.name
                    for col in conn.introspection.get_table_description(
                        cursor, table_name
                    )
                }
                missing = sorted(required_cols - cols)
                if missing:
                    missing_csv = ", ".join(missing)
                    raise CommandError(
                        f"preflight failed: table {table_name} missing columns: "
                        f"{missing_csv}"
                    )
    except CommandError:
        raise
    except DatabaseError as exc:
        raise CommandError(f"preflight database check failed: {exc}") from exc


def _set_local_timeouts(
    database: str, lock_timeout_ms: int, statement_timeout_ms: int
) -> None:
    """Apply bounded PostgreSQL timeouts for the current transaction only."""
    conn = connections[database]
    if conn.vendor != "postgresql":
        return
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('lock_timeout', %s, true), "
            "set_config('statement_timeout', %s, true)",
            [f"{lock_timeout_ms}ms", f"{statement_timeout_ms}ms"],
        )


def _replay_legacy_buckets(entries: Iterable[tuple[str, int]]) -> BucketReplay:
    """Frozen usage/0032 replay rule over legacy entries."""
    promo = commit = purchased = debt = 0
    promo_total = purchased_total = 0
    seq = 0
    for kind, amount in entries:
        seq += 1
        if amount == 0:
            continue
        if amount > 0:
            repay = min(debt, amount)
            debt -= repay
            rest = amount - repay
            if kind in ("grant", "adjustment"):
                promo += rest
                promo_total += amount
            else:
                purchased += rest
                if kind == "topup":
                    purchased_total += amount
            continue
        need = -amount
        if kind == "expiry":
            take = min(promo, need)
            promo -= take
            debt += need - take
            continue
        take_promo = min(promo, need)
        promo -= take_promo
        need -= take_promo

        take_commit = min(commit, need)
        commit -= take_commit
        need -= take_commit

        take_purchased = min(purchased, need)
        purchased -= take_purchased
        need -= take_purchased

        debt += need
    return BucketReplay(
        promo=promo,
        commit=commit,
        purchased=purchased,
        debt=debt,
        promo_total=promo_total,
        purchased_total=purchased_total,
        entry_seq=seq,
    )


def _payment_intent_rejection_reason(
    idempotency_key: str, stripe_ref: str
) -> str | None:
    """Frozen usage/0033 validation rule (never echoes stripe_ref)."""
    if idempotency_key != _STRIPE_PI_PREFIX + stripe_ref:
        return "stripe_ref_mismatch_with_key"
    if len(stripe_ref) > 255 or not _PAYMENT_INTENT_ID.fullmatch(stripe_ref):
        return "stripe_ref_not_payment_intent_id"
    if _CLIENT_SECRET.search(stripe_ref):
        return "stripe_ref_is_client_secret"
    return None


def _run_buckets_phase(opts: RepairOptions) -> PhaseCounters:
    from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry

    counters = PhaseCounters(phase="buckets")
    last_pk: uuid.UUID | None = opts.cursor
    remaining = opts.limit if opts.limit > 0 else None

    while True:
        take = opts.batch_size if remaining is None else min(opts.batch_size, remaining)
        if take <= 0:
            break
        qs = ManagedCreditAccount.objects.using(opts.database).order_by(
            "organization_id"
        )
        if opts.org_id is not None:
            qs = qs.filter(organization_id=opts.org_id)
        if last_pk is not None:
            qs = qs.filter(organization_id__gt=last_pk)
        batch = list(qs[:take])
        if not batch:
            break

        pending_updates: list[tuple[ManagedCreditAccount, BucketReplay]] = []
        for account in batch:
            counters.inspected += 1
            last_pk = account.organization_id
            raw_entries = list(
                ManagedCreditEntry.objects.using(opts.database)
                .filter(organization_id=account.organization_id)
                .order_by("occurred_at", "created_at", "id")
                .values_list(
                    "kind",
                    "amount_micros",
                    "funded_promo_micros",
                    "funded_commit_micros",
                    "funded_purchased_micros",
                    "funded_debt_micros",
                )
            )
            has_modern = any(
                kind not in _LEGACY_BUCKET_KINDS
                or fp is not None
                or fc is not None
                or fpu is not None
                or fd is not None
                for kind, _amt, fp, fc, fpu, fd in raw_entries
            )
            if has_modern:
                counters.skipped += 1
                logger.info(
                    "ledger_repair_bucket_skipped",
                    org_id=str(account.organization_id),
                    reason="modern_ledger_entries_present",
                )
                continue

            replay = _replay_legacy_buckets(
                (kind, amount) for kind, amount, *_rest in raw_entries
            )
            matches = (
                account.promo_balance_micros == replay.promo
                and account.commit_balance_micros == replay.commit
                and account.purchased_balance_micros == replay.purchased
                and account.debt_micros == replay.debt
                and account.promo_total_micros == replay.promo_total
                and account.purchased_total_micros == replay.purchased_total
                and account.entry_seq == replay.entry_seq
            )
            if matches:
                counters.already_repaired += 1
                continue

            if not opts.apply:
                counters.planned += 1
                continue
            pending_updates.append((account, replay))

        if opts.apply and pending_updates:
            try:
                with transaction.atomic(using=opts.database):
                    _set_local_timeouts(
                        opts.database,
                        opts.lock_timeout_ms,
                        opts.statement_timeout_ms,
                    )
                    for account, replay in pending_updates:
                        updated = (
                            ManagedCreditAccount.objects.using(opts.database)
                            .filter(
                                organization_id=account.organization_id,
                                entry_seq=account.entry_seq,
                                promo_balance_micros=account.promo_balance_micros,
                                commit_balance_micros=account.commit_balance_micros,
                                purchased_balance_micros=account.purchased_balance_micros,
                                debt_micros=account.debt_micros,
                            )
                            .update(
                                promo_balance_micros=replay.promo,
                                commit_balance_micros=replay.commit,
                                purchased_balance_micros=replay.purchased,
                                debt_micros=replay.debt,
                                promo_total_micros=replay.promo_total,
                                purchased_total_micros=replay.purchased_total,
                                entry_seq=replay.entry_seq,
                            )
                        )
                        if updated == 1:
                            counters.repaired += 1
                        else:
                            counters.skipped += 1
                            logger.warning(
                                "ledger_repair_bucket_concurrent_change",
                                org_id=str(account.organization_id),
                            )
            except DatabaseError as exc:
                counters.failed += len(pending_updates)
                logger.exception(
                    "ledger_repair_bucket_batch_failed",
                    batch_updates=len(pending_updates),
                    error=str(exc),
                )

        if remaining is not None:
            remaining -= len(batch)
            if remaining <= 0:
                break
        if len(batch) < take:
            break

    counters.next_cursor = str(last_pk) if last_pk is not None else None
    return counters


def _run_payment_intents_phase(opts: RepairOptions) -> PhaseCounters:
    from ee.usage.models.managed_credits import ManagedCreditEntry

    counters = PhaseCounters(phase="payment-intents")
    last_pk: uuid.UUID | None = opts.cursor
    remaining = opts.limit if opts.limit > 0 else None
    claimed_pis: set[str] = set()

    while True:
        take = opts.batch_size if remaining is None else min(opts.batch_size, remaining)
        if take <= 0:
            break
        qs = (
            ManagedCreditEntry.objects.using(opts.database)
            .filter(
                kind=ManagedCreditEntry.Kind.TOPUP,
                idempotency_key__startswith=_STRIPE_PI_PREFIX,
            )
            .order_by("id")
        )
        if opts.org_id is not None:
            qs = qs.filter(organization_id=opts.org_id)
        if last_pk is not None:
            qs = qs.filter(id__gt=last_pk)
        batch = list(
            qs.values_list(
                "id", "idempotency_key", "stripe_ref", "stripe_payment_intent_id"
            )[:take]
        )
        if not batch:
            break

        pending_fills: list[tuple[uuid.UUID, str]] = []
        for entry_id, idempotency_key, stripe_ref, current_pi in batch:
            counters.inspected += 1
            last_pk = entry_id

            if current_pi:
                counters.already_repaired += 1
                claimed_pis.add(current_pi)
                continue

            reason = _payment_intent_rejection_reason(idempotency_key, stripe_ref)
            if reason is not None:
                counters.skipped += 1
                logger.warning(
                    "ledger_repair_pi_skipped",
                    entry_id=str(entry_id),
                    reason=reason,
                )
                continue

            already_held = stripe_ref in claimed_pis or (
                ManagedCreditEntry.objects.using(opts.database)
                .filter(
                    kind=ManagedCreditEntry.Kind.TOPUP,
                    stripe_payment_intent_id=stripe_ref,
                )
                .exists()
            )
            if already_held:
                counters.skipped += 1
                logger.warning(
                    "ledger_repair_pi_skipped",
                    entry_id=str(entry_id),
                    reason="payment_intent_already_held",
                )
                continue

            claimed_pis.add(stripe_ref)
            if not opts.apply:
                counters.planned += 1
                continue
            pending_fills.append((entry_id, stripe_ref))

        if opts.apply and pending_fills:
            try:
                with transaction.atomic(using=opts.database):
                    _set_local_timeouts(
                        opts.database,
                        opts.lock_timeout_ms,
                        opts.statement_timeout_ms,
                    )
                    for entry_id, stripe_ref in pending_fills:
                        try:
                            with transaction.atomic(using=opts.database):
                                updated = (
                                    ManagedCreditEntry.objects.using(opts.database)
                                    .filter(pk=entry_id)
                                    .fill_payment_intent(stripe_ref)
                                )
                        except IntegrityError:
                            counters.skipped += 1
                            logger.warning(
                                "ledger_repair_pi_conflict",
                                entry_id=str(entry_id),
                                reason="unique_constraint_conflict",
                            )
                            continue
                        if updated == 1:
                            counters.repaired += 1
                        else:
                            counters.already_repaired += 1
            except DatabaseError as exc:
                counters.failed += len(pending_fills)
                logger.exception(
                    "ledger_repair_pi_batch_failed",
                    batch_updates=len(pending_fills),
                    error=str(exc),
                )

        if remaining is not None:
            remaining -= len(batch)
            if remaining <= 0:
                break
        if len(batch) < take:
            break

    counters.next_cursor = str(last_pk) if last_pk is not None else None
    return counters


class Command(BaseCommand):
    help = (
        "Gated, resumable, idempotent preflight and repair for legacy ledger "
        "opening buckets (usage/0032) and top-up PaymentIntent backfill "
        "(usage/0033). Dry-run by default; pass --apply to mutate."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Persist repairs (dry-run by default; no writes without --apply)",
        )
        parser.add_argument(
            "--phase",
            choices=("all", "buckets", "payment-intents"),
            default="all",
            help="Which repair phase to run (default: all)",
        )
        parser.add_argument(
            "--org-id",
            default="",
            help="Restrict preflight/repair to one organization UUID",
        )
        parser.add_argument(
            "--cursor",
            default="",
            help="Resume keyset pagination strictly after this UUID (requires single --phase)",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=200,
            help="Rows per keyset batch (1..5000, default: 200)",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Maximum rows to inspect per phase in this invocation (0 = unbounded)",
        )
        parser.add_argument(
            "--lock-timeout-ms",
            type=int,
            default=2000,
            help="PostgreSQL SET LOCAL lock_timeout in milliseconds when applying (default: 2000)",
        )
        parser.add_argument(
            "--statement-timeout-ms",
            type=int,
            default=10000,
            help="PostgreSQL SET LOCAL statement_timeout in milliseconds when applying (default: 10000)",
        )
        parser.add_argument(
            "--database",
            default=DEFAULT_DB_ALIAS,
            help=f"Django database alias (default: {DEFAULT_DB_ALIAS})",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=False,
            help="Emit one JSON summary object",
        )
        parser.add_argument(
            "--fail-on-skipped",
            action="store_true",
            default=False,
            help="Exit non-zero when any rows are skipped due to validation or conflicts",
        )

    def handle(self, *args, **options):
        opts = _validate_options(
            apply=bool(options["apply"]),
            phase=str(options["phase"]),
            org_id_raw=str(options["org_id"]),
            cursor_raw=str(options["cursor"]),
            batch_size=int(options["batch_size"]),
            limit=int(options["limit"]),
            lock_timeout_ms=int(options["lock_timeout_ms"]),
            statement_timeout_ms=int(options["statement_timeout_ms"]),
            database=str(options["database"]),
            as_json=bool(options["json"]),
            fail_on_skipped=bool(options["fail_on_skipped"]),
        )
        _preflight_schema(opts.database)

        bucket_counters: PhaseCounters | None = None
        pi_counters: PhaseCounters | None = None

        if opts.phase in ("all", "buckets"):
            bucket_counters = _run_buckets_phase(opts)
        if opts.phase in ("all", "payment-intents"):
            pi_counters = _run_payment_intents_phase(opts)

        report = RepairReport(
            mode="apply" if opts.apply else "dry_run",
            phase=opts.phase,
            database=opts.database,
            batch_size=opts.batch_size,
            limit=opts.limit,
            lock_timeout_ms=opts.lock_timeout_ms,
            statement_timeout_ms=opts.statement_timeout_ms,
            buckets=bucket_counters,
            payment_intents=pi_counters,
        )

        logger.info(
            "ledger_legacy_backfill_repair_complete",
            mode=report.mode,
            phase=report.phase,
            planned=report.total_planned,
            repaired=report.total_repaired,
            already_repaired=report.total_already_repaired,
            skipped=report.total_skipped,
            failed=report.total_failed,
        )

        if opts.as_json:
            payload = {
                "mode": report.mode,
                "phase": report.phase,
                "database": report.database,
                "batch_size": report.batch_size,
                "limit": report.limit,
                "lock_timeout_ms": report.lock_timeout_ms,
                "statement_timeout_ms": report.statement_timeout_ms,
                "buckets": asdict(report.buckets) if report.buckets else None,
                "payment_intents": (
                    asdict(report.payment_intents) if report.payment_intents else None
                ),
                "totals": {
                    "planned": report.total_planned,
                    "repaired": report.total_repaired,
                    "already_repaired": report.total_already_repaired,
                    "skipped": report.total_skipped,
                    "failed": report.total_failed,
                },
            }
            self.stdout.write(json.dumps(payload, sort_keys=True))
        else:
            self._write_text(report)

        if report.total_failed > 0:
            raise CommandError(
                f"ledger legacy backfill repair encountered {report.total_failed} failure(s)"
            )
        if opts.fail_on_skipped and report.total_skipped > 0:
            raise CommandError(
                f"ledger legacy backfill repair skipped {report.total_skipped} row(s)"
            )

    def _write_text(self, report: RepairReport) -> None:
        out = self.stdout.write
        out(
            f"Ledger legacy backfill repair mode={report.mode} phase={report.phase} "
            f"database={report.database} batch_size={report.batch_size} "
            f"lock_timeout_ms={report.lock_timeout_ms} "
            f"statement_timeout_ms={report.statement_timeout_ms}"
        )
        for section in (report.buckets, report.payment_intents):
            if section is None:
                continue
            out(
                f"PHASE {section.phase} inspected={section.inspected} "
                f"planned={section.planned} repaired={section.repaired} "
                f"already_repaired={section.already_repaired} "
                f"skipped={section.skipped} failed={section.failed} "
                f"next_cursor={section.next_cursor or ''}"
            )
        out(
            f"summary: mode={report.mode} planned={report.total_planned} "
            f"repaired={report.total_repaired} "
            f"already_repaired={report.total_already_repaired} "
            f"skipped={report.total_skipped} failed={report.total_failed}"
        )
