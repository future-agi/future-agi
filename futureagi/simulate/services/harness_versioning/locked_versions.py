"""Lock an environment's default versions, with train and test splits.

A locked version names a pair of immutable versions, so locking freezes nothing new: it
records the pair and gives each scorable scenario its split. A scenario keeps the split it
got at the first lock that included it, so a growing suite never moves a test task into
train. Each lock records its roster, the scenarios it covers with their splits, since
which tasks can run follows the default bundle, which a lock doesn't freeze.

An environment started from a ready one is not split for itself: a scenario of the ready
release takes that release's own split (`ready_splits`), the same for every organization,
and one the customer added takes train. Its lock records the ready release and whether its
scores are comparable with every other lock of it.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

import structlog
from django.db import transaction
from django.db.models import F, QuerySet
from django.utils import timezone

from simulate.models.harness_release import HarnessReleaseLock, HarnessSuiteRelease
from simulate.models.harness_versioning import (
    HarnessEnvironmentVersion,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HarnessTaskSplit,
    HarnessTaskSplitChoice,
    HashKind,
    TaskSplit,
)
from simulate.models.hosted_harness import HostedHarnessJob
from simulate.selectors.environment_documents import registration_key
from simulate.services.harness_releases import composition_of
from simulate.services.harness_tool_reach import blocked_tools
from simulate.services.harness_versioning.drafts import require_no_rebuild
from simulate.services.harness_versioning.pair_exclusions import (
    pair_excluded_keys,
    pair_exclusions,
    refuse_excluded_scenarios,
)
from simulate.services.harness_versioning.ready_splits import (
    ready_root,
    release_splits,
)
from simulate.services.harness_versioning.versions import (
    DefaultPair,
    _conflict,
    actors_enabled,
    default_pair,
    lock_environment,
    pair_default_since,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    ResolvedPins,
    grades_nothing,
    has_sub_goal_catalogue,
    resolve_run_pins,
    sub_goal_catalogue,
)
from tfc.constants.levels import Level
from tfc.permissions.utils import get_effective_workspace_level

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

    from accounts.models.user import User

logger = structlog.get_logger(__name__)

# A test split this small can't tell a better agent from luck.
MIN_TEST_TASKS = 4

# How many unlocked ones a versions read lists. Locked ones are always listed.
UNLOCKED_HISTORY = 20


@dataclass(frozen=True)
class Task:
    """One scorable scenario of a suite version."""

    scenario_id: UUID
    key: str
    category: str


@dataclass(frozen=True)
class SplitPlan:
    """The splits a lock gives: ``splits`` holds every runnable task's, its roster;
    ``assign`` only those of scenarios that have none yet."""

    train: int
    test: int
    test_target: int
    assign: Mapping[UUID, str]
    splits: Mapping[UUID, str]


# The test split never takes more than this share of the runnable tasks.
MAX_TEST_SHARE = 0.3


def target_test_size(size: int) -> int:
    """How many tasks the test split aims for: 30% of a small suite, 20% of a large
    one. New test seats never take the split past 30%, but retained test tasks never
    move, so a suite that shrinks can keep more than 30% in test."""
    return min(math.ceil(MAX_TEST_SHARE * size), max(60, math.ceil(0.2 * size)))


def _order(seed: str, value: str) -> str:
    return sha256(f"{seed}:{value}".encode()).hexdigest()


_VARIATION_TOKEN = re.compile(
    r"^(?P<parent>.+?)(?:[-_]var[0-9]+(?:[-_][0-9]+)?|[-_]fix[0-9a-f]{8}[-_]v[0-9]+)$"
)


def _category(use_case: Any) -> str:
    return str(use_case or "").strip().casefold()


def _inherited_variation_split(
    key: str,
    splits_by_key: Mapping[str, str],
) -> str | None:
    """Return an ancestor scenario's split for a promoted variation key, if any."""
    token = registration_key(key)
    while token:
        match = _VARIATION_TOKEN.fullmatch(token)
        if match is None:
            return None
        parent = match.group("parent")
        if parent in splits_by_key:
            return splits_by_key[parent]
        token = parent
    return None


def default_run_pins(job: HostedHarnessJob) -> ResolvedPins | None:
    """The pins the default run would use, as default_bundle_key reads them, or the
    reason the pair can't be locked: a run resolves its pins whatever the actors
    flag, so a pair the run refuses has no task that could run. The agent's credential
    blob is never read, nor, while actors are off, the version rows' documents."""
    try:
        return resolve_run_pins(job, credential_blob=False, documents=actors_enabled())
    except HostedHarnessError as refused:
        raise HostedHarnessError(
            "lock_not_ready",
            f"{refused.message.rstrip('.')}, so they can't be locked.",
            status_code=409,
        ) from refused


def _alignment_unscorable(job: HostedHarnessJob) -> frozenset[str]:
    composition = composition_of(job) or {}
    return frozenset(
        registration_key(str(one["scenario_key"]))
        for one in (composition.get("alignment") or {}).get("unscorable") or []
        if one.get("scenario_key")
    )


def production_bound(
    job: HostedHarnessJob, pins: ResolvedPins | None
) -> frozenset[str]:
    """The keys of the tasks the default run would refuse: those that need a tool the
    default run's contract says reaches production, and on an environment started from
    a prebuilt one those its agent's binding leaves unscorable, which its run refuses
    whatever the actors flag. The contract is the one the default run's sealed bundle
    carries, so it can depend on the agent the bundle binds. It is read only while
    actors are on: off, no tool reaches production, and the read stays off the
    contract and the suite documents. ``pins`` are the default run's, from
    default_run_pins."""
    unscorable = _alignment_unscorable(job)
    if not actors_enabled():
        return unscorable
    return unscorable | frozenset(
        registration_key(scenario["key"])
        for entry in blocked_tools(job, pins)
        for scenario in entry["scenarios"]
    )


def unservable(job: HostedHarnessJob, pair: Any) -> frozenset[str]:
    """The keys of the pair's scenarios a trainer's sandbox will not serve, as the build's
    sealed bundle lists them (kept as written without a reference that ran, not proved, or
    needing a tool a trainer can't drive). A lock splits only what can be played: an
    unserved train task can't be opened, and an unserved test task is never graded, so it
    would hold every held-out score under its coverage floor. Empty when the bundle lists
    none or says nothing, so such a pair locks as before."""
    from simulate.services import rl_built

    return frozenset(
        registration_key(key)
        for key in rl_built.pair_unserved(job, pair.environment, pair.suite)
    )


