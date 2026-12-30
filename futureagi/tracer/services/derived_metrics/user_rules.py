"""B20: exact, bounded user reductions of pinned committed conversation fields.

No routes, user/window persistence, raw-span reads, or rollout enablement live here.
The application adapter reads the pinned manifest's current rows. Its caller must
hold ``pinned_read`` and read admission through assembly and supply the lifecycle
guard and authoritative retention boundary. B21 owns those request/surface lifetimes.

R2 deliberately trades repeated source scans for bounded live state. Neither this
implementation nor a SMALL development run qualifies M13's 10M/complete-request
gates.
"""

from __future__ import annotations

import math
import struct
import time
from bisect import bisect_right
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from hashlib import blake2b
from typing import Any
from uuid import UUID

from tracer.services.derived_metrics.storage import FIELD_VALUES

MAX_COUNT = (1 << 64) - 1
MAX_COEFFICIENT = ((1 << 53) - 1) << 2045
RULES = frozenset({"any", "every", "average", "total"})
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SNAP_US = 900_000_000
# Hard maxima, not expected hash occupancy. Tests may use smaller caps.
MAX_ROWS = 65_536
MAX_STATES = 32_768
MAX_KEY_BYTES = 1024
MAX_LIVE_KEY_BYTES = 16 * 1024 * 1024
MAX_DESCRIPTORS = 256


class UserRulesUnavailable(RuntimeError):
    """A complete result could not be proven; never expose tentative values."""


def _rule(rule):
    if rule not in RULES:
        raise ValueError("unsupported user rule")
    return rule


def _count(value):
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise UserRulesUnavailable("corrupt_state")
    return value


def _add_count(left, right=1):
    result = _count(left) + _count(right)
    if result > MAX_COUNT:
        raise UserRulesUnavailable("count_limit")
    return result


def coefficient(value: float) -> int:
    """Exact binary64 coefficient on the 2**-1074 lattice; no float sum."""
    if type(value) not in (int, float) or not math.isfinite(value):
        raise UserRulesUnavailable("corrupt_state")
    bits: int = struct.unpack(">Q", struct.pack(">d", value))[0]
    exponent = (bits >> 52) & 2047
    fraction = bits & ((1 << 52) - 1)
    magnitude = fraction if exponent == 0 else ((1 << 52) | fraction) << (exponent - 1)
    return -magnitude if bits >> 63 else magnitude


def _rounded(numerator, denominator):
    if type(numerator) is not int or type(denominator) is not int or denominator <= 0:
        raise UserRulesUnavailable("corrupt_state")
    try:
        value = float(Fraction(numerator, denominator))
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


@dataclass(slots=True)
class ExactSum:
    count: int = 0
    total: int = 0

    def validate(self):
        _count(self.count)
        if (
            type(self.total) is not int
            or abs(self.total) > self.count * MAX_COEFFICIENT
        ):
            raise UserRulesUnavailable("corrupt_state")

    def add(self, value):
        # Internal values are already normalized: corruption is NOT missing.
        self.validate()
        count = _add_count(self.count)
        total = self.total + coefficient(value)
        self.count, self.total = count, total

    def merge(self, other):
        self.validate()
        other.validate()
        count = _add_count(self.count, other.count)
        self.count, self.total = count, self.total + other.total

    def value(self, *, average):
        self.validate()
        if not self.count:
            return None
        result = _rounded(self.total, (self.count if average else 1) << 1074)
        if average and result is None:
            raise UserRulesUnavailable("corrupt_state")
        return result

    def leave_one_out(self, value):
        """Full mean minus mean without one *eligible finalized* user."""
        self.validate()
        target = coefficient(value)
        if self.count <= 1:
            return None
        return _rounded(
            self.count * target - self.total,
            (self.count * (self.count - 1)) << 1074,
        )


@dataclass(frozen=True, slots=True)
class UserValue:
    value: bool | float | None
    state: str
    conversations: int
    with_value: int
    missing: int
    sampled: int


