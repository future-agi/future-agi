"""Read-only overflow adoption audit. JSONL contains aggregates, never sample rows.

The unit of work is one explicitly named project (optionally one task/cohort).
A capped or failed read is never a successful zero. Forecasts are comparisons at
one seed, not predictions of the actual members drawn when a policy is saved.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Count, Max, Min, Q
from tfc.routers import force_primary

from tracer.models.eval_sampling import EvalSamplingCohort, EvalSamplingMember
from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import EvalLogger
from tracer.selectors.eval_tasks.row_resolver import (
    EvalTaskReadBudgetExceeded,
    EvalTaskSelectionRejected,
)
from tracer.services.clickhouse.v2.adapter import _OVERFLOW_KEY_PREFIXES
from tracer.services.clickhouse.v2.query_service import get_v2_query_client
from tracer.services.eval_tasks.sampling.audit import MAX_AUDIT_STRATA, parse_stratum
from tracer.services.eval_tasks.sampling.errors import (
    SamplingProofBoundExceeded,
    SamplingReadCeilingExceeded,
    SamplingReadPressure,
    SamplingStatementTooLarge,
    SamplingValueTooLarge,
)
from tracer.services.eval_tasks.sampling.policy import (
    ATTRIBUTE_SEMANTICS,
    OVERFLOW_V1,
    InvalidSamplingPolicy,
    parse_time,
)
from tracer.services.eval_tasks.sampling.query import (
    SamplingQuery,
    live_scan_statement,
    rendered_statement_bytes,
    stream_query,
)
from tracer.services.eval_tasks.sampling.service import (
    SamplingPreviewTooLarge,
    task_policy,
)

METRICS = (
    "eligible_units",
    "eligible_rows",
    "expected_units",
    "expected_rows",
    "selected_units",
    "selected_rows",
)
READ_LIMIT = (SamplingReadPressure, SamplingReadCeilingExceeded)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MAX_SUBJECTS = 100
# One residency statement may expand at most this many keys per physical row.
KEY_BATCH = 8


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def span_roles(policy: dict) -> dict[str, set[str]]:
    roles: dict[str, set[str]] = defaultdict(set)
    for rule in policy["strata"]:
        for predicate in rule["filters"]:
            if predicate["source"] == "span":
                roles[predicate["key"]].add("predicate:" + predicate["op"])
    for group in policy["group_by"]:
        if group["source"] == "span":
            roles[group["key"]].add("group")
    if policy["sampling_unit"] == "attribute":
        attr = policy["unit_attribute"]
        if attr["source"] == "span":
            roles[attr["key"]].add("unit")
    return roles


@contextmanager
def pg_snapshot():
    # SET TRANSACTION must be the first statement of the outer transaction;
    # never turn a caller's transaction into a read-only one or silently nest.
    if connection.vendor != "postgresql" or not connection.get_autocommit():
        raise CommandError("The audit requires a new PostgreSQL transaction.")
    with transaction.atomic(), force_primary():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SET LOCAL statement_timeout = '30s'")
        yield


@dataclass
class Subject:
    task: EvalTask
    policy: dict
    version: str
    snapshot: datetime
    cohort: EvalSamplingCohort | None
    evaluators: int
    pending: int

    def query(self, policy, window=None) -> SamplingQuery:
        return SamplingQuery(
            self.task, policy, self.version, self.snapshot, scan_window=window
        )

    @property
    def ids(self) -> dict:
        return {
            "task_id": str(self.task.pk),
            "project_id": str(self.task.project_id),
            "cohort_id": str(self.cohort.pk) if self.cohort else None,
        }


def inventory(project_id, task_id, cohort_id, clock):
    """Materialize a bounded PG inventory, without holding it open over CH I/O."""
    subjects: list[Subject] = []
    problems: list[tuple[str, str | None, str]] = []
    with pg_snapshot():
        tasks = EvalTask.objects.using("default").filter(project_id=project_id)
        if task_id:
            tasks = tasks.filter(pk=task_id)
        # A previously sampled task can have only a historical closed cohort left.
        tasks = tasks.filter(
            Q(sampling_policy__isnull=False) | Q(sampling_cohorts__isnull=False)
        )
        batch = list(
            tasks.select_related("project")
            .only(
                "id",
                "run_type",
                "status",
                "filters",
                "sampling_policy",
                "row_type",
                "project_id",
                "project__id",
                "project__sampling_contact_attribute",
            )
            .distinct()
            .order_by("pk")[: MAX_SUBJECTS + 1]
        )
        if len(batch) > MAX_SUBJECTS:
            raise CommandError(
                "Project inventory exceeds the task limit. Specify --task-id."
            )
        if task_id and not batch:
            raise CommandError("No matching sampled task in this project.")
        for task in batch:
            evaluators = task.evals.using("default").count()
            pending = (
                EvalLogger.objects.using("default")
                .filter(eval_task_id=str(task.pk), status="pending")
                .count()
            )
            cohorts = EvalSamplingCohort.objects.using("default").filter(task=task)
            if cohort_id:
                cohorts = cohorts.filter(pk=cohort_id)
            elif task.sampling_policy is None:
                cohorts = cohorts.filter(policy__mode="closed")
            policy = None
            version = None
            if not cohort_id and task.sampling_policy is not None:
                try:
                    policy, version = task_policy(task, now=clock)
                except InvalidSamplingPolicy:
                    problems.append((str(task.pk), None, "INVALID_POLICY"))
                cohorts = cohorts.filter(
                    Q(policy__mode="closed") | Q(policy_version=version)
                )
            records = list(
                cohorts.annotate(
                    audit_decided=Count("members"),
                    audit_selected=Count("members", filter=Q(members__selected=True)),
                ).order_by("pk")[: MAX_SUBJECTS + 1]
            )
            if len(records) > MAX_SUBJECTS:
                raise CommandError(
                    "Task inventory exceeds the cohort limit. Specify --task-id and --cohort-id."
                )
            if cohort_id and not records:
                raise CommandError("No matching cohort on this task.")
            current_seen = False
            for c in records:
                current_seen |= c.policy_version == version
                context = c.selection_context or {}
                if str(context.get("project_id", project_id)) != str(project_id):
                    problems.append(
                        (str(task.pk), str(c.pk), "PROJECT_CONTEXT_MISMATCH")
                    )
                    continue
                frozen_task = EvalTask(
                    id=task.pk,
                    project=task.project,
                    run_type=task.run_type,
                    status=task.status,
                    row_type=context.get("row_type", task.row_type),
                    filters=context.get("filters", task.filters or {}),
                    sampling_policy=c.policy,
                )
                subjects.append(
                    Subject(
                        frozen_task,
                        c.policy,
                        c.policy_version,
                        c.frozen_at if c.policy["mode"] == "closed" else clock,
                        c,
                        evaluators,
                        pending,
                    )
                )
            if policy is not None and version is not None and not current_seen:
                subjects.append(
                    Subject(task, policy, version, clock, None, evaluators, pending)
                )
            if len(subjects) + len(problems) > MAX_SUBJECTS:
                raise CommandError(
                    "Project inventory exceeds the subject limit. Specify a narrower task/cohort."
                )
    return subjects, problems


class StatementLimit(Exception):
    pass


class Reads:
    """One sequential statement budget for preflight, residency, replay and retries."""

    def __init__(self, limit, sleep_ms):
        self.limit, self.sleep_ms, self.used = limit, sleep_ms, 0

    def rows(self, sql, params, *, cap):
        if self.used >= self.limit:
            raise StatementLimit
        if self.used:
            time.sleep(self.sleep_ms / 1000)
        self.used += 1
        rows = []
        for block in stream_query(sql, params):
            if len(rows) + len(block) > cap:
                raise SamplingPreviewTooLarge("Audit result exceeded its row bound.")
            rows.extend(block)
        return rows


def preflight(reads):
    ((clock, version),) = reads.rows("SELECT now64(6, 'UTC'), version()", {}, cap=1)
    columns = dict(
        reads.rows(
            """SELECT name, type FROM system.columns
        WHERE database = currentDatabase() AND table = 'spans'
        AND name IN ('attrs_string','attrs_bool','attrs_number','attributes_extra')""",
            {},
            cap=4,
        )
    )
    types = {"attrs_string": "String", "attrs_number": "Float64", "attrs_bool": "UInt8"}
    if not str(version).startswith("25.3.") or any(
        columns.get(k) not in {f"Map(String, {v})", f"Map(LowCardinality(String), {v})"}
        for k, v in types.items()
    ):
        raise CommandError("Unsupported ClickHouse version or typed-map schema.")
    extra = columns.get("attributes_extra", "")
    if extra != "String" and not (extra == "JSON" or extra.startswith("JSON(")):
        raise CommandError("Unsupported overflow column schema.")
    names = (
        "max_query_size",
        "readonly",
        "max_memory_usage",
        "max_execution_time",
        "max_threads",
        "max_expanded_ast_elements",
        "enable_analyzer",
        "short_circuit_function_evaluation",
        "query_plan_merge_expressions",
        "enable_named_columns_in_function_tuple",
        "optimize_move_to_prewhere",
        "read_overflow_mode",
        "timeout_overflow_mode",
        "result_overflow_mode",
        "group_by_overflow_mode",
    )
    settings = dict(
        reads.rows(
            "SELECT name, value FROM system.settings WHERE name IN %(names)s",
            {"names": names},
            cap=len(names),
        )
    )
    limit = int(settings["max_query_size"])
    if limit <= 0:
        raise CommandError("Could not establish a finite statement-size bound.")
    client = get_v2_query_client()
    server_only = (
        client.server_enforced_readonly
        and not client.allow_query_settings_with_server_readonly
    )
    if any(
        settings.get(name) != "throw"
        for name in (
            "read_overflow_mode",
            "timeout_overflow_mode",
            "result_overflow_mode",
            "group_by_overflow_mode",
        )
    ):
        raise CommandError("A partial-result read profile cannot certify counts.")
    if server_only and settings.get("readonly") not in ("1", "2"):
        raise CommandError("The server-only reader is not read-only.")
    # Do not serialize arbitrary server setting values, environment, or DSNs.
    return (
        clock.replace(tzinfo=UTC) if clock.tzinfo is None else clock.astimezone(UTC)
    ), {
        "overflow_storage": "string" if extra == "String" else "json",
        "size_limit": limit,
        "hourly_residency": server_only,
        "strips_inline_settings": client.server_enforced_readonly,
        "numeric_settings": {
            name: int(settings[name])
            for name in names
            if str(settings.get(name, "")).isascii()
            and str(settings.get(name, "")).isdecimal()
        },
        "short_circuit_function_evaluation": next(
            (
                mode
                for mode in ("enable", "force_enable", "disable")
                if mode == settings.get("short_circuit_function_evaluation")
            ),
            "unknown",
        ),
    }


def slices(
    start: datetime, end: datetime, step: timedelta, cutover=None
) -> Iterator[tuple[datetime, datetime]]:
    while start < end:
        stop = min(start + step, end)
        if cutover is not None and start < cutover < stop:
            stop = cutover
        yield start, stop
        start = stop


RESIDENCY_FIELDS = (
    "typed_rows",
    "overflow_rows",
    "collision_rows",
    "nonscalar_rows",
    "max_string_raw_bytes",
    "approx_distinct_values",
    "invalid_json_rows",
    "nested_only_rows",
)


def residency_statement(project, keys, start, end):
    """Count physical versions, not units. JSON paths are bound literal segments."""
    params = {"project": str(project), "keys": list(keys), "start": start, "end": end}
    nested = []
    for i, key in enumerate(keys):
        if "." not in key:
            continue
        params[f"key{i}"] = key
        path = []
        for j, segment in enumerate(key.split(".")):
            params[f"seg{i}_{j}"] = segment
            path.append(f"%(seg{i}_{j})s")
        nested.append(
            f"(k = %(key{i})s AND JSONExtractRaw(d, {', '.join(path)}) != '')"
        )
    nested_exists = " OR ".join(nested) or "0"
    return (
        f"""WITH toString(attributes_extra) AS d, JSONExtractRaw(d, k) AS raw,
        (mapContains(attrs_string,k) OR mapContains(attrs_number,k) OR mapContains(attrs_bool,k)) AS typed
        SELECT k, countIf(typed), countIf(NOT typed AND raw != ''), countIf(typed AND raw != ''),
        countIf(NOT typed AND substring(raw,1,1) IN ('n','{{','[')),
        maxIf(length(raw), NOT typed AND substring(raw,1,1) = '"'),
        uniqCombinedIf(raw, NOT typed AND raw != ''), countIf(d NOT IN ('','{{}}') AND NOT isValidJSON(d)),
        countIf(NOT typed AND raw = '' AND ({nested_exists}))
        FROM spans ARRAY JOIN %(keys)s AS k
        PREWHERE project_id = %(project)s AND start_time >= %(start)s AND start_time < %(end)s
        WHERE is_deleted = 0 GROUP BY k""",
        params,
    )


def scan_residency(reads, subjects, profile, cutover, emit, key_label):
    # Coalesce identical project/time intervals across all cohorts before any
    # scan. A physical count is triage only; never infer cohort membership here.
    plans: dict[tuple, list[int]] = defaultdict(list)
    flags: dict[int, set[str]] = defaultdict(set)
    roles_by_subject = [span_roles(subject.policy) for subject in subjects]
    for index, subject in enumerate(subjects):
        if not roles_by_subject[index]:
            continue
        policy = subject.policy
        end = (
            parse_time(policy["window"]["end"])
            if policy["mode"] == "closed"
            else subject.snapshot
        )
        start = (
            parse_time(policy["window"]["start"])
            if policy["mode"] == "closed"
            else end - 7 * DAY
        )
        if not timedelta(0) < end - start <= 31 * DAY:
            raise CommandError("Stored window exceeds the audit bound.")
        for interval in slices(
            start, end, HOUR if profile["hourly_residency"] else DAY, cutover
        ):
            plans[interval].append(index)
    for (lo, hi), indices in sorted(plans.items()):
        keys: dict[str, list[int]] = defaultdict(list)
        for index in indices:
            for key in roles_by_subject[index]:
                keys[key].append(index)
        ordered = sorted(keys)
        for offset in range(0, len(ordered), KEY_BATCH):
            batch = ordered[offset : offset + KEY_BATCH]
            project = subjects[indices[0]].task.project_id
            for start, end, rows in residency_slices(reads, project, batch, lo, hi):
                if rows is None:
                    emit(
                        "residency_incomplete",
                        start=start.isoformat(),
                        end=end.isoformat(),
                    )
                    for k in batch:
                        for index in keys[k]:
                            flags[index].add("NEEDS_NARROWER_RUN")
                    continue
                counts_by_key = {k: counts for k, *counts in rows}
                for k in batch:
                    counts = counts_by_key.get(k, [0] * len(RESIDENCY_FIELDS))
                    statistics = dict(
                        zip(RESIDENCY_FIELDS, map(int, counts), strict=True)
                    )
                    emit(
                        "residency",
                        key=key_label(k),
                        start=start.isoformat(),
                        end=end.isoformat(),
                        **statistics,
                    )
                    for index in keys[k]:
                        if statistics["overflow_rows"]:
                            flags[index].add("_OVERFLOW_ROWS")
                        if statistics["nested_only_rows"]:
                            flags[index].add("NESTED_ONLY_PRESENT")
                        if statistics["collision_rows"]:
                            flags[index].add("COLLISION_PRESENT")
    return flags


def residency_slices(reads, project, batch, start, end):
    try:
        rows = reads.rows(
            *residency_statement(project, batch, start, end), cap=len(batch)
        )
    except READ_LIMIT:
        if end - start > HOUR:
            for lo, hi in slices(start, end, HOUR):
                yield from residency_slices(reads, project, batch, lo, hi)
        else:
            yield start, end, None
    else:
        yield start, end, rows


def pin_check(subject, cells):
    cohort = subject.cohort
    if not cohort or subject.policy["mode"] != "closed":
        return "not_applicable"
    if not cohort.complete:
        return "incomplete"
    # Frozen closed cohorts persist selected units only; a preview cell with
    # zero selections legitimately has no row. This is the sampling_audit
    # population check, not proof of identical member IDs.
    with pg_snapshot():
        persisted = list(
            EvalSamplingMember.objects.using("default")
            .filter(cohort=cohort)
            .values("stratum")
            .annotate(
                selected=Count("id", filter=Q(selected=True)),
                n_min=Min("population_size"),
                n_max=Max("population_size"),
                p_min=Min("inclusion_probability"),
                p_max=Max("inclusion_probability"),
            )
            .order_by("stratum")[: MAX_AUDIT_STRATA + 1]
        )
    if len(persisted) > MAX_AUDIT_STRATA:
        raise SamplingPreviewTooLarge("Persisted cohort exceeds the stratum bound.")
    remaining = cells.copy()
    for row in persisted:
        cell = remaining.pop(row["stratum"], None)
        if (
            cell is None
            or cell["eligible_units"] != row["n_min"]
            or row["n_min"] != row["n_max"]
            or cell["selected_units"] != row["selected"]
            or row["p_min"] != row["p_max"]
        ):
            return "changed"
    return (
        "changed"
        if any(cell["selected_units"] for cell in remaining.values())
        else "match"
    )


def preview(reads, statement):
    rows = reads.rows(*statement, cap=MAX_AUDIT_STRATA)
    return {label: dict(zip(METRICS, numbers, strict=True)) for label, *numbers in rows}


def preview_pair(reads, subject, old, new, window=None):
    # Row filters can read PG label/eval metadata during compilation. Capture
    # the same metadata for both policies, then release PG before CH I/O.
    with pg_snapshot():
        first = subject.query(old, window).preview()
        second = subject.query(new, window).preview()
    return preview(reads, first), preview(reads, second)


def namespace_statement(subject, policy):
    # Reuse the exact canonical unit relation (including missing_id and row
    # ownership). Only two counts cross the CH boundary; no sample of IDs.
    query = subject.query(policy)
    sql = (
        query._source()
        + """ SELECT countIf(startsWith(unit_id, 'attribute:')),
        countIf(NOT startsWith(unit_id, 'attribute:')) FROM units"""
    )
    return sql, query.params


def namespaces(reads, statement):
    ((attribute, fallback),) = reads.rows(*statement, cap=1)
    return {"attribute_units": int(attribute), "fallback_units": int(fallback)}


def differences(old, new):
    return {key: new[key] - old[key] for key in old}


def statement_sizes(subject, policy, page_size):
    """Compile only. A deterministic synthetic page, never persisted member IDs."""

    def query():
        return subject.query(policy)

    page = [f"{policy['sampling_unit']}:{i:032x}" for i in range(page_size)]
    row_page = [f"{i:032x}" for i in range(page_size)]
    builders = {
        "preview": lambda: query().preview(),
        "rows": lambda: query().rows(),
        "current_rows": lambda: query().current_rows(row_page),
    }
    if policy["mode"] == "closed":
        builders.update(
            members=lambda: query().members(),
            rows_page=lambda: query().rows(unit_ids=page),
        )
    else:
        builders["live_scan_windows"] = lambda: live_scan_statement(
            subject.task, policy, subject.snapshot, subject.snapshot - DAY
        )
        builders["live_member_decisions"] = lambda: query().live_member_decisions(page)
        if subject.task.row_type == "sessions":
            builders.update(
                live_session_candidates=lambda: query().live_session_candidates(
                    subject.snapshot - DAY
                ),
                live_session_rows=lambda: query().live_session_rows(row_page),
            )
    sizes = {}
    blocked = []
    for kind, build in builders.items():
        try:
            sizes[kind] = rendered_statement_bytes(*build())
        except SamplingProofBoundExceeded:
            blocked.append(kind)
    return sizes, blocked


def slice_diagnostics(reads, subject, old, new, emit):
    """Reclassifying a daily slice can change its strata, quotas and unit IDs.

    Don't sum daily expectations or compare a partial replay to frozen members.
    Only an immutable span-row population has additive row counts and the
    max..sum bound on its cross-day unit count without replaying a wider scope.
    """
    window = subject.query(old).scan_window
    start, end = (parse_time(window[k]) for k in ("start", "end"))
    if end - start <= DAY:
        emit(
            "failed_window", start=start.isoformat(), end=end.isoformat(), **subject.ids
        )
        return
    largest, total, rows = [0, 0], [0, 0], [0, 0]
    for lo, hi in slices(start, end, DAY):
        bounds = {"start": lo.isoformat(), "end": hi.isoformat()}
        try:
            pair = preview_pair(reads, subject, old, new, bounds)
        except READ_LIMIT:
            emit("failed_window", **bounds, **subject.ids)
            return
        counts = []
        for idx, cells in enumerate(pair):
            n = sum(cell["eligible_units"] for cell in cells.values())
            count = sum(cell["eligible_rows"] for cell in cells.values())
            largest[idx] = max(largest[idx], n)
            total[idx] += n
            rows[idx] += count
            counts.append({"eligible_units": n, "eligible_rows": count})
        emit(
            "slice",
            old=counts[0],
            new=counts[1],
            delta=differences(counts[0], counts[1]),
            **bounds,
            **subject.ids,
        )
    if subject.task.row_type == "spans":
        emit(
            "slice_bounds",
            eligible_rows_delta=rows[1] - rows[0],
            old_unit_bounds=[largest[0], total[0]],
            new_unit_bounds=[largest[1], total[1]],
            **subject.ids,
        )


def compare(reads, subject, flags, profile, emit):
    old = {k: v for k, v in subject.policy.items() if k != ATTRIBUTE_SEMANTICS}
    new = {**old, ATTRIBUTE_SEMANTICS: OVERFLOW_V1}
    marked = subject.policy.get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1
    with pg_snapshot():
        sizes, blocked = statement_sizes(subject, new, profile["size_page"])
    emit(
        "statement_bytes",
        synthetic_unit_page=profile["size_page"],
        synthetic_row_page=profile["size_page"],
        limit=profile["size_limit"],
        sizes=sizes,
        proof_bound_exceeded=blocked,
        **subject.ids,
    )
    if blocked:
        flags.add("PROOF_BOUND_EXCEEDED")
    if any(size > profile["size_limit"] for size in sizes.values()):
        flags.add("SQL_TOO_LARGE")
    try:
        before, after = preview_pair(reads, subject, old, new)
    except READ_LIMIT:
        flags.add("NEEDS_NARROWER_RUN")
        slice_diagnostics(reads, subject, old, new, emit)
        return None
    pin = pin_check(subject, after if marked else before)
    if pin not in ("match", "not_applicable"):
        flags.add("PIN_" + pin.upper())
    emit(
        "pin",
        semantics="overflow-v1" if marked else "legacy",
        population_check=pin,
        **subject.ids,
    )
    quota_misses = set(old.get("cell_quotas", {})) - after.keys()
    if quota_misses:
        flags.add("DEAD_QUOTA_KEYS")
        emit("dead_quotas", cells=sorted(map(digest, quota_misses)), **subject.ids)
    if old["sampling_unit"] == "attribute":
        with pg_snapshot():
            statements = [namespace_statement(subject, policy) for policy in (old, new)]
        first, second = (namespaces(reads, statement) for statement in statements)
        delta = differences(first, second)
        if any(delta.values()):
            flags.add("IDENTITY_CHANGES")
        emit("unit_namespaces", old=first, new=second, delta=delta, **subject.ids)
    zero = dict.fromkeys(METRICS, 0)
    breakdown: dict[tuple[str, str], tuple[Counter, Counter]] = defaultdict(
        lambda: (Counter(), Counter())
    )
    spend = 0.0
    for label in sorted(before.keys() | after.keys()):
        first, second = before.get(label, zero), after.get(label, zero)
        delta = differences(first, second)
        # A cell's rate or closed quota depends only on its identity and N.
        # At the same N, rows and policy, parallel Float64 aggregation order
        # alone can change the low bits, not the actual expectation.
        if delta["eligible_units"] == 0:
            delta["expected_units"] = 0
            if delta["eligible_rows"] == 0:
                delta["expected_rows"] = 0
        rule, groups = parse_stratum(label)
        axes = [("rule", digest(rule))]
        for idx, group in enumerate(groups):
            # Keep missing and present-null distinct without revealing either
            # group contents or the stratum's user-supplied name.
            axes.append((f"group:{idx}", digest(json.dumps(group))))
        for axis in axes:
            totals = breakdown[axis]
            totals[0].update(first)
            totals[1].update(second)
        evaluations = delta["expected_rows"] * subject.evaluators
        spend += evaluations
        if any(delta.values()):
            flags.add("POPULATION_CHANGES")
        emit(
            "cell",
            cell=digest(label),
            old=first,
            new=second,
            delta=delta,
            expected_evaluations_delta=evaluations,
            **subject.ids,
        )
    for (axis_name, label_hash), (old_counts, new_counts) in sorted(breakdown.items()):
        emit(
            "breakdown",
            axis=axis_name,
            label=label_hash,
            old=dict(old_counts),
            new=dict(new_counts),
            delta=differences(old_counts, new_counts),
            **subject.ids,
        )
    if not flags:
        # Equal cell counts do not prove an identical set of units.
        flags.add("NO_MEASURED_DELTA")
    return spend


class Command(BaseCommand):
    help = "Compare pinned sampling populations without writing decisions. Outputs aggregate JSON lines."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser):
        parser.add_argument("--project-id", required=True, type=UUID)
        parser.add_argument("--task-id", type=UUID)
        parser.add_argument(
            "--cohort-id",
            type=UUID,
            help="Requires --task-id. Compare just this stored policy.",
        )
        parser.add_argument(
            "--max-statements",
            type=int,
            default=128,
            help="Total ClickHouse statements (1–4096).",
        )
        parser.add_argument(
            "--sleep-ms",
            type=int,
            default=100,
            help="Pause between ClickHouse statements (0–10000).",
        )
        parser.add_argument("--hash-keys", action="store_true")
        parser.add_argument(
            "--size-page",
            type=int,
            default=1,
            help="Synthetic IDs per page when reporting rendered bytes (1–512). Never executes these probes.",
        )
        parser.add_argument(
            "--schema-cutover",
            help="Optional timezone-aware time to split physical residency counts.",
        )

    def handle(self, *args, **options):
        if (
            not 1 <= options["max_statements"] <= 4096
            or not 0 <= options["sleep_ms"] <= 10000
            or not 1 <= options["size_page"] <= 512
        ):
            raise CommandError("Invalid statement budget or pacing.")
        if options["cohort_id"] and not options["task_id"]:
            raise CommandError("--cohort-id requires --task-id.")
        try:
            cutover = (
                parse_time(options["schema_cutover"])
                if options["schema_cutover"]
                else None
            )
            self.audit(options, cutover)
        except CommandError:
            raise
        except StatementLimit:
            raise CommandError(
                "Incomplete audit: ClickHouse statement limit reached. Narrow the task/cohort scope."
            ) from None
        except Exception:  # noqa: BLE001 - last CLI boundary; redact even unexpected driver failures
            # A database/driver exception can contain fully interpolated SQL.
            # Even --traceback must not disclose the underlying exception.
            raise CommandError(
                "Incomplete audit: inventory or bounded read failed; no full-scope conclusion."
            ) from None

    def audit(self, options, cutover):
        project = options["project_id"]
        reads = Reads(options["max_statements"], options["sleep_ms"])

        def emit(kind, **data):
            self.stdout.write(
                json.dumps(
                    {"kind": kind, "project_id": str(project), **data}, allow_nan=False
                )
            )

        def key_label(key):
            return digest(key) if options["hash_keys"] else key

        clock, profile = preflight(reads)
        profile["size_page"] = options["size_page"]
        emit("preflight", **profile)
        subjects, problems = inventory(
            project, options["task_id"], options["cohort_id"], clock
        )
        tallies: Counter[str] = Counter()
        for task_id, cohort_id, failure in problems:
            emit("result", task_id=task_id, cohort_id=cohort_id, verdicts=[failure])
            tallies[failure] += 1
        for subject in subjects:
            roles = span_roles(subject.policy)
            emit(
                "inventory",
                **subject.ids,
                evaluators=subject.evaluators,
                pending=subject.pending,
                policy_version=subject.version,
                run_type=subject.task.run_type,
                status=subject.task.status,
                complete=subject.cohort.complete if subject.cohort else None,
                frozen_at=subject.cohort.frozen_at.isoformat()
                if subject.cohort and subject.policy["mode"] == "closed"
                else None,
                persisted_decided_units=getattr(subject.cohort, "audit_decided", None),
                persisted_selected_units=getattr(
                    subject.cohort, "audit_selected", None
                ),
                mode=subject.policy["mode"],
                row_type=subject.task.row_type,
                unit=subject.policy["sampling_unit"],
                keys=[
                    {
                        "key": key_label(k),
                        "special_characters": not k.isascii()
                        or any(c in k for c in "<>&"),
                        "roles": sorted(v),
                        "class": "FORCED_OVERFLOW"
                        if k.startswith(_OVERFLOW_KEY_PREFIXES)
                        else "POSSIBLE_OVERFLOW",
                    }
                    for k, v in sorted(roles.items())
                ],
            )
        try:
            residency = scan_residency(
                reads, subjects, profile, cutover, emit, key_label
            )
        except StatementLimit:
            # The partial residency inventory cannot certify any of these runs.
            residency = defaultdict(lambda: {"NEEDS_NARROWER_RUN"})
        forecasts = {"closed": 0.0, "live": 0.0}
        candidates = []
        for i, subject in enumerate(subjects):
            flags = residency[i]
            spend = None
            try:
                roles = span_roles(subject.policy)
                evidence = bool(flags)
                flags.discard("_OVERFLOW_ROWS")
                frozen = (
                    subject.cohort is not None and subject.policy["mode"] == "closed"
                )
                if roles and (evidence or frozen or any("." in key for key in roles)):
                    spend = compare(reads, subject, flags, profile, emit)
                else:
                    flags.add("UNAFFECTED")
                    spend = 0.0
            except SamplingValueTooLarge:
                flags.add("WOULD_FAIL_OVERSIZED")
            except SamplingPreviewTooLarge:
                flags.add("WOULD_EXCEED_STRATA")
            except SamplingStatementTooLarge:
                flags.add("SQL_TOO_LARGE")
            except (SamplingReadCeilingExceeded, SamplingReadPressure, StatementLimit):
                flags.add("NEEDS_NARROWER_RUN")
            except (EvalTaskSelectionRejected, ValueError):
                flags.add("POLICY_OR_FILTER_REJECTED")
            except EvalTaskReadBudgetExceeded:
                flags.add("NEEDS_NARROWER_RUN")
            marked = subject.policy.get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1
            if not marked and spend is not None:
                forecasts[subject.policy["mode"]] += spend
                if flags.intersection({"IDENTITY_CHANGES", "POPULATION_CHANGES"}):
                    candidates.append(subject.ids)
            emit(
                "result",
                **subject.ids,
                verdicts=sorted(flags),
                already_marked=marked,
                expected_evaluations_delta=spend,
                basis="daily" if subject.policy["mode"] == "live" else "one_off",
            )
            tallies.update(flags)
        complete = not bool(
            set(tallies)
            & {
                "INVALID_POLICY",
                "POLICY_OR_FILTER_REJECTED",
                "PROJECT_CONTEXT_MISMATCH",
                "NEEDS_NARROWER_RUN",
                "PIN_CHANGED",
                "PIN_INCOMPLETE",
                "PROOF_BOUND_EXCEEDED",
                "SQL_TOO_LARGE",
                "WOULD_FAIL_OVERSIZED",
                "WOULD_EXCEED_STRATA",
            }
        )
        emit(
            "summary",
            subjects=len(subjects) + len(problems),
            verdict_counts=dict(tallies),
            complete=complete,
            statements=reads.used,
            measured_live_evaluations_delta_per_day=forecasts["live"],
            measured_closed_resave_evaluations_delta=forecasts["closed"],
            adoption_candidates=candidates,
            note="Same-seed comparison; an actual policy re-save can redraw the sample. Totals exclude already marked policies and unmeasured comparisons.",
        )
        if not complete:
            raise CommandError(
                "Incomplete audit: review the typed verdicts before using the totals."
            )