def pair_excluded(
    job: HostedHarnessJob, pair: Any, pins: ResolvedPins | None = None
) -> frozenset[str]:
    """The normalized keys of scenarios excluded by the pair's sealed exclusions record."""
    return pair_excluded_keys(
        job,
        environment_version=pair.environment,
        suite_version=pair.suite,
        pins=pins,
    )


def scorable_tasks(
    suite_version_id: UUID,
    *,
    environment_version_id: UUID,
    blocked: Collection[str] = frozenset(),
) -> list[Task]:
    """The suite version's scenarios a run pinned to both versions can score, less the
    ones a run can't play: ``blocked`` holds their keys as the suite documents give
    them. Both versions are immutable, so neither is this. Only the keys read leave
    the database."""
    raw_sub_goals = (
        HarnessEnvironmentVersion._base_manager.filter(id=environment_version_id)
        .values_list("documents__sub_goals", flat=True)
        .first()
    )
    catalogue = sub_goal_catalogue(raw_sub_goals)
    has_catalogue = has_sub_goal_catalogue(raw_sub_goals)
    members = list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=suite_version_id
        ).values_list(
            "scenario_id",
            "scenario_key",
            "content__name",
            "content__use_case",
            "content__sub_goals",
        )
    )
    excluded = _blocked_members(
        [(scenario_id, key, name) for scenario_id, key, name, _, _ in members], blocked
    )
    return [
        Task(scenario_id, key, _category(use_case))
        for scenario_id, key, _, use_case, sub_goals in members
        if not grades_nothing(sub_goals, catalogue, has_catalogue=has_catalogue)
        and scenario_id not in excluded
    ]


def _blocked_members(
    members: Iterable[tuple[UUID, str, object]], blocked: Collection[str]
) -> set[UUID]:
    """The scenario ids of the members whose document key is ``blocked``. A document
    keys a scenario by its own key, else by its name, and a backfilled member keeps
    its row's key, so a member pairs by its key first, then by its name, as the
    backfill paired them."""
    members = list(members)
    keys = {registration_key(key) for _, key, _ in members}
    excluded: set[UUID] = set()
    for scenario_id, key, name in members:
        by_key = registration_key(key)
        by_name = registration_key(name)
        if (by_key and by_key in blocked) or (
            by_name and by_name in blocked and by_name not in keys
        ):
            excluded.add(scenario_id)
    return excluded


def _seats(
    sizes: Mapping[str, int],
    kept_test: Mapping[str, int],
    room: Mapping[str, int],
    target: int,
    seed: str,
) -> dict[str, int]:
    """New test seats for each category: the seats ``target`` leaves after the test
    tasks the categories already have.

    A category with no test task yet gets a seat first, larger ones first, and the
    pooled single-task group last, even when the target is already met, while the
    split stays within ``MAX_TEST_SHARE`` of the tasks. Retained test tasks may
    already exceed that share; new seats never add to it past the share. Then each
    seat goes to the category furthest below its share of the target, counting the
    test tasks it already has. ``room`` caps a category, so it keeps a train task.
    """
    total = sum(sizes.values())
    kept = sum(kept_test.values())
    share = {name: target * size / total for name, size in sizes.items()}
    seats = dict.fromkeys(sizes, 0)
    uncovered = sorted(
        (name for name in sizes if not kept_test[name] and room[name] > 0),
        key=lambda name: (name == "", -sizes[name], _order(seed, name)),
    )
    for name in uncovered[: max(0, math.ceil(MAX_TEST_SHARE * total) - kept)]:
        seats[name] = 1
    budget = target - kept - sum(seats.values())
    while budget > 0:
        open_ = [name for name in sizes if seats[name] < room[name]]
        if not open_:
            break
        best = min(
            open_,
            key=lambda name: (
                kept_test[name] + seats[name] - share[name],
                _order(seed, name),
            ),
        )
        seats[best] += 1
        budget -= 1
    return seats


def plan_splits(
    tasks: Iterable[Task],
    assigned: Mapping[UUID, str],
    seed: str,
) -> SplitPlan:
    """The split of every task: the one it already has, or a new one.

    The test split aims for the suite's target. Test tasks it already has count
    towards it, so new tasks take only the seats left, and no task ever moves. New
    tasks take their category's seats in a stable hash order of ``seed`` and the key.
    Nobody picks them. A category with one task, or with none named, shares one group
    with the others like it. N counts runnable tasks only; unrunnable tasks get no
    split.
    """
    tasks = list(tasks)
    assigned_by_key = {
        registration_key(task.key): assigned[task.scenario_id]
        for task in tasks
        if task.scenario_id in assigned and registration_key(task.key)
    }
    inherited: dict[UUID, str] = {}
    for task in tasks:
        if task.scenario_id in assigned:
            continue
        parent_split = _inherited_variation_split(task.key, assigned_by_key)
        if parent_split is not None:
            inherited[task.scenario_id] = parent_split
    effective = {**assigned, **inherited}
    named: dict[str, int] = defaultdict(int)
    for task in tasks:
        named[task.category] += 1
    group = {name: name if name and count > 1 else "" for name, count in named.items()}
    by_group: dict[str, list[Task]] = defaultdict(list)
    for task in tasks:
        by_group[group[task.category]].append(task)
    target = target_test_size(len(tasks))
    kept_test: dict[str, int] = {}
    room: dict[str, int] = {}
    new: dict[str, list[Task]] = {}
    for name, members in by_group.items():
        kept = [
            effective[task.scenario_id]
            for task in members
            if task.scenario_id in effective
        ]
        new[name] = sorted(
            (task for task in members if task.scenario_id not in effective),
            key=lambda task: _order(seed, task.key),
        )
        kept_test[name] = kept.count(TaskSplit.TEST)
        # The category's only train tasks are new ones: keep one of them in train.
        room[name] = max(0, len(new[name]) - (TaskSplit.TRAIN not in kept))
    seats = _seats(
        {name: len(members) for name, members in by_group.items()},
        kept_test,
        room,
        target,
        seed,
    )
    assign: dict[UUID, str] = dict(inherited)
    for name, members in new.items():
        for index, task in enumerate(members):
            assign[task.scenario_id] = (
                TaskSplit.TEST if index < seats[name] else TaskSplit.TRAIN
            )
    splits = {
        task.scenario_id: assigned.get(task.scenario_id) or assign[task.scenario_id]
        for task in tasks
    }
    counts = list(splits.values())
    return SplitPlan(
        train=counts.count(TaskSplit.TRAIN),
        test=counts.count(TaskSplit.TEST),
        test_target=target,
        assign=assign,
        splits=splits,
    )