@dataclass(slots=True)
class RuleState:
    rule: str
    conversations: int = 0
    with_value: int = 0
    decisive: int = 0
    sampled: int = 0
    numeric: ExactSum = field(default_factory=ExactSum)

    def validate(self):
        _rule(self.rule)
        for count in (self.conversations, self.with_value, self.decisive, self.sampled):
            _count(count)
        if not (
            self.decisive <= self.with_value <= self.conversations
            and self.sampled <= self.conversations
        ):
            raise UserRulesUnavailable("corrupt_state")
        self.numeric.validate()
        expected = self.with_value if self.rule in {"average", "total"} else 0
        if self.numeric.count != expected:
            raise UserRulesUnavailable("corrupt_state")

    def add(self, value, *, probability=1.0, invalid_probability=False):
        self.validate()
        conversations = _add_count(self.conversations)
        bad = invalid_probability or not (
            type(probability) in (int, float)
            and math.isfinite(probability)
            and probability == 1
        )
        observed = False
        if self.rule in {"any", "every"}:
            observed = type(value) in (bool, int) and value in (0, 1)
        elif type(value) in (int, float):
            try:
                observed = math.isfinite(value)
            except OverflowError:
                observed = False
        if observed:
            if self.rule in {"average", "total"}:
                self.numeric.add(value)
            else:
                decisive = bool(value) if self.rule == "any" else not bool(value)
                self.decisive = _add_count(self.decisive, int(decisive))
            self.with_value = _add_count(self.with_value)
        self.conversations = conversations
        self.sampled = _add_count(self.sampled, int(bad))

    def merge(self, other):
        self.validate()
        other.validate()
        if self.rule != other.rule:
            raise UserRulesUnavailable("corrupt_state")
        counts = tuple(
            _add_count(getattr(self, name), getattr(other, name))
            for name in ("conversations", "with_value", "decisive", "sampled")
        )
        self.numeric.merge(other.numeric)
        self.conversations, self.with_value, self.decisive, self.sampled = counts

    def finish(self):
        self.validate()
        value = None
        state = "no_observed_value"
        if self.conversations:
            if self.rule in {"any", "every"}:
                if self.decisive:
                    value = self.rule == "any"
                elif self.with_value == self.conversations:
                    value = self.rule == "every"
                else:
                    state = "incomplete_inputs"
            else:
                value = self.numeric.value(average=self.rule == "average")
                if value is None and self.with_value:
                    state = "non_finite_result"
        return UserValue(
            value,
            "value" if value is not None else state,
            self.conversations,
            self.with_value,
            self.conversations - self.with_value,
            self.sampled,
        )