def _assigned(tasks: list[Task]) -> dict[UUID, str]:
    return dict(
        HarnessTaskSplit.no_workspace_objects.filter(
            scenario_id__in=[task.scenario_id for task in tasks]
        ).values_list("scenario_id", "split")
    )


def _chosen(tasks: list[Task], assigned: Mapping[UUID, str]) -> dict[UUID, str]:
    """The splits users picked for these tasks before a lock fixed them. A task that
    already has a fixed split ignores any choice."""
    return {
        scenario_id: split
        for scenario_id, split in HarnessTaskSplitChoice.no_workspace_objects.filter(
            scenario_id__in=[task.scenario_id for task in tasks]
        ).values_list("scenario_id", "split")
        if scenario_id not in assigned
    }


def plan_with_choices(tasks: list[Task], seed: str) -> SplitPlan:
    """``plan_splits`` with users' choices in place of the planned split. Moving one
    task moves only that task: every other task keeps the pick it had, and the lock
    fixes the chosen ones like the rest."""
    assigned = _assigned(tasks)
    chosen = _chosen(tasks, assigned)
    plan = plan_splits(tasks, assigned, seed)
    if not chosen:
        return plan
    splits = {**plan.splits, **chosen}
    counts = list(splits.values())
    return SplitPlan(
        train=counts.count(TaskSplit.TRAIN),
        test=counts.count(TaskSplit.TEST),
        test_target=plan.test_target,
        assign={**plan.assign, **chosen},
        splits=splits,
    )


class _PairNumbers(TypedDict):
    """A locked version's pair, by version number."""

    environment_number: int | None
    suite_number: int | None


def _with_pair_numbers(
    rows: QuerySet[HarnessLockedVersion],
) -> QuerySet[WithAnnotations[HarnessLockedVersion, _PairNumbers]]:
    """The rows with their pair's version numbers, for its labels. A version row
    carries large documents no lock read needs, so only the numbers are joined."""
    return rows.annotate(
        environment_number=F("environment_version__version_number"),
        suite_number=F("suite_version__version_number"),
    )


def _locked_version(
    environment_version_id: UUID, suite_version_id: UUID
) -> WithAnnotations[HarnessLockedVersion, _PairNumbers] | None:
    return _with_pair_numbers(
        HarnessLockedVersion.no_workspace_objects.filter(
            environment_version_id=environment_version_id,
            suite_version_id=suite_version_id,
            unlocked_at__isnull=True,
        )
    ).first()


@dataclass(frozen=True)
class SplitSelection:
    """The locked version a run of a split records, and the scenarios it runs."""

    locked_version: HarnessLockedVersion
    scenario_keys: list[str]


def select_split(
    environment: HostedHarnessJob,
    pins: ResolvedPins | None,
    split: str,
    scenario_keys: list[str] | None,
    *,
    locked_version: HarnessLockedVersion | None = None,
) -> SplitSelection:
    """What a run of ``pins`` and ``split`` runs: ``scenario_keys``, each of which must
    be in the split, or else every scenario of the split in suite order. Only a pair
    of versions that is locked now has splits to run. The split holds the lock's
    roster members of it, less the ones the run can't play now: which tools reach
    production follows the run's bundle, which the lock doesn't freeze. A split with
    none left to play is refused. A repeated request passes the ``locked_version`` its
    run recorded, which counts even once unlocked or relocked."""
    if split == TaskSplit.TRAIN:
        from simulate.services.public_benchmarks import assert_benchmark_rl_allowed

        assert_benchmark_rl_allowed(environment)

    environment_version = pins.environment_version if pins is not None else None
    suite_version = pins.suite_version if pins is not None else None
    if pins is None and composition_of(environment) is not None:
        # A run of an environment started from a prebuilt one has no pins: it plays
        # its current releases, whose versions are its default pair.
        current = default_pair(environment)
        if current is not None:
            environment_version, suite_version = current
    if (
        locked_version is None
        and environment_version is not None
        and suite_version is not None
    ):
        locked_version = _locked_version(environment_version.id, suite_version.id)
    if locked_version is None:
        from simulate.services.harness_versioning.read import _label, _message_label

        pair = "these versions"
        if environment_version is not None and suite_version is not None:
            environment_label = _label(environment_version.version_number)
            suite_label = _label(suite_version.version_number)
            pair = (
                f"environment {_message_label(environment_label)}, "
                f"scenarios {_message_label(suite_label)}"
            )
        raise HostedHarnessError(
            "split_needs_locked_version",
            f"Lock {pair} to run their train and test splits.",
            status_code=422,
        )
    splits = locked_version_members(locked_version.id)
    # Every member of the suite, not the split's only: a member pairs by its name only
    # when no member has that key, so the other split's keys must be seen.
    members = list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=locked_version.suite_version_id
        )
        .order_by("number")
        .values_list("scenario_id", "scenario_key", "content__name")
    )
    exclusions = pair_exclusions(
        environment,
        environment_version=environment_version,
        suite_version=suite_version,
        pins=pins,
    )
    if scenario_keys:
        refuse_excluded_scenarios(scenario_keys, exclusions)
    excluded_keys = frozenset(
        token for key in exclusions for token in (key, registration_key(key)) if token
    )
    blocked = _blocked_members(
        members, production_bound(environment, pins) | excluded_keys
    )
    keys = [
        key
        for scenario_id, key, _ in members
        if splits.get(scenario_id) == split and scenario_id not in blocked
    ]
    if not keys:
        raise HostedHarnessError(
            "split_empty",
            f"The {split} split of lock {locked_version.label} has no scenario this"
            " run can play.",
            status_code=422,
            details={"split": split},
        )
    if not scenario_keys:
        return SplitSelection(locked_version, keys)
    outside = [key for key in scenario_keys if key not in keys]
    if outside:
        raise HostedHarnessError(
            "split_scenario_outside",
            ", ".join(outside)
            + (" is" if len(outside) == 1 else " are")
            + f" not in the {split} split of lock {locked_version.label}.",
            status_code=422,
            details={"split": split, "scenario_keys": outside},
        )
    return SplitSelection(locked_version, list(scenario_keys))


@dataclass(frozen=True)
class LockedVersionSplits:
    """A locked version's roster: its members' splits, by scenario key."""

    id: UUID
    label: str
    # The suite version of its pair, whose members the splits key.
    suite_version_id: UUID
    splits: Mapping[str, str]

    @property
    def test_keys(self) -> frozenset[str]:
        return frozenset(
            key for key, split in self.splits.items() if split == TaskSplit.TEST
        )

    @property
    def train_keys(self) -> frozenset[str]:
        return frozenset(
            key for key, split in self.splits.items() if split == TaskSplit.TRAIN
        )


def run_locked_version(run: HostedHarnessJob) -> LockedVersionSplits | None:
    """The locked version ``run`` ran under, with its splits. A run of a split names its
    own, which wins even once unlocked or relocked: the Epoch must hold back the split
    that run used. Any other run takes its pair's locked version; None when the pair
    isn't locked, and an unlocked one doesn't count. An Epoch from the run holds back
    its test split: its check runs use the same pair. The launch reads it once and
    records it, so an unlock mid-Epoch changes nothing."""
    if run.locked_version_id is not None:
        return locked_version_splits(run.locked_version_id)
    if run.environment_version_id is None or run.suite_version_id is None:
        return None
    return pair_locked_version(run.environment_version_id, run.suite_version_id)


def earlier_test_keys(run: HostedHarnessJob) -> frozenset[str]:
    """The run's scenarios an earlier lock put in its test split. A scenario keeps the
    split it got at the first lock that included it, and a later lock tests it again,
    so on a run whose own pair isn't locked these still stay out of what an Epoch
    learns from."""
    if run.suite_version_id is None:
        return frozenset()
    return frozenset(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=run.suite_version_id,
            scenario_id__in=HarnessTaskSplit.no_workspace_objects.filter(
                split=TaskSplit.TEST
            ).values("scenario_id"),
        ).values_list("scenario_key", flat=True)
    )


def run_test_keys(
    run: HostedHarnessJob, locked_version: LockedVersionSplits | None
) -> frozenset[str]:
    """The run's scenarios an Epoch must never learn from: its locked version's test
    split, or off one, those an earlier lock tested."""
    if locked_version is not None:
        return locked_version.test_keys
    return earlier_test_keys(run)


def locked_version_splits(locked_version_id: UUID) -> LockedVersionSplits:
    """The locked version, with its splits."""
    return _splits(HarnessLockedVersion.no_workspace_objects.get(id=locked_version_id))


def pair_locked_version_id(
    environment_version_id: UUID, suite_version_id: UUID
) -> UUID | None:
    """The pair's live locked version ID, or None when the pair isn't locked."""
    return (
        HarnessLockedVersion.no_workspace_objects.filter(
            environment_version_id=environment_version_id,
            suite_version_id=suite_version_id,
            unlocked_at__isnull=True,
        )
        .values_list("id", flat=True)
        .first()
    )


def pair_locked_version(
    environment_version_id: UUID, suite_version_id: UUID
) -> LockedVersionSplits | None:
    """The pair's locked version, with its splits; None when the pair isn't locked,
    and an unlocked one doesn't count."""
    found = _locked_version(environment_version_id, suite_version_id)
    return _splits(found) if found is not None else None


def _splits(locked_version: HarnessLockedVersion) -> LockedVersionSplits:
    # The lock's roster, as it locked them: a later rule, an edit or a new default
    # never moves a scenario into or out of its test split.
    members = locked_version_members(locked_version.id)
    keys = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id=locked_version.suite_version_id, scenario_id__in=members
    ).values_list("scenario_id", "scenario_key")
    return LockedVersionSplits(
        id=locked_version.id,
        label=locked_version.label,
        suite_version_id=locked_version.suite_version_id,
        splits={key: members[scenario_id] for scenario_id, key in keys},
    )


def _ready_pair(job: HostedHarnessJob, pair: DefaultPair | None) -> DefaultPair:
    """``pair``, the job's default_pair, or the reason there is none to lock. An
    environment started from a prebuilt one lacks it only when its versions weren't
    indexed: the backfill command indexes them again."""
    if pair is not None:
        return pair
    raise HostedHarnessError(
        "lock_not_ready",
        "This environment's versions aren't ready to lock yet."
        if composition_of(job) is not None
        else "Build this environment before you lock it.",
        status_code=409,
    )


@dataclass(frozen=True)
class ReadyLine:
    """The ready release an environment's scenarios come from, with its own split, and
    whether the environment runs that release unchanged, so its lock's scores are
    comparable with every other lock of it."""

    release: HarnessSuiteRelease
    splits: Mapping[str, str]
    keys: frozenset[str]
    comparable: bool
    source_lock: HarnessReleaseLock | None = None


def ready_line(job: HostedHarnessJob) -> ReadyLine | None:
    """The ready release ``job``'s scenarios come from; None for an environment that
    runs no release, or one whose release descends from no ready one."""
    from simulate.services.harness_releases import _visible

    digest = ((composition_of(job) or {}).get("suite") or {}).get("digest")
    if not digest:
        return None
    suite: HarnessSuiteRelease | None = _visible(
        HarnessSuiteRelease, job.organization, str(digest)
    )
    root = ready_root(suite) if suite is not None else None
    if suite is None or root is None:
        return None
    splits = release_splits(root)
    source_lock = HarnessReleaseLock._base_manager.filter(suite=root).first()
    environment_digests = [
        release.get("digest")
        for release in (composition_of(job) or {}).get("environment") or []
    ]
    return ReadyLine(
        release=root,
        splits=splits,
        keys=frozenset(
            str(entry.get("key")) for entry in root.manifest.get("scenarios") or []
        ),
        comparable=suite.digest == root.digest
        and environment_digests == [root.environment.digest],
        source_lock=source_lock,
    )


def _ready_plan(
    tasks: list[Task], assigned: Mapping[UUID, str], line: ReadyLine
) -> SplitPlan:
    """The splits of an environment started from a ready one. A scenario of the ready
    release takes the release's own split, whichever agent runs it and whoever's
    environment it is; one its release scores nowhere gets none, as in ALK. A scenario
    the customer added takes train, so the ready test split stays the test split. A
    split already given never moves. Leaving out a scenario the agent can't be scored on
    moves no other: the release's split was decided without the agent."""
    splits: dict[UUID, str] = {}
    for task in tasks:
        if task.scenario_id in assigned:
            splits[task.scenario_id] = assigned[task.scenario_id]
        elif task.key in line.splits:
            splits[task.scenario_id] = line.splits[task.key]
        elif task.key not in line.keys:
            splits[task.scenario_id] = TaskSplit.TRAIN
    counts = list(splits.values())
    return SplitPlan(
        train=counts.count(TaskSplit.TRAIN),
        test=counts.count(TaskSplit.TEST),
        test_target=sum(
            1
            for key, split in line.splits.items()
            if split == TaskSplit.TEST and key in line.keys
        ),
        assign={
            scenario_id: split
            for scenario_id, split in splits.items()
            if scenario_id not in assigned
        },
        splits=splits,
    )