def _micros(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("user windows require timezone-aware datetimes")
    delta = value.astimezone(UTC) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


@dataclass(frozen=True, slots=True)
class Window:
    """UTC half-open, outward snapped range returned to the consumer."""

    start: datetime
    end: datetime

    def __post_init__(self):
        start, end = _micros(self.start), _micros(self.end)
        if start >= end or start % SNAP_US or end % SNAP_US:
            raise ValueError("user windows must be increasing and 15-minute aligned")
        object.__setattr__(self, "start", self.start.astimezone(UTC))
        object.__setattr__(self, "end", self.end.astimezone(UTC))

    @classmethod
    def snap(cls, start, end):
        lo, hi = _micros(start), _micros(end)
        if hi <= lo:
            raise ValueError("user windows must be increasing")
        return cls(
            EPOCH + timedelta(microseconds=(lo // SNAP_US) * SNAP_US),
            EPOCH + timedelta(microseconds=-(-hi // SNAP_US) * SNAP_US),
        )

    def previous(self):
        return Window(self.start - (self.end - self.start), self.start)


@dataclass(frozen=True, slots=True)
class PointValue:
    window: Window
    point_status: str
    value: float | None
    count_value: int | None
    counted_users: int
    eligible_users: int
    no_value_users: int
    conversations_without_user: int
    sampled_conversations: int
    non_finite_users: int


@dataclass(slots=True)
class _PointState:
    counted: int = 0
    eligible: int = 0
    missing: int = 0
    unassigned: int = 0
    sampled: int = 0
    non_finite: int = 0
    numeric: ExactSum = field(default_factory=ExactSum)

    def user(self, result):
        if result.value is None:
            self.missing = _add_count(self.missing)
            self.non_finite = _add_count(
                self.non_finite, int(result.state == "non_finite_result")
            )
        else:
            self.eligible = _add_count(self.eligible)
            # Numeric rules count every eligible user, including observed zero.
            self.counted = _add_count(self.counted, int(result.value is not False))
            self.numeric.add(float(result.value))

    def merge(self, other):
        for name in (
            "counted",
            "eligible",
            "missing",
            "unassigned",
            "sampled",
            "non_finite",
        ):
            setattr(self, name, _add_count(getattr(self, name), getattr(other, name)))
        self.numeric.merge(other.numeric)

    def finish(self, window):
        status = (
            "sampled_inputs_not_supported"
            if self.sampled
            else "value"
            if self.eligible
            else "no_value"
        )
        return PointValue(
            window,
            status,
            self.numeric.value(average=True) if status == "value" else None,
            self.counted if status == "value" else None,
            self.counted,
            self.eligible,
            self.missing,
            self.unassigned,
            self.sampled,
            self.non_finite,
        )


@dataclass(frozen=True, slots=True)
class Limits:
    rows: int = MAX_ROWS
    states: int = MAX_STATES
    key_bytes: int = MAX_LIVE_KEY_BYTES
    seconds: float = 15.0

    def __post_init__(self):
        for name, maximum in (
            ("rows", MAX_ROWS),
            ("states", MAX_STATES),
            ("key_bytes", MAX_LIVE_KEY_BYTES),
        ):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError("invalid user reduction limit")
        if not math.isfinite(self.seconds) or not 0 < self.seconds <= 15:
            raise ValueError("invalid user reduction deadline")


@dataclass(frozen=True, slots=True)
class _Range:
    """Hash routing only. Equality is always the complete byte-string identity."""

    depth: int = 0
    bucket: int = 0
    lower: bytes | None = None
    upper: bytes | None = None
    single: bytes | None = None

    @property
    def mask(self):
        return (MAX_COUNT << (64 - self.depth)) & MAX_COUNT if self.depth else 0

    def contains(self, key, hash_value):
        return (
            hash_value & self.mask == self.bucket
            and (self.single is None or key == self.single)
            and (self.lower is None or key > self.lower)
            and (self.upper is None or key < self.upper)
        )

    def split(self, pivot):
        if self.single is not None:
            raise UserRulesUnavailable("resource_limit")
        if self.depth < 64:
            return (
                replace(self, depth=self.depth + 1),
                replace(
                    self,
                    depth=self.depth + 1,
                    bucket=self.bucket | (1 << (63 - self.depth)),
                ),
            )
        if pivot is None or not self.contains(pivot, self.bucket):
            raise UserRulesUnavailable("resource_limit")
        return (
            replace(self, upper=pivot),
            replace(self, single=pivot, lower=None, upper=None),
            replace(self, lower=pivot),
        )


def _push(stack, children):
    if len(stack) + len(children) > MAX_DESCRIPTORS:
        raise UserRulesUnavailable("resource_limit")
    stack.extend(reversed(children))


@dataclass(slots=True, repr=False)
class Conversation:
    unit: bytes
    generation: int
    version: int
    user: bytes
    user_hash: int
    start_us: int
    status: bytes
    boolean: int | None
    number: float | None
    probability: float | None
    invalid_probability: int
    deleted: int
    settled: int
    workspace: UUID

    @classmethod
    def of(cls, row: dict[str, Any]) -> Conversation:
        """A committed ``metric_field_values`` row, checked before it is kept."""
        user = row["user_id"].encode("utf-8", "surrogatepass")
        conversation = cls(
            unit=row["unit_id"].encode("utf-8", "surrogatepass"),
            generation=row["generation"],
            version=row["_version"],
            user=user,
            user_hash=int.from_bytes(blake2b(user, digest_size=8).digest()),
            start_us=_micros(row["unit_start"]),
            status=row["status"].encode("utf-8", "surrogatepass"),
            boolean=row["value_bool"],
            number=row["value_number"],
            probability=row["sample_probability"],
            invalid_probability=row["invalid_probability"],
            deleted=row["row_deleted"],
            settled=int(row["settled_at"] is not None),
            workspace=row["workspace_id"],
        )
        conversation.validate()
        return conversation

    def validate(self):
        if (
            type(self.unit) is not bytes
            or type(self.user) is not bytes
            or type(self.status) is not bytes
            or len(self.unit) > MAX_KEY_BYTES
            or len(self.user) > MAX_KEY_BYTES
            or len(self.status) > 64
        ):
            raise UserRulesUnavailable("identity_or_payload_limit")
        for count in (self.generation, self.version, self.user_hash):
            _count(count)
        if self.deleted not in (0, 1) or self.settled not in (0, 1):
            raise UserRulesUnavailable("corrupt_source")


# Logical columns one conversation needs; the inputs and the parts stay behind.
_COLUMNS = (
    "unit_id",
    "generation",
    "_version",
    "user_id",
    "unit_start",
    "status",
    "value_bool",
    "value_number",
    "sample_probability",
    "invalid_probability",
    "row_deleted",
    "settled_at",
    "workspace_id",
)


class CommittedSource:
    """The current conversations of one pinned definition, in bounded pages.

    Each page is complete: the newest revision of a conversation is chosen before
    the page is cut, and workspace, user, time, status and tombstones are checked
    by ``reduce_users`` afterwards. ``guard`` must raise when the caller's pin or
    admission is unusable, also after the final page.
    """

    def __init__(
        self, pages: Callable[[], Iterator[list]], *, workspace_id, guard, limits
    ):
        if not callable(guard) or not callable(pages):
            raise ValueError("user rules require a guarded paged read")
        self.pages = pages
        self.workspace = UUID(str(workspace_id))
        self.guard = guard
        self.limits = limits

    def rows(self, check) -> Iterator[Conversation]:
        self.guard()
        check()
        for page in self.pages():
            check()
            for row in page:
                yield Conversation.of(row)
            self.guard()
            check()


def source_for_manifest(
    store, manifest, *, scope, field_id, field_version, guard, limits=Limits()
) -> CommittedSource:
    """Application adapter; invoke only inside B07 pinned_read + read admission.

    Scope is the permission-checked Scope, version is the pin's active definition,
    and guard rechecks that same pin. No raw attempt list/overlay is accepted.
    This does not authorize an API read or replace workspace permissions.
    """
    from tracer.services.derived_metrics.bounded_reads import (
        READ_PAGE_ROWS,
        committed_pages,
    )
    from tracer.services.derived_metrics.feature_flag import metrics_enabled

    if not metrics_enabled():
        raise UserRulesUnavailable("metrics_disabled")
    if (
        manifest is None
        or type(field_version) is not int
        or not 1 <= field_version < 1 << 32
    ):
        raise ValueError("a pinned definition and manifest are required")
    guard()

    def pages():
        return committed_pages(
            store,
            FIELD_VALUES,
            manifest,
            org_id=scope.organization,
            project_id=scope.project,
            key_in={
                "field_id": (UUID(str(field_id)),),
                "field_version": (field_version,),
                "level": ("conversation",),
            },
            columns=_COLUMNS,
            page_rows=min(limits.rows, READ_PAGE_ROWS),
        )

    return CommittedSource(
        pages, workspace_id=scope.workspace, guard=guard, limits=limits
    )


def reduce_users(source, rule, windows, *, retained_from, consumer=None):
    """Reduce one scalar window OR 1..90 disjoint ordered trend intervals.

    No O(users) output is returned. An optional transactional bounded consumer
    receives (point_index, full_user_bytes, UserValue) only after a partition is
    complete; it must buffer only its top-k/page and discard ALL output if this
    function raises. Sampling is window-global even for that consumer.

    KPI and previous use independent calls under the SAME caller-held pin. Trend
    points share a scan, not one read per point; user/day values are never summed
    into the KPI. B21 must include all calls and assembly in its request deadline.
    """
    _rule(rule)
    if not isinstance(windows, Sequence) or not 1 <= len(windows) <= 90:
        raise ValueError("expected 1..90 user windows")
    windows = tuple(windows)
    ends: list[int]
    starts, ends = [], []
    for window in windows:
        if not isinstance(window, Window):
            raise ValueError("expected snapped user windows")
        lo, hi = _micros(window.start), _micros(window.end)
        if ends and lo < ends[-1]:
            raise ValueError("trend windows must be ordered and disjoint")
        starts.append(lo)
        ends.append(hi)
    # There is no unlimited/zero fallback. B07 supplies the real boundary.
    if _micros(retained_from) > starts[0]:
        raise UserRulesUnavailable("retention_expired")
    deadline = time.monotonic() + source.limits.seconds

    source.guard()

    def check():
        # Durable pin checks belong at bounded page/partition boundaries, not
        # once per row (the real guard may perform an ORM query).
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UserRulesUnavailable("deadline")
        return remaining

    totals = [_PointState() for _ in windows]
    partitions = [_Range()]
    while partitions:
        source.guard()
        check()
        partition = partitions.pop()
        states: dict[tuple[int, bytes], tuple[int, RuleState]]
        states, key_bytes = {}, 0
        tentative = [_PointState() for _ in windows]
        unassigned_hash = None
        # A full source pass also proves which hash ranges are empty. Track two
        # scalars across ALL eligible rows, including siblings and unassigned
        # users; a prefix cannot prove absence. Prune only after clean EOF.
        minimum_hash, maximum_hash = MAX_COUNT, -1
        rows = source.rows(check)
        try:
            for row in rows:
                if (
                    row.workspace != source.workspace
                    or row.deleted
                    or row.status == b"open"
                    or not row.settled
                ):
                    continue
                point = bisect_right(starts, row.start_us) - 1
                if point < 0 or row.start_us >= ends[point]:
                    continue
                minimum_hash = min(minimum_hash, row.user_hash)
                maximum_hash = max(maximum_hash, row.user_hash)
                if not partition.contains(row.user, row.user_hash):
                    continue
                summary = tentative[point]
                bad = (
                    row.invalid_probability
                    or row.probability is None
                    or not math.isfinite(row.probability)
                    or row.probability != 1
                )
                if not row.user:
                    unassigned_hash = row.user_hash
                    summary.sampled = _add_count(summary.sampled, int(bool(bad)))
                    summary.unassigned = _add_count(summary.unassigned)
                    continue
                key = (point, row.user)
                while key not in states and (
                    len(states) >= source.limits.states
                    or key_bytes + len(row.user) > source.limits.key_bytes
                ):
                    children = partition.split(row.user)
                    # Continue one child on the CURRENT source stream. Its
                    # retained states contain all of that child's prefix; only
                    # disjoint siblings need a fresh scan. No tentative output
                    # has escaped, and live state never exceeds the parent cap.
                    partition, *siblings = children
                    _push(partitions, siblings)
                    for old_key in tuple(states):
                        user_hash, _ = states[old_key]
                        if not partition.contains(old_key[1], user_hash):
                            key_bytes -= len(old_key[1])
                            del states[old_key]
                    if unassigned_hash is not None and not partition.contains(
                        b"", unassigned_hash
                    ):
                        tentative = [_PointState() for _ in windows]
                        unassigned_hash = None
                    if not partition.contains(row.user, row.user_hash):
                        break
                if not partition.contains(row.user, row.user_hash):
                    continue
                if key not in states:
                    key_bytes += len(row.user)
                    states[key] = (row.user_hash, RuleState(rule))
                value = row.boolean if rule in {"any", "every"} else row.number
                states[key][1].add(
                    value if row.status == b"ok" else None,
                    probability=row.probability,
                    invalid_probability=row.invalid_probability,
                )
        finally:
            rows.close()
        source.guard()
        check()
        partitions[:] = [
            pending
            for pending in partitions
            if pending.bucket <= maximum_hash
            and (pending.bucket | (MAX_COUNT ^ pending.mask)) >= minimum_hash
        ]
        for (point, user), (_, state) in states.items():
            result = state.finish()
            tentative[point].sampled = _add_count(
                tentative[point].sampled, result.sampled
            )
            tentative[point].user(result)
            if consumer is not None:
                consumer(point, user, result)
        for total, partial in zip(totals, tentative, strict=True):
            total.merge(partial)
        states.clear()
    source.guard()
    check()
    return tuple(
        total.finish(window) for total, window in zip(totals, windows, strict=True)
    )