_ADD_SCENARIOS_CAP = 50


def _add_scenarios_needed(tasks: list[Task], seed: str) -> int | None:
    """Smallest number of train-eligible scenarios to add so the real planner yields
    at least ``MIN_TEST_TASKS`` test tasks, capped at ``_ADD_SCENARIOS_CAP``."""
    assigned = _assigned(tasks)
    chosen = _chosen(tasks, assigned)
    placeholders: list[Task] = []
    for k in range(1, _ADD_SCENARIOS_CAP + 1):
        placeholders.append(
            Task(
                uuid5(NAMESPACE_URL, f"rl-add-scenarios-placeholder:{k}"),
                f"__placeholder_{k}",
                "",
            )
        )
        plan = plan_splits(tasks + placeholders, assigned, seed)
        if chosen:
            splits = {**plan.splits, **chosen}
            test_count = list(splits.values()).count(TaskSplit.TEST)
        else:
            test_count = plan.test
        if test_count >= MIN_TEST_TASKS:
            return k
    return None


def _plan_lock(
    job: HostedHarnessJob, pair: DefaultPair | None
) -> tuple[SplitPlan, ReadyLine | None]:
    """What locking the default pair, ``pair`` from default_pair, would give, and the
    ready release whose split it takes, if any, or the reason it can't be locked. The
    lock and its preview both plan here, so a lock never disagrees with its preview."""
    from simulate.services.harness_agent_versions import _busy
    from simulate.services.harness_versioning.read import _label, require_versioning

    require_versioning()
    pair = _ready_pair(job, pair)
    if _busy(job):
        raise HostedHarnessError(
            "lock_not_ready",
            "This environment is building or its last build failed. Lock it once a "
            "build finishes.",
            status_code=409,
        )
    # An update's rebuild moves the default when it lands.
    require_no_rebuild(job)
    current = _locked_version(pair.environment.id, pair.suite.id)
    if current is not None:
        raise HostedHarnessError(
            "version_already_locked",
            f"Lock {current.label} already covers "
            f"environment {_label(current.environment_number)}, "
            f"scenarios {_label(current.suite_number)}.",
            status_code=409,
        )
    pins = default_run_pins(job)
    blocked = production_bound(job, pins)
    excluded = pair_excluded(job, pair, pins)
    unserved = unservable(job, pair)
    tasks = scorable_tasks(
        pair.suite.id,
        environment_version_id=pair.environment.id,
        blocked=blocked | excluded | unserved,
    )
    # How many scenarios the sandbox leaves out, for a refusal that says why so few are left.
    left_out = (
        len(
            scorable_tasks(
                pair.suite.id,
                environment_version_id=pair.environment.id,
                blocked=blocked | excluded,
            )
        )
        - len(tasks)
        if unserved
        else 0
    )
    line = ready_line(job)
    if line is None:
        plan = plan_with_choices(tasks, str(job.id))
    else:
        plan = _ready_plan(tasks, _assigned(tasks), line)
        # Locks made before shared splits retain their assignments: moving a case
        # from train to test would expose held-back answers. Such a split is its own
        # comparison line even when the suite itself is still the ready release.
        line = replace(
            line,
            comparable=line.comparable
            and {
                task.key
                for task in tasks
                if plan.splits.get(task.scenario_id) == TaskSplit.TEST
            }
            == {key for key, split in line.splits.items() if split == TaskSplit.TEST}
            and all(
                plan.splits.get(task.scenario_id) == line.splits.get(task.key)
                for task in tasks
            ),
        )
    if line is not None and plan.test < MIN_TEST_TASKS:
        # Adding scenarios can't help: the customer's own go to train.
        raise HostedHarnessError(
            "lock_too_few_ready_test",
            f"Only {plan.test} of the ready environment's test scenarios can be scored"
            f" with this agent, and a test split needs at least {MIN_TEST_TASKS}, so it"
            " can't be locked.",
            status_code=422,
            details={
                "train": plan.train,
                "test": plan.test,
                "min_test_tasks": MIN_TEST_TASKS,
            },
        )
    if plan.test < MIN_TEST_TASKS:
        if left_out:
            refusal_message = (
                f"A trainer's sandbox can serve only {len(tasks)} of these scenarios"
                f" ({left_out} can't be served), which leaves {plan.test} for the test"
                f" split, and it needs at least {MIN_TEST_TASKS}. Add scenarios, or fix"
                " the ones that can't be served, to lock."
            )
        else:
            unscorable_keys = _alignment_unscorable(job)
            all_unscorable_by_binding = (
                not tasks
                and bool(unscorable_keys)
                and bool(
                    scorable_tasks(
                        pair.suite.id,
                        environment_version_id=pair.environment.id,
                        blocked=blocked - unscorable_keys,
                    )
                )
            )
            if all_unscorable_by_binding:
                refusal_message = (
                    "None of this environment's scenarios can be scored with the"
                    " current agent binding, so it can't be locked. Update the agent"
                    " binding so scenarios can be scored, then try again."
                )
            else:
                refusal_message = (
                    f"Add scenarios to lock: a test split needs at least"
                    f" {MIN_TEST_TASKS}."
                )
        raise HostedHarnessError(
            "lock_too_few_test",
            refusal_message,
            status_code=422,
            details={
                "train": plan.train,
                "test": plan.test,
                "min_test_tasks": MIN_TEST_TASKS,
                "runnable": len(tasks),
                "unservable": left_out,
                "add_scenarios": _add_scenarios_needed(tasks, str(job.id)),
            },
        )
    if plan.train == 0:
        raise HostedHarnessError(
            "lock_too_few_train",
            (
                f"A trainer's sandbox can serve only {len(tasks)} of these scenarios"
                f" ({left_out} can't be served), which leaves none to train on. Add"
                " scenarios, or fix the ones that can't be served, to lock."
                if left_out
                else "Add scenarios to lock: the train split needs at least one."
            ),
            status_code=422,
            details={"train": plan.train, "test": plan.test},
        )
    return plan, line


def _next_label(environment: HostedHarnessJob, now) -> str:
    """The month's next label. Unlocked ones count too, so a label is never reused."""
    month = f"{now.year}.{now.month}"
    count = HarnessLockedVersion._base_manager.filter(
        environment=environment, label__startswith=f"{month}."
    ).count()
    return f"{month}.{count + 1}"


def lock_version(
    environment: HostedHarnessJob,
    *,
    environment_version_id: UUID,
    suite_version_id: UUID,
    user: User | None = None,
) -> HostedHarnessJob:
    """Lock the default pair the caller saw. A newer default refuses the lock."""
    with transaction.atomic():
        locked = lock_environment(environment)
        pair = _ready_pair(locked, default_pair(locked))
        for piece, seen in (
            ("environment", environment_version_id),
            ("suite", suite_version_id),
        ):
            if getattr(pair, piece).id != seen:
                raise _conflict(piece, getattr(pair, piece))
        plan, line = _plan_lock(locked, pair)
        now = timezone.now()
        locked_version = HarnessLockedVersion.no_workspace_objects.create(
            environment=locked,
            # The pair the caller saw, which the checks above proved is the default.
            environment_version_id=environment_version_id,
            suite_version_id=suite_version_id,
            agent_version_id=locked.agent_version_id,
            label=_next_label(locked, now),
            locked_at=now,
            locked_by=user if getattr(user, "is_authenticated", False) else None,
            train_count=plan.train,
            test_count=plan.test,
            ready_release=line.release if line is not None else None,
            comparable_with_ready=line.comparable if line is not None else None,
            source_release_lock=(
                line.source_lock if line is not None and line.comparable else None
            ),
        )
        HarnessTaskSplit.no_workspace_objects.bulk_create(
            [
                HarnessTaskSplit(
                    scenario_id=scenario_id,
                    split=split,
                    first_locked_version=locked_version,
                )
                for scenario_id, split in plan.assign.items()
            ]
        )
        # The lock's own roster: which tasks can run follows the default bundle,
        # which the lock doesn't freeze, so its members are recorded here.
        HarnessLockedVersionMember.no_workspace_objects.bulk_create(
            [
                HarnessLockedVersionMember(
                    locked_version=locked_version,
                    scenario_id=scenario_id,
                    split=split,
                )
                for scenario_id, split in plan.splits.items()
            ]
        )
    logger.info(
        "harness_version_locked",
        environment_id=str(locked.id),
        locked_version=locked_version.label,
        train=plan.train,
        test=plan.test,
        ready_release=line.release.digest if line is not None else None,
        comparable_with_ready=line.comparable if line is not None else None,
        actor=getattr(user, "id", None),
    )
    return locked


def locked_version_members(locked_version_id: UUID) -> dict[UUID, str]:
    """A lock's members, scenario id to split, as it locked them. A later rule
    change, an edit or a new default never moves them."""
    return dict(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version_id=locked_version_id
        ).values_list("scenario_id", "split")
    )


def require_unlock_admin(environment: HostedHarnessJob, user: User) -> None:
    """Only an owner or an admin of the organization or of the environment's workspace
    may unlock a locked version."""
    from accounts.models.workspace import Workspace

    workspace_id = environment.workspace_id
    if workspace_id is None and environment.organization_id is not None:
        workspace_id = (
            Workspace.no_workspace_objects.filter(
                organization_id=environment.organization_id,
                is_default=True,
                deleted=False,
                is_active=True,
            )
            .values_list("id", flat=True)
            .first()
        )
    level = get_effective_workspace_level(
        user, workspace_id, organization=environment.organization
    )
    if level is None or level < Level.WORKSPACE_ADMIN:
        raise HostedHarnessError(
            "unlock_admin_only",
            "Only a workspace admin or owner can unlock versions.",
            status_code=403,
        )


def unlock_version(
    environment: HostedHarnessJob, locked_version_id: UUID, *, user: User
) -> HostedHarnessJob:
    """Unlock a locked version. Its versions, its splits and the scores on it stay as they are."""
    from simulate.services.public_benchmarks import is_public_benchmark_environment

    if is_public_benchmark_environment(environment):
        raise HostedHarnessError(
            "benchmark_release_immutable",
            "Public benchmark releases are locked and immutable.",
            status_code=409,
        )
    require_unlock_admin(environment, user)
    with transaction.atomic():
        locked = lock_environment(environment)
        locked_version = (
            HarnessLockedVersion.no_workspace_objects.select_for_update()
            .filter(environment=locked, id=locked_version_id)
            .first()
        )
        if locked_version is None:
            raise HostedHarnessError(
                "locked_version_not_found",
                "This lock doesn't exist.",
                status_code=404,
            )
        if locked_version.unlocked_at is None:
            locked_version.unlocked_at = timezone.now()
            locked_version.unlocked_by = user
            locked_version.save(
                update_fields=["unlocked_at", "unlocked_by", "updated_at"]
            )
            logger.info(
                "harness_version_unlocked",
                environment_id=str(locked.id),
                locked_version=locked_version.label,
                actor=getattr(user, "id", None),
            )
    return locked


def require_no_locked_version(environment: HostedHarnessJob) -> None:
    """Refuse to delete an environment while one of its versions is locked."""
    from simulate.services.harness_versioning.read import _label

    locked_version = (
        _with_pair_numbers(
            HarnessLockedVersion.no_workspace_objects.filter(
                environment=environment, unlocked_at__isnull=True
            )
        )
        .order_by("-locked_at")
        .first()
    )
    if locked_version is not None:
        raise HostedHarnessError(
            "version_locked",
            f"Lock {locked_version.label} covers this version. A workspace admin or "
            "owner must unlock it first.",
            status_code=409,
            # What an admin's Unlock in the refusal sends, and the pair its
            # confirmation names.
            details={
                "locked_version_id": str(locked_version.id),
                "label": locked_version.label,
                "environment_label": _label(locked_version.environment_number),
                "suite_label": _label(locked_version.suite_number),
            },
        )


# --- reads -------------------------------------------------------------------------


class ReadyReleaseRef(TypedDict):
    """The ready release a lock's split comes from, by the name its catalogue gives it."""

    id: str
    name: str
    train: int | None
    test: int | None


def ready_names(release_ids: Collection[UUID]) -> dict[UUID, str]:
    """Each ready release's name: its catalogue title, else its suite's name."""
    if not release_ids:
        return {}
    rows = HarnessSuiteRelease._base_manager.filter(id__in=release_ids).values_list(
        "id", "name", "environment__manifest"
    )
    return {
        release_id: str(
            (((manifest or {}).get("metadata") or {}).get("catalogue") or {}).get(
                "title"
            )
            or name
        )
        for release_id, name, manifest in rows
    }


def _ready_ref(
    release_id: UUID | None, names: Mapping[UUID, str]
) -> ReadyReleaseRef | None:
    if release_id is None:
        return None
    published = HarnessReleaseLock._base_manager.filter(suite_id=release_id).first()
    splits = (
        published.document["splits"]
        if published is not None
        else HarnessSuiteRelease._base_manager.filter(pk=release_id)
        .values_list("splits", flat=True)
        .first()
    )
    return {
        "id": str(release_id),
        "name": names.get(release_id, ""),
        "train": sum(value == "train" for value in splits.values())
        if splits is not None
        else None,
        "test": sum(value == "test" for value in splits.values())
        if splits is not None
        else None,
    }


class LockedVersionItem(TypedDict):
    id: str
    label: str
    environment_version_id: str
    environment_label: str | None
    suite_version_id: str
    suite_label: str | None
    locked_at: datetime
    locked_by: dict[str, str] | None
    unlocked_at: datetime | None
    unlocked_by: dict[str, str] | None
    train: int
    test: int
    # For an environment started from a ready one: that release, and whether this lock's
    # scores are comparable with every other lock of it. Null for any other lock.
    ready_release: ReadyReleaseRef | None
    comparable_with_ready: bool | None


def locked_version_items(job: HostedHarnessJob) -> list[LockedVersionItem]:
    """The environment's locked versions, newest first: every locked one, since only its
    Unlock clears the delete guard, and the newest unlocked ones."""
    from simulate.services.harness_versioning.read import _label, _person

    rows = _with_pair_numbers(
        HarnessLockedVersion.no_workspace_objects.filter(environment=job)
        .select_related("locked_by", "unlocked_by")
        .only(
            "id",
            "label",
            "environment_version_id",
            "suite_version_id",
            "locked_at",
            "locked_by_id",
            "locked_by__id",
            "locked_by__name",
            "unlocked_at",
            "unlocked_by_id",
            "unlocked_by__id",
            "unlocked_by__name",
            "train_count",
            "test_count",
            "ready_release_id",
            "comparable_with_ready",
        )
        .order_by("-locked_at")
    )
    locked_versions: list[WithAnnotations[HarnessLockedVersion, _PairNumbers]] = sorted(
        [
            *rows.filter(unlocked_at__isnull=True),
            *rows.filter(unlocked_at__isnull=False)[:UNLOCKED_HISTORY],
        ],
        key=lambda locked_version: locked_version.locked_at,
        reverse=True,
    )
    names = ready_names(
        {one.ready_release_id for one in locked_versions if one.ready_release_id}
    )
    return [
        {
            "id": str(locked_version.id),
            "label": locked_version.label,
            "environment_version_id": str(locked_version.environment_version_id),
            "environment_label": _label(locked_version.environment_number),
            "suite_version_id": str(locked_version.suite_version_id),
            "suite_label": _label(locked_version.suite_number),
            "locked_at": locked_version.locked_at,
            "locked_by": _person(locked_version.locked_by),
            "unlocked_at": locked_version.unlocked_at,
            "unlocked_by": _person(locked_version.unlocked_by),
            "train": locked_version.train_count,
            "test": locked_version.test_count,
            "ready_release": _ready_ref(locked_version.ready_release_id, names),
            "comparable_with_ready": locked_version.comparable_with_ready,
        }
        for locked_version in locked_versions
    ]


class LockRefusal(TypedDict):
    """Why the default pair can't be locked now."""

    code: str
    message: str


class LockPreview(TypedDict):
    """Whether the default pair can be locked now, and the splits it would get."""

    environment_version_id: UUID | None
    suite_version_id: UUID | None
    proved: bool
    can_lock: bool
    refusal: LockRefusal | None
    train: int | None
    test: int | None
    test_target: int | None
    # What the lock would record about the ready release its split comes from.
    ready_release: ReadyReleaseRef | None
    comparable_with_ready: bool | None


def lock_preview(job: HostedHarnessJob) -> LockPreview:
    """Whether the default pair can be locked now, why not, and the splits it would
    get. It reads what the lock reads, the default run's contract and scenario
    documents included, so it has its own read, apart from the versions list. The
    agent version's credential blob is never read."""
    pair = default_pair(job)
    # A release-backed pair is proved by its seal: the sealer proves every scenario of
    # a suite release against its environment (harness_releases._checked_suite).
    proved = pair is not None and (
        pair.suite.hash_kind == HashKind.RELEASE
        or HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version_id=pair.suite.id,
            environment_version_id=pair.environment.id,
            status=HarnessSuiteValidation.Status.PASSED,
        ).exists()
    )
    preview = LockPreview(
        environment_version_id=pair.environment.id if pair is not None else None,
        suite_version_id=pair.suite.id if pair is not None else None,
        proved=proved,
        can_lock=False,
        refusal=None,
        train=None,
        test=None,
        test_target=None,
        ready_release=None,
        comparable_with_ready=None,
    )
    line = ready_line(job) if pair is not None else None
    if line is not None:
        preview["ready_release"] = _ready_ref(
            line.release.id, ready_names([line.release.id])
        )
        preview["test_target"] = sum(
            split == TaskSplit.TEST for split in line.splits.values()
        )
    try:
        plan, line = _plan_lock(job, pair)
    except HostedHarnessError as refused:
        details = refused.details or {}
        preview["refusal"] = LockRefusal(code=refused.code, message=refused.message)
        preview["train"] = details.get("train")
        preview["test"] = details.get("test")
        return preview
    preview["can_lock"] = True
    preview["train"] = plan.train
    preview["test"] = plan.test
    preview["test_target"] = plan.test_target
    if line is not None:
        preview["ready_release"] = _ready_ref(
            line.release.id, ready_names([line.release.id])
        )
        preview["comparable_with_ready"] = line.comparable
    return preview


class LockDrift(TypedDict):
    """Whether a lock's environment has moved on since it was locked."""

    stale: bool
    changed_at: str | None


def lock_drift(
    lock: HarnessLockedVersion,
    environment: HostedHarnessJob,
    current: DefaultPair | None,
) -> LockDrift:
    """Stale when ``current``, the environment's default_pair (the environment and suite
    versions a lock freezes), is no longer the pair ``lock`` froze: a new scenario version
    or a new environment version. A rename or any other edit that leaves the pair alone is
    not a change, and neither is an environment with no default pair to compare. The caller
    reads ``current`` once for every lock of the environment.

    ``changed_at`` is when the current pair became the default, as the environment's pair
    log records it, else the environment's last content change (an environment started
    from a prebuilt one keeps no pair log); null when neither is after the lock. The pair
    log re-stamps a pair when its default agent changes, so ``changed_at`` then reads the
    agent change rather than the version move; ``stale`` is unaffected."""
    if current is None or (
        current.environment.id == lock.environment_version_id
        and current.suite.id == lock.suite_version_id
    ):
        return LockDrift(stale=False, changed_at=None)
    changed = pair_default_since(environment, current) or environment.content_updated_at
    if changed is None or changed <= lock.locked_at:
        return LockDrift(stale=True, changed_at=None)
    return LockDrift(stale=True, changed_at=changed.isoformat())


class SplitBoardTask(TypedDict):
    """One task of the default pair and the split it has or would get."""

    scenario_id: UUID
    key: str
    name: str
    category: str
    split: str
    # fixed: an earlier lock fixed it and it can't move; chosen: a user picked it;
    # planned: the lock's own pick, which a user can still change.
    source: str


class SplitBoard(TypedDict):
    """The default pair's tasks with their splits, before a lock, and the lock preview."""

    locked_version: str | None
    tasks: list[SplitBoardTask]
    preview: LockPreview


def _board_names(suite_version_id: UUID) -> dict[UUID, str]:
    return {
        scenario_id: str(name or "")
        for scenario_id, name in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=suite_version_id
        ).values_list("scenario_id", "content__name")
    }


def _board_tasks(
    job: HostedHarnessJob, pair: DefaultPair, *, servable_only: bool = True
) -> list[Task]:
    """The tasks a lock of the pair would split. ``servable_only`` False keeps the ones a
    trainer's sandbox can't serve: a lock made before they were left out still holds them."""
    pins = default_run_pins(job)
    blocked = production_bound(job, pins)
    if servable_only:
        blocked = blocked | pair_excluded(job, pair, pins) | unservable(job, pair)
    return scorable_tasks(
        pair.suite.id,
        environment_version_id=pair.environment.id,
        blocked=blocked,
    )


def split_board(job: HostedHarnessJob) -> SplitBoard:
    """Which tasks of the default pair go to train and which to test, before it is
    locked: the fixed ones, the ones a user picked and the lock's own picks. Once the
    pair is locked, its members, all fixed."""
    from simulate.services.harness_versioning.read import require_versioning

    require_versioning()
    pair = _ready_pair(job, default_pair(job))
    names = _board_names(pair.suite.id)
    current = _locked_version(pair.environment.id, pair.suite.id)
    # A locked pair shows its roster as it was locked.
    tasks = _board_tasks(job, pair, servable_only=current is None)
    if current is not None:
        members = locked_version_members(current.id)
        rows = [
            SplitBoardTask(
                scenario_id=task.scenario_id,
                key=task.key,
                name=names.get(task.scenario_id, ""),
                category=task.category,
                split=members[task.scenario_id],
                source="fixed",
            )
            for task in tasks
            if task.scenario_id in members
        ]
        return SplitBoard(
            locked_version=current.label, tasks=rows, preview=lock_preview(job)
        )
    assigned = _assigned(tasks)
    line = ready_line(job)
    if line is not None:
        plan = _ready_plan(tasks, assigned, line)
        rows = [
            SplitBoardTask(
                scenario_id=task.scenario_id,
                key=task.key,
                name=names.get(task.scenario_id, ""),
                category=task.category,
                split=plan.splits[task.scenario_id],
                source="fixed",
            )
            for task in tasks
            if task.scenario_id in plan.splits
        ]
        return SplitBoard(locked_version=None, tasks=rows, preview=lock_preview(job))
    chosen = _chosen(tasks, assigned)
    plan = plan_with_choices(tasks, str(job.id))
    rows = [
        SplitBoardTask(
            scenario_id=task.scenario_id,
            key=task.key,
            name=names.get(task.scenario_id, ""),
            category=task.category,
            split=plan.splits[task.scenario_id],
            source=(
                "fixed"
                if task.scenario_id in assigned
                else "chosen"
                if task.scenario_id in chosen
                else "planned"
            ),
        )
        for task in tasks
    ]
    return SplitBoard(locked_version=None, tasks=rows, preview=lock_preview(job))


def choose_split(
    job: HostedHarnessJob,
    scenario_id: UUID,
    split: str | None,
    *,
    user: User | None = None,
) -> SplitBoard:
    """Move one task of the default pair to train or test before it is locked, or give
    it back to the lock's own pick with ``split`` None. A task an earlier lock fixed
    never moves, and a locked pair refuses every move."""
    from simulate.services.harness_versioning.read import require_versioning

    require_versioning()
    if split is not None and split not in TaskSplit.values:
        raise HostedHarnessError(
            "invalid_split", "A task goes to train or test.", status_code=400
        )
    with transaction.atomic():
        locked = lock_environment(job)
        pair = _ready_pair(locked, default_pair(locked))
        current = _locked_version(pair.environment.id, pair.suite.id)
        if current is not None:
            raise HostedHarnessError(
                "version_already_locked",
                f"Lock {current.label} already fixed these splits. Edit the "
                "environment or its scenarios to make a new version, then choose.",
                status_code=409,
            )
        if ready_line(locked) is not None:
            raise HostedHarnessError(
                "ready_split_fixed",
                "This environment inherits its train and test split from its ready "
                "environment, so tasks can't be moved.",
                status_code=409,
            )
        tasks = _board_tasks(locked, pair)
        if scenario_id not in {task.scenario_id for task in tasks}:
            raise HostedHarnessError(
                "task_not_found",
                "That task isn't one this version can run.",
                status_code=404,
            )
        if HarnessTaskSplit.no_workspace_objects.filter(
            scenario_id=scenario_id
        ).exists():
            raise HostedHarnessError(
                "split_fixed",
                "An earlier lock fixed this task's split, so scores stay comparable. "
                "It can't move.",
                status_code=409,
            )
        if split is None:
            HarnessTaskSplitChoice.no_workspace_objects.filter(
                scenario_id=scenario_id
            ).delete()
        else:
            HarnessTaskSplitChoice.no_workspace_objects.update_or_create(
                scenario_id=scenario_id,
                defaults={
                    "split": split,
                    "chosen_by": (
                        user if getattr(user, "is_authenticated", False) else None
                    ),
                },
            )
    logger.info(
        "harness_task_split_chosen",
        environment_id=str(job.id),
        scenario_id=str(scenario_id),
        split=split,
        actor=getattr(user, "id", None),
    )
    return split_board(job)
