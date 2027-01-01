"""Platform's half of the Open Reward Standard: the front door an outside trainer calls.

The sandbox (ALK) serves the protocol for one environment. This module decides what a
trainer's organization may play, holds the durable session, boots the session's sandbox,
and relays each episode call to it with the sandbox's own bearer token.

* **What may be played.** An environment of the caller's organization with an active lock
  that is either published as sealed releases or built from the user's agent with a sealed
  bundle (``rl_built``). The sandbox serves exactly the locked pair, never the environment's
  current default, and ``served_name`` is the ORS env_name. A built name two environments
  share is refused 409 ``environment_ambiguous``, as path B refuses it, and never resolved to
  either; within one environment the latest playable lock serves. A release's name wins over
  an authored environment's.
* **The test split is held out.** A trainer may list and open train tasks only; a request
  that names or resolves to a test task is refused, so it can never be trained on while
  scores on it still look credible.
* **A task handle is a scenario key**, as the sandbox's own handles and the lock's roster are.
* **Session ids are not oracles.** Another organization's id is a 404, like one that never
  existed.
* **A sandbox starts only for an episode.** The stock client opens a session even to list
  tasks, which Platform answers from the lock; the first `/create` boots the sandbox, and
  until it serves, episode calls answer 503 with ``X-Backend-State: starting``, which the
  stock client rides out.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import http.client
import io
import json
import math
import re
import secrets
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast, runtime_checkable
from urllib.parse import SplitResult, urlsplit, urlunsplit

import requests
import structlog
import urllib3
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import (
    Case,
    CharField,
    Count,
    F,
    Func,
    JSONField,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Least
from django.http import HttpRequest, HttpResponse, StreamingHttpResponse
from django.http.request import split_domain_port
from django.utils import timezone

from accounts.stream_access import astream_while_member
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    HarnessSuiteRelease,
    HostedHarnessJob,
    RlSession,
)
from simulate.models.harness_versioning import HashKind, TaskSplit
from simulate.services import hosted_sandbox, rl_built, rl_gateway_metering
from simulate.services.harness_environment import environment_name
from simulate.services.harness_provider import (
    request_organization,
    request_workspace,
    scope_jobs,
)
from simulate.services.harness_usage import (
    check_harness_action,
    require_harness_call_usage,
    usage_limit_error,
)
from simulate.services.harness_versioning.locked_versions import (
    lock_drift,
    locked_version_splits,
)
from simulate.services.harness_versioning.versions import default_pair
from simulate.services.hosted_harness import (
    PLATFORM_FAILURE_DOMAINS,
    HostedHarnessError,
)
from simulate.services.hosted_sandbox import (
    SANDBOX_ISOLATION_UNAVAILABLE,
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxIsolationUnavailable,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxPreview,
)
from simulate.services.rl_reward_definitions import (
    KNOWN_WEIGHTED_REWARDS,
)
from simulate.services.rl_reward_definitions import (
    WEIGHTED_REWARD_HEADER as WEIGHTED_REWARD_HEADER,
)
from simulate.services.rl_reward_definitions import (
    WEIGHTED_REWARD_KEY as WEIGHTED_REWARD_KEY,
)
from simulate.services.rl_reward_definitions import (
    WEIGHTED_REWARD_V1 as WEIGHTED_REWARD_V1,
)
from simulate.services.sandbox_relay import (
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    RelayDeadlineExceededError,
    RelayResponseTooLargeError,
    apply_relayed_response_headers,
    invalidate_sandbox_preview,
    read_bounded_response,
    sandbox_preview,
    target_url,
)
from tfc.ee_gating import is_oss
from tfc.utils.distributed_locks import (
    LockAcquisitionError,
    get_distributed_lock_manager,
)

logger = structlog.get_logger(__name__)

IDLE_SECONDS = 15 * 60
# The sandbox is created with this lifetime and never renewed, so no session outlives it.
MAX_SESSION_SECONDS = 4 * 60 * 60
SANDBOX_PORT = 8788
SANDBOX_ROOT = "/work/rl-sandbox"
# The sandbox loads only from inside its root: the environment release and suite release.
BUNDLE_ROOT = f"{SANDBOX_ROOT}/bundle"
# A built environment's lanes: how many episodes its sandbox plays at once. A session plays one.
BUILT_LANES = 1
# How long ALK may take to start a built environment's runtime, inside the boot's own limit.
BUILT_SERVE_SECONDS = 480
STARTING_RETRY_SECONDS = 5
# The boot activity's own time_limit (simulate.tasks.rl_sessions): a session still starting
# after it has lost its boot.
BOOT_SECONDS = 15 * 60
# Sandboxes one organization's trainers may hold at once.
MAX_LIVE_SANDBOXES_PER_ORGANIZATION = 20
_SERVER_SESSION = "rl-serve"
SERVER_COMMAND = "python -m fi.alk.harness.sandbox_server"
ISOLATION_MESSAGE = (
    "Sandbox isolation is unavailable on this runtime. "
    "You have not been charged for this attempt; contact support if this persists."
)
_ISOLATION_OPERATOR_HINT = (
    "Rebuild and pin the E2B template from an agent-learning-kit release with per-user "
    "isolation; /health refuses missing or unavailable isolation even when "
    "RL_SESSION_REQUIRE_ISOLATION=false."
)
_READY_TIMEOUT_SECONDS = 120
# A tool call streams for as long as the episode's world takes; the gap between chunks is bounded.
_RELAY_TIMEOUT = (10.0, 300.0)
# SSE comment heartbeat so idle 60s proxies do not drop long-running grading calls.
_SSE_KEEPALIVE_SECONDS = 15.0
_SSE_KEEPALIVE_BYTES = b": keepalive\n\n"
_LIVE = (RlSession.State.OPEN, RlSession.State.STARTING, RlSession.State.READY)
LIVE_STATES = _LIVE
_TERMINAL = (
    RlSession.State.CLOSED,
    RlSession.State.EXPIRED,
    RlSession.State.FAILED,
)
_SWEEP_BATCH = 100
_SWEEP_DELETE_WORKERS = 8
DELETE_CAPACITY_GRACE_SECONDS = 300
_TRANSIENT_BOOT_BACKOFF_SECONDS = (3, 10)
_ALK_DETAIL_RE = re.compile(r"^[a-z_]+(: |$)")
_SANDBOX_LOST = {
    "code": "sandbox_lost",
    "message": "the session's sandbox stopped answering; open a new session",
}
_BOOT_TIMED_OUT = {
    "code": "sandbox_start_timed_out",
    "message": "the session's sandbox did not start in time",
}
# Set in a session's failure when its boot failed before the sandbox was asked to serve the
# customer's environment. Read by billing only; a trainer is shown the code and message.
_FAILED_BEFORE_SERVE = "before_serve"


def _session_ttl_seconds() -> int:
    """Sandbox lifetime for an RL session, clamped to the active provider's max TTL."""
    max_ttl = hosted_sandbox.sandbox_runtime_policy().max_ttl_seconds
    if max_ttl is not None and max_ttl > 0:
        return min(MAX_SESSION_SECONDS, max_ttl)
    return MAX_SESSION_SECONDS


def _refuse(code: str, message: str, status_code: int) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status_code)


# A full organization's refusal tells the trainer when to ask again; the SDK waits it out.
CAPACITY_RETRY_SECONDS = 30
# The reward a lock pins. Every session records it at open, so a cancelled one still says
# which reward it would have been scored by.
REWARD_VERSION = "futureagi.reward.v2"
# A move's output kept on the session record is cut to this, and a session keeps at most this
# many moves: enough to read the conversation back, bounded however long a trainer plays.
_MOVE_TEXT_CHARS = 2000
_SPEECH_TEXT_CHARS = 20000
_MOVES_OUTPUT_BUDGET_BYTES = 200 * 1024
_LOG_MAX_BYTES = 256 * 1024
_MAX_MOVES = 500


def bound_environment_id(request):
    """The one environment an RL trainer key is limited to, or None for an unbound key."""
    key = getattr(request, "org_api_key", None)
    if key is not None and key.type == "rl_trainer":
        return key.simulation_environment_id
    return None


def rl_scope(request, queryset, environment: str):
    """``queryset`` cut to what the caller reaches through the RL routes: its organization,
    its workspaces and, for a trainer key bound to one environment, that environment only.
    ``environment`` is the lookup that names a row's environment id on ``queryset``'s model.

    Every RL read goes through this, so a new route cannot forget the bound key."""
    scoped = scope_jobs(
        queryset.filter(organization=request_organization(request)), request
    )
    bound = bound_environment_id(request)
    if bound is not None:
        scoped = scoped.filter(**{environment: bound})
    return scoped


def rl_environments(request):
    """The environments (not their copies) the caller may train on."""
    return rl_scope(
        request,
        HostedHarnessJob.no_workspace_objects.filter(environment__isnull=True),
        "id",
    )


# --- what a trainer may play -------------------------------------------------------------


def served_releases(lock: HarnessLockedVersion) -> tuple[Any, Any]:
    """The sealed environment and suite releases a lock's versions index, or (None, None).

    A version of an environment started from a prebuilt one hashes as the release it indexes,
    so the lock's own pair names them by digest. A lock of an authored environment has none."""
    from simulate.services.harness_releases import _visible

    if (lock.environment_version.hash_kind, lock.suite_version.hash_kind) != (
        HashKind.RELEASE,
        HashKind.RELEASE,
    ):
        return None, None
    organization = lock.environment.organization
    return (
        _visible(
            HarnessEnvironmentRelease, organization, lock.environment_version.hash
        ),
        _visible(HarnessSuiteRelease, organization, lock.suite_version.hash),
    )


def _name(lock: HarnessLockedVersion | None, environment_release: Any) -> str:
    if environment_release is not None:
        return str(environment_release.name)
    if lock is None:
        # A ready environment is always served from its release.
        raise ValueError("a playable environment has a lock or a release")
    return environment_name(lock.environment)


def served_name(lock: HarnessLockedVersion) -> str:
    """The ORS env_name of a lock, the one name path A and path B both give it: its release's
    name when its versions index sealed releases, so a prebuilt environment keeps the name it
    always had; otherwise the name of the environment it locks."""
    return _name(lock, served_releases(lock)[0])


@functools.lru_cache(maxsize=512)
def _cached_release_roster(
    digest: str, entries: tuple[tuple[str, str], ...]
) -> tuple[tuple[str, str], ...]:
    from simulate.services.harness_versioning.locked_versions import Task, plan_splits

    if not entries:
        return ()
    # A release's scenarios have no rows of ours; an id derived from the key stands in. The
    # split order reads only the key, so the id never moves a task between splits.
    tasks = [
        Task(
            uuid.uuid5(uuid.NAMESPACE_URL, f"rl-release-task:{key}"),
            key,
            use_case.strip().casefold(),
        )
        for key, use_case in entries
    ]
    plan = plan_splits(tasks, {}, digest)
    return tuple((task.key, plan.splits[task.scenario_id]) for task in tasks)


def _suite_roster_entries(suite: HarnessSuiteRelease) -> tuple[tuple[str, str], ...]:
    projected = getattr(suite, "_roster_entries", None)
    if projected is not None:
        return tuple(
            (str(pair[0]), str(pair[1] or ""))
            for pair in projected
            if isinstance(pair, list) and len(pair) == 2 and pair[0]
        )
    return tuple(
        (str(entry["key"]), str(entry.get("use_case") or ""))
        for entry in (suite.manifest or {}).get("scenarios") or []
        if isinstance(entry, dict) and entry.get("key")
    )


def _world_runtime_of(suite: Any, environment: Any = None) -> str:
    """Read ``world_runtime`` from suite or environment manifest without waking deferred fields."""
    for obj, attr in (
        (suite, "_suite_world_runtime"),
        (environment, "_env_world_runtime"),
    ):
        if obj is None:
            continue
        projected = getattr(obj, attr, None)
        if isinstance(projected, str) and projected.strip():
            return projected.strip()
        deferred = (
            obj.get_deferred_fields() if hasattr(obj, "get_deferred_fields") else set()
        )
        if "manifest" in deferred:
            continue
        manifest = getattr(obj, "manifest", None)
        if isinstance(manifest, Mapping):
            runtime = manifest.get("world_runtime")
            if isinstance(runtime, str) and runtime.strip():
                return runtime.strip()
    return ""


def release_roster(suite: HarnessSuiteRelease) -> dict[str, str]:
    """A ready (system) suite release's own train and test split, the same for every
    organization: the lock's split rule, run once over its scenarios with the release's
    digest as the seed, so it never changes while the release does not."""
    if _world_runtime_of(suite, getattr(suite, "environment", None)):
        raw_splits = getattr(suite, "splits", None)
        if isinstance(raw_splits, Mapping) and raw_splits:
            bench_splits = {
                str(key): str(val)
                for key, val in raw_splits.items()
                if isinstance(key, str)
                and key
                and val in (TaskSplit.TRAIN, TaskSplit.TEST)
            }
            if bench_splits:
                return bench_splits
    entries = _suite_roster_entries(suite)
    if not entries:
        return {}
    return dict(_cached_release_roster(suite.digest, entries))


@runtime_checkable
class _CorpusRosterProtocol(Protocol):
    """Typed protocol implemented by Track C's lazy CorpusRoster (avoids hasattr duck typing)."""

    def train(self) -> Sequence[str]: ...

    def blind(self) -> list[str]: ...

    def counts(self) -> dict[str, int]: ...

    def get(self, key: str, default: str | None = None) -> str | None: ...

    def values(self) -> Iterable[str]: ...


@dataclass(frozen=True)
class Playable:
    # None for a ready environment trained on straight from the catalogue.
    lock: HarnessLockedVersion | None
    # Scenario key to split: the lock's roster as it locked it, or the release's own.
    roster: Mapping[str, str] | _CorpusRosterProtocol
    environment_release: Any
    suite_release: Any
    # The scenarios a sandbox of a built lock said it cannot serve, with why; empty until a
    # first sandbox has served it (``rl_built``).
    unserved: Mapping[str, str] = field(default_factory=dict)
    # Consolidated Wave 0 descriptors (zero behavior change until track handlers opt in).
    world_runtime: str = ""
    is_bench: bool = False
    moves_truncated: bool = False

    @classmethod
    def of(cls, lock: HarnessLockedVersion) -> Playable:
        from simulate.services.hosted_harness import stage_output_data

        unserved: dict[str, str] = (
            dict(rl_built.unserved(lock)) if rl_built.is_built(lock) else {}
        )
        proc = stage_output_data(lock.environment, "procedural_coverage")
        if isinstance(proc, Mapping):
            for key in proc.get("rl_excluded") or []:
                name = str(key).strip()
                if name:
                    unserved.setdefault(name, "excluded_pass_at_k")
        env_rel, suite_rel = served_releases(lock)
        world_runtime = _world_runtime_of(suite_rel, env_rel)
        if not world_runtime and getattr(lock, "ready_release_id", None) is not None:
            ready_rel = getattr(lock, "ready_release", None)
            if ready_rel is not None:
                world_runtime = _world_runtime_of(
                    ready_rel, getattr(ready_rel, "environment", None)
                )
        return cls(
            lock,
            locked_version_splits(lock.id).splits,
            env_rel,
            suite_rel,
            unserved=unserved,
            world_runtime=world_runtime,
            is_bench=bool(world_runtime),
        )

    @classmethod
    def of_release(cls, suite: HarnessSuiteRelease) -> Playable:
        from simulate.services import rl_corpora

        if rl_corpora.is_corpus_suite(suite):
            roster: Mapping[str, str] | _CorpusRosterProtocol = (
                rl_corpora.roster_for_suite(suite)
            )
        else:
            roster = release_roster(suite)
        world_runtime = _world_runtime_of(suite, getattr(suite, "environment", None))
        return cls(
            None,
            roster,
            suite.environment,
            suite,
            world_runtime=world_runtime,
            is_bench=bool(world_runtime),
        )

    @classmethod
    def of_session(cls, session: RlSession) -> Playable:
        """What a session plays: its lock's, or the ready releases it opened on."""
        lock = session.locked_version
        if lock is not None:
            return cls.of(lock)
        suite = session.suite_release
        if suite is None or session.environment_release_id is None:
            # The catalogue release this session opened on was removed since.
            raise _refuse(
                "release_removed",
                "The environment this session trained on is no longer offered; open a new session.",
                410,
            )
        return cls.of_release(suite)

    @property
    def built(self) -> bool:
        """Whether a sandbox serves it from the authoring archive of an environment built
        from the user's agent, rather than from sealed releases."""
        return self.built_lock is not None

    @property
    def built_lock(self) -> HarnessLockedVersion | None:
        """The lock when it is ``built``, else None."""
        if self.lock is not None and rl_built.is_built(self.lock):
            return self.lock
        return None

    @property
    def servable(self) -> bool:
        return self.built or None not in (self.environment_release, self.suite_release)

    @property
    def name(self) -> str:
        """The environment's name inside the sandbox, which is what the relay addresses."""
        return _name(self.lock, self.environment_release)

    @property
    def public_name(self) -> str:
        """The name a trainer uses: an organization's own environment by its name, a ready one by
        ``<environment>@<release>``, so the two never share a name."""
        if self.lock is not None:
            return self.name
        return ready_name(self.suite_release)

    @property
    def release_record(self) -> dict[str, dict[str, str]]:
        """What it serves, by name and digest: its sealed releases, or for a built lock, which
        has none, the environment's own name and its locked versions' tree digests. So is any
        lock whose versions index no sealed release."""
        lock = self.lock
        # A ready environment (no lock) always has both releases.
        if lock is not None and (
            self.built or None in (self.environment_release, self.suite_release)
        ):
            return {
                "environment": {
                    "name": self.name,
                    "digest": lock.environment_version.hash,
                },
                "suite": {"name": self.name, "digest": lock.suite_version.hash},
            }
        return {
            part: {"name": release.name, "digest": release.digest}
            for part, release in (
                ("environment", self.environment_release),
                ("suite", self.suite_release),
            )
        }

    @property
    def label(self) -> str | None:
        """The lock's label; a ready environment has no lock of the organization's own."""
        return self.lock.label if self.lock is not None else None

    @property
    def is_corpus(self) -> bool:
        return isinstance(self.roster, _CorpusRosterProtocol)

    @property
    def evaluation_only(self) -> bool:
        return bool(self.is_corpus and getattr(self.roster, "evaluation_only", False))

    def train_tasks(self) -> Sequence[str]:
        # Sorted, as the sandbox orders a split, so an index means the same task on both sides.
        if isinstance(self.roster, _CorpusRosterProtocol):
            return self.roster.train()
        return sorted(
            key
            for key, split in self.roster.items()
            if split == TaskSplit.TRAIN and key not in self.unserved
        )

    def task_groups(self, split: str = TaskSplit.TRAIN) -> list[dict[str, Any]]:
        """Public task groups for ``split`` (manifest groups for corpora; single group otherwise)."""
        if isinstance(self.roster, _CorpusRosterProtocol) and hasattr(
            self.roster, "groups"
        ):
            return list(self.roster.groups(split))
        count = self.split_counts().get(split, 0)
        if count <= 0:
            return []
        return [{"key": split, "labels": {}, "start": 0, "count": count}]

    def test_tasks(self) -> list[str]:
        """Held-out test/blind tasks for this playable (lazy corpus blind set or sorted TEST roster).

        Unserved test tasks stay in the denominator so held-out evaluations record them as
        ``ungraded`` / ``task_unservable`` rather than dropping them silently.
        """
        if isinstance(self.roster, _CorpusRosterProtocol):
            return list(self.roster.blind())
        return sorted(
            key for key, split in self.roster.items() if split == TaskSplit.TEST
        )

    def split_counts(self) -> dict[str, int]:
        """Per-split servable task counts without materializing a corpus roster."""
        if isinstance(self.roster, _CorpusRosterProtocol):
            return dict(self.roster.counts())
        train = sum(
            1
            for key, split in self.roster.items()
            if split == TaskSplit.TRAIN and key not in self.unserved
        )
        test = sum(
            1
            for key, split in self.roster.items()
            if split == TaskSplit.TEST and key not in self.unserved
        )
        return {TaskSplit.TRAIN: train, TaskSplit.TEST: test}

    def serve_roster(self) -> dict[str, str]:
        """Roster map sent to `/rl/serve` (empty for lazy corpora whose handles are computed)."""
        if isinstance(self.roster, _CorpusRosterProtocol):
            return {}
        return dict(self.roster)


def active_locks(request):
    """Active locks of environments the caller may see, latest first. A key bound to one
    environment sees only that environment's."""
    return HarnessLockedVersion.no_workspace_objects.filter(
        unlocked_at__isnull=True, environment__in=rl_environments(request)
    ).order_by("-locked_at")


_LOCK_DEFERRED_FIELDS = (
    "environment__stage_outputs",
    "environment__failure",
    "environment__capability_snapshot",
    "environment_version__documents",
    "environment_version__diff",
    "environment_version__snapshot_diff",
    "suite_version__diff",
)


def _published_locks(request):
    """Active locks whose versions index sealed releases, which is what a trainer's sandbox runs."""
    return (
        active_locks(request)
        .filter(
            environment_version__hash_kind=HashKind.RELEASE,
            suite_version__hash_kind=HashKind.RELEASE,
        )
        .select_related("environment", "environment_version", "suite_version")
        .defer(*_LOCK_DEFERRED_FIELDS)
    )


def _named_releases(request):
    """The environment releases the caller's organization may use: its own and the system's."""
    from simulate.services.harness_releases import _usable

    return _usable(
        HarnessEnvironmentRelease,
        request_organization(request),
        request_workspace(request),
    )


def _built_locks(request):
    """Active locks of environments built from an agent, latest first: those whose versions
    hash their trees. Their names are derived, so callers match them here, over the
    organization's locks."""
    # shortcut: index a stored name if an organization ever holds thousands of locks.
    return (
        active_locks(request)
        .filter(
            environment_version__hash_kind=HashKind.TREE_V1,
            suite_version__hash_kind=HashKind.TREE_V1,
        )
        .select_related("environment", "environment_version", "suite_version")
        .defer(*_LOCK_DEFERRED_FIELDS)
    )


def _listed(lock: HarnessLockedVersion) -> bool:
    """Whether a built lock is offered: playable with at least one servable train task, or
    only unreadable for now."""
    why = rl_built.refusal(lock)
    if why is not None:
        return why.retryable
    return len(Playable.of(lock).train_tasks()) > 0


def _ready_withheld_set() -> set[str]:
    return {
        item.strip()
        for item in getattr(settings, "RL_READY_WITHHELD", ())
        if isinstance(item, str) and item.strip()
    }


def is_ready_withheld(suite: HarnessSuiteRelease) -> bool:
    """Whether a ready suite release is withheld by ``settings.RL_READY_WITHHELD``
    (matched by either environment name or full ``<environment>@<release>`` name)."""
    withheld = _ready_withheld_set()
    if not withheld:
        return False
    return suite.environment.name in withheld or ready_name(suite) in withheld


def _roster_entries_expr() -> Func:
    return Func(
        F("manifest"),
        template=(
            "COALESCE(("
            "SELECT jsonb_agg(jsonb_build_array(entry ->> 'key', COALESCE(entry ->> 'use_case', ''))) "
            "FROM jsonb_array_elements("
            "CASE WHEN jsonb_typeof((%(expressions)s) -> 'scenarios') = 'array' "
            "THEN (%(expressions)s) -> 'scenarios' ELSE '[]'::jsonb END"
            ") AS entry "
            "WHERE jsonb_typeof(entry) = 'object' AND NULLIF(entry ->> 'key', '') IS NOT NULL"
            "), '[]'::jsonb)"
        ),
        output_field=JSONField(),
    )


def _suite_source_expr() -> Func:
    return Func(
        F("manifest"),
        template="COALESCE((%(expressions)s) ->> 'source', '')",
        output_field=CharField(),
    )


def _corpus_meta_expr() -> Func:
    return Func(
        F("manifest"),
        template="(%(expressions)s) -> 'corpus'",
        output_field=JSONField(),
    )


def _world_runtime_expr(field_name: str) -> Func:
    return Func(
        F(field_name),
        template="COALESCE((%(expressions)s) ->> 'world_runtime', '')",
        output_field=CharField(),
    )


def ready_suites(
    *,
    environment_name_filter: str | None = None,
    suite_name_filter: str | None = None,
    suite_ids: Collection[Any] | None = None,
    include_withheld: bool = False,
):
    """The ready (system) suite releases any allowed organization may train on straight from
    the catalogue, newest first: an environment release that stands alone (the sandbox stages
    one), with a split of at least the lock's minimum test tasks and one train task (or
    ``evaluation_only`` for an evaluation-only corpus release)."""
    from simulate.services.harness_versioning.locked_versions import MIN_TEST_TASKS

    filters: dict[str, Any] = {
        "organization__isnull": True,
        "deleted": False,
        "environment__organization__isnull": True,
        "environment__deleted": False,
        "environment__parent__isnull": True,
    }
    if environment_name_filter is not None:
        filters["environment__name"] = environment_name_filter
    if suite_name_filter is not None:
        filters["name"] = suite_name_filter
    if suite_ids is not None:
        wanted = list(suite_ids)
        if not wanted:
            return
        filters["id__in"] = wanted

    suites = (
        HarnessSuiteRelease.no_workspace_objects.filter(**filters)
        .select_related("environment")
        .annotate(
            _roster_entries=_roster_entries_expr(),
            _suite_source=_suite_source_expr(),
            _corpus_meta=_corpus_meta_expr(),
            _suite_world_runtime=_world_runtime_expr("manifest"),
            _env_world_runtime=_world_runtime_expr("environment__manifest"),
        )
        .defer(
            "manifest",
            "personas",
            "environment__manifest",
            "environment__tools",
            "environment__policy",
        )
        .order_by("-created_at")
    )
    from simulate.services import rl_corpora

    for suite in suites:
        if not include_withheld and is_ready_withheld(suite):
            continue
        try:
            if rl_corpora.is_corpus_suite(suite):
                rl_corpora.require_corpus_source(suite, None)
            playable = Playable.of_release(suite)
            counts = playable.split_counts()
        except (HostedHarnessError, ValueError) as exc:
            logger.warning(
                "skipping_malformed_or_disallowed_ready_suite",
                suite_id=str(getattr(suite, "id", "")),
                suite_name=str(getattr(suite, "name", "")),
                error=str(exc),
            )
            continue
        has_train_or_eval_only = (
            counts.get(TaskSplit.TRAIN, 0) > 0 or playable.evaluation_only
        )
        if counts.get(TaskSplit.TEST, 0) >= MIN_TEST_TASKS and has_train_or_eval_only:
            yield suite


READY_NAME_SEPARATOR = "@"


def ready_name(suite: HarnessSuiteRelease) -> str:
    """A ready release's own trainer-facing name: its environment and its release, e.g.
    ``retail@retail_base``. An organization's environment names never carry the separator."""
    return f"{suite.environment.name}{READY_NAME_SEPARATOR}{suite.name}"


def is_ready_name(request, env_name: str) -> bool:
    """Whether ``env_name`` names a ready environment from the catalogue the caller may use."""
    return _ready_suite(request, env_name) is not None


def _ready_suite(request, env_name: str):
    """The ready suite release named ``env_name`` (``<environment>@<release>``), or None. A key
    limited to one of the organization's environments reaches no ready one. When
    ``RL_BYO_CORPORA`` is enabled, also resolves the caller's own acknowledged BYO corpus."""
    if (
        bound_environment_id(request) is not None
        or READY_NAME_SEPARATOR not in env_name
    ):
        return None
    env_part, suite_part = env_name.split(READY_NAME_SEPARATOR, 1)
    system_suite = next(
        iter(
            ready_suites(
                environment_name_filter=env_part,
                suite_name_filter=suite_part,
            )
        ),
        None,
    )
    if system_suite is not None:
        return system_suite
    if getattr(settings, "RL_BYO_CORPORA", False):
        from simulate.services import rl_corpora

        return rl_corpora.lookup_byo_corpus_suite(
            request_organization(request),
            environment_name=env_part,
            suite_name=suite_part,
        )
    return None


def list_environments(request) -> list[str]:
    """The ORS names of every environment the caller may train on: its own locked ones, those
    built from its agents and the ready ones from the catalogue. A built name two environments
    share is listed once and refused when used (``environment_ambiguous``)."""
    published_hashes = {
        lock.environment_version.hash
        for lock in _published_locks(request).select_related(
            "environment", "environment_version"
        )
        if rl_built.cua_rl_refusal(lock.environment) is None
    }
    own = (
        set(
            _named_releases(request)
            .filter(digest__in=published_hashes)
            .values_list("name", flat=True)
        )
        if published_hashes
        else set()
    )
    for lock in _built_locks(request):
        name = served_name(lock)
        if name not in own and _listed(lock):
            own.add(name)
    ready: set[str] = set()
    if bound_environment_id(request) is None:
        ready = {ready_name(suite) for suite in ready_suites()}
        if getattr(settings, "RL_BYO_CORPORA", False):
            from simulate.services import rl_corpora

            ready |= {
                ready_name(suite)
                for suite in rl_corpora.byo_corpus_suites(request_organization(request))
            }
    return sorted(own | ready)


def environment_ambiguous(env_name: str) -> HostedHarnessError:
    return _refuse(
        "environment_ambiguous",
        f"More than one environment is named {env_name!r}; send X-Lock-Id, or"
        " use a key limited to one environment.",
        409,
    )


def lock_matches_digest(lock: HarnessLockedVersion, release_digest: str) -> bool:
    """Whether ``lock`` matches a caller-supplied ``X-Release-Digest`` pin."""
    env_digest = lock.environment_version.hash
    suite_digest = lock.suite_version.hash
    return release_digest in (
        env_digest,
        suite_digest,
        f"{env_digest}:{suite_digest}",
    )


def _built_playable(
    request,
    env_name: str,
    *,
    lock_id: str | None = None,
    release_digest: str | None = None,
) -> Playable | None:
    """The latest playable lock of the built environment named ``env_name`` (or the pinned
    active lock when ``lock_id`` or ``release_digest`` is provided). None when no lock bears
    the name; when some do and none can be played, the refusal of the latest. Two
    environments bearing it are refused unless a pin narrows them to one."""
    named = [lock for lock in _built_locks(request) if served_name(lock) == env_name]
    if not named:
        return None
    if lock_id is not None:
        match = next(
            (lock for lock in named if str(lock.id).lower() == lock_id),
            None,
        )
        if match is None:
            raise _refuse(
                "lock_mismatch",
                f"Environment {env_name!r} is not on locked version {lock_id!r}.",
                409,
            )
        why = rl_built.refusal(match)
        if why is not None:
            raise why
        return Playable.of(match)
    candidates = named
    if release_digest is not None:
        matched = [lock for lock in named if lock_matches_digest(lock, release_digest)]
        if not matched:
            raise _refuse(
                "lock_mismatch",
                f"Environment {env_name!r} is not on release digest {release_digest!r}.",
                409,
            )
        candidates = matched
    if len({lock.environment_id for lock in candidates}) > 1:
        raise environment_ambiguous(env_name)
    refused = None
    for lock in candidates:
        why = rl_built.refusal(lock)
        if why is None:
            return Playable.of(lock)
        refused = refused or why
    if refused is not None:
        raise refused
    return None


def normalize_lock_id(raw: str | None) -> str | None:
    """Normalize a lock id to lowercase canonical UUID, or refuse 400 ``invalid_lock_id``."""
    value = (raw or "").strip()
    if not value:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise _refuse(
            "invalid_lock_id",
            f"Invalid lock id {value!r}.",
            400,
        ) from exc


def pin_from_request(request) -> tuple[str | None, str | None]:
    lock_id = normalize_lock_id(request.headers.get("X-Lock-Id"))
    release_digest = (request.headers.get("X-Release-Digest") or "").strip() or None
    return lock_id, release_digest


def verify_request_pin(request, playable: Playable) -> None:
    lock_id, release_digest = pin_from_request(request)
    verify_playable_pin(playable, lock_id=lock_id, release_digest=release_digest)


def _verify_pin_values(
    *,
    actual_lock_id: Any,
    env_digest: str,
    suite_digest: str,
    lock_id: str | None,
    release_digest: str | None,
    subject: str,
    environment_id: Any = None,
    check_ambiguous: bool = False,
) -> None:
    if lock_id is not None:
        normalized_lock_id = normalize_lock_id(lock_id)
        if actual_lock_id is None or str(actual_lock_id).lower() != normalized_lock_id:
            raise _refuse(
                "lock_mismatch",
                f"{subject} is not on locked version {lock_id!r}.",
                409,
            )
    if release_digest is not None:
        if release_digest not in (
            env_digest,
            suite_digest,
            f"{env_digest}:{suite_digest}",
        ):
            raise _refuse(
                "lock_mismatch",
                f"{subject} is not on release digest {release_digest!r}.",
                409,
            )
        if (
            check_ambiguous
            and lock_id is None
            and release_digest in (env_digest, suite_digest)
            and environment_id is not None
        ):
            matching_locks = list(
                HarnessLockedVersion.no_workspace_objects.filter(
                    environment_id=environment_id,
                    unlocked_at__isnull=True,
                )
                .filter(
                    Q(environment_version__hash=release_digest)
                    | Q(suite_version__hash=release_digest)
                )
                .values_list("id", flat=True)[:2]
            )
            if len(matching_locks) > 1:
                raise _refuse(
                    "lock_mismatch",
                    f"{subject} has multiple active locks for release digest"
                    f" {release_digest!r}; pass"
                    " '<env_digest>:<suite_digest>' or 'lock_id' to select one.",
                    409,
                )


def verify_lock_pin(request, lock: HarnessLockedVersion) -> None:
    """Refuse 409 ``lock_mismatch`` when caller-pinned lock id or version digest differs."""
    lock_id, release_digest = pin_from_request(request)
    _verify_pin_values(
        actual_lock_id=lock.id,
        env_digest=lock.environment_version.hash,
        suite_digest=lock.suite_version.hash,
        lock_id=lock_id,
        release_digest=release_digest,
        subject=f"Lock {lock.id}",
        environment_id=lock.environment_id,
    )


def verify_playable_pin(
    playable: Playable,
    *,
    lock_id: str | None = None,
    release_digest: str | None = None,
    check_ambiguous: bool = False,
) -> None:
    """Refuse 409 ``lock_mismatch`` when caller-pinned lock id or release digest differs."""
    record = playable.release_record
    actual_lock_id = playable.lock.id if playable.lock is not None else None
    if (
        actual_lock_id is None
        and lock_id is not None
        and playable.is_corpus
        and playable.suite_release is not None
    ):
        from simulate.models import HarnessReleaseLock

        actual_lock_id = (
            HarnessReleaseLock._base_manager.filter(suite=playable.suite_release)
            .values_list("id", flat=True)
            .first()
        )
    _verify_pin_values(
        actual_lock_id=actual_lock_id,
        env_digest=record["environment"]["digest"],
        suite_digest=record["suite"]["digest"],
        lock_id=lock_id,
        release_digest=release_digest,
        subject=f"Environment {playable.public_name!r}",
        environment_id=playable.lock.environment_id
        if playable.lock is not None
        else None,
        check_ambiguous=check_ambiguous,
    )


def verify_session_environment(playable: Playable, env_name: str | None) -> None:
    """Refuse 404 when a path or X-Deployment names a different environment than the session's."""
    if env_name and env_name != playable.public_name:
        raise _refuse(
            "environment_not_found",
            f"No environment named {env_name!r}.",
            404,
        )


def resolve_playable(request, env_name: str | None) -> Playable:
    """The environment a trainer names. A plain name is only ever the organization's own locked
    environment; a ready one from the catalogue is reached only by its own name
    (``<environment>@<release>``). A name never falls back from one to the other, so an
    organization's environment that was unlocked is refused instead of quietly training on a
    catalogue release that happens to share its name."""
    lock_id, release_digest = pin_from_request(request)
    if env_name and READY_NAME_SEPARATOR in env_name:
        suite = _ready_suite(request, env_name)
        if suite is None:
            raise _refuse(
                "environment_not_found",
                f"No ready environment named {env_name!r} is offered for training.",
                404,
            )
        playable = Playable.of_release(suite)
    else:
        try:
            playable = _own_playable(
                request,
                env_name,
                lock_id=lock_id,
                release_digest=release_digest,
            )
        except HostedHarnessError as exc:
            if (
                exc.code == "environment_not_found"
                and env_name
                and _was_unlocked(request, env_name)
            ):
                raise _refuse(
                    "environment_unlocked",
                    f"The environment {env_name!r} was unlocked; lock it again to train on it.",
                    410,
                ) from exc
            raise
    verify_playable_pin(
        playable,
        lock_id=lock_id,
        release_digest=release_digest,
        check_ambiguous=True,
    )
    return playable


def _was_unlocked(request, env_name: str) -> bool:
    """Whether one of the caller's environments by this name had a published lock that is now
    unlocked, and none is active."""
    unlocked = HarnessLockedVersion.no_workspace_objects.filter(
        unlocked_at__isnull=False,
        environment_version__hash__in=_named_releases(request)
        .filter(name=env_name)
        .values("digest"),
        environment__in=rl_environments(request),
    )
    return unlocked.exists()


def resolve_playable_for_lock(lock: HarnessLockedVersion) -> Playable:
    """Resolve one known active lock directly without looking up its environment by name."""
    if (why := rl_built.cua_rl_refusal(lock.environment)) is not None:
        raise why
    playable = Playable.of(lock)
    if playable.built:
        if (why := rl_built.refusal(lock)) is not None:
            raise why
    if not playable.servable:
        raise _refuse(
            "environment_not_found",
            f"Locked environment {lock.environment_id} is not published for training.",
            404,
        )
    return playable


def _own_playable(
    request,
    env_name: str | None,
    *,
    lock_id: str | None = None,
    release_digest: str | None = None,
) -> Playable:
    published = (
        _published_locks(request).filter(
            environment_version__hash__in=_named_releases(request)
            .filter(name=env_name)
            .values("digest")
        )
        if env_name
        else None
    )
    lock = None
    if published is not None:
        if lock_id is not None:
            lock = published.filter(id=lock_id).first() or published.first()
        elif release_digest is not None:
            published_list = list(published)
            if published_list:
                matched = [
                    candidate
                    for candidate in published_list
                    if lock_matches_digest(candidate, release_digest)
                ]
                if not matched:
                    raise _refuse(
                        "lock_mismatch",
                        f"Environment {env_name!r} is not on release digest"
                        f" {release_digest!r}.",
                        409,
                    )
                if (
                    env_name
                    and len({candidate.environment_id for candidate in matched}) > 1
                ):
                    raise environment_ambiguous(env_name)
                lock = matched[0]
        else:
            lock = published.first()
            env_id = getattr(lock, "environment_id", None)
            if (
                env_name
                and env_id is not None
                and published.exclude(environment_id=env_id).exists() is True
            ):
                raise environment_ambiguous(env_name)
    if lock is not None:
        if (why := rl_built.cua_rl_refusal(lock.environment)) is not None:
            raise why
        playable: Playable | None = Playable.of(lock)
    else:
        playable = (
            _built_playable(
                request,
                env_name,
                lock_id=lock_id,
                release_digest=release_digest,
            )
            if env_name
            else None
        )
    if playable is None or not playable.servable:
        raise _refuse(
            "environment_not_found",
            f"No locked environment named {env_name!r} is published for training.",
            404,
        )
    return playable


def require_train_split(split: object) -> None:
    if split == TaskSplit.TEST:
        raise _refuse(
            "test_split_refused",
            "The test split is held out: a trainer may list and open train tasks only.",
            403,
        )
    if split != TaskSplit.TRAIN:
        raise _refuse("invalid_split", "Invalid split", 400)


def require_train_task(
    roster: Mapping[str, str] | _CorpusRosterProtocol, task_spec: object
) -> None:
    """A handle in the lock's train split; a test handle is refused as its split is."""
    split = roster.get(str(task_spec))
    if split == TaskSplit.TEST:
        require_train_split(split)
    if split != TaskSplit.TRAIN:
        raise _refuse("unknown_task", "Unknown task.", 400)


def check_create(
    body: Mapping[str, object], playable: Playable, *, test_task: bool = False
) -> dict[str, object]:
    """Refuse a `/create` that names another environment or reaches a test task, by
    either form. Fails closed: a handle not in the train roster never reaches the sandbox.
    Returns the body to relay: the protocol's fields only, as vetted here.

    ``test_task`` is for a blind test evaluation's own session only (``rl_evaluations``), and
    no view passes it: the body must name one test handle, by handle, and nothing else."""
    if test_task:
        return _check_test_create(body, playable)
    named = body.get("env_name")
    if named not in (None, "") and named != playable.public_name:
        raise _refuse(
            "environment_mismatch", "env_name is not this session's environment.", 400
        )
    if named not in (None, ""):
        # The sandbox knows the environment by its own name, not the trainer-facing one.
        body = {**body, "env_name": playable.name}
    task_spec = body.get("task_spec")
    if task_spec is not None:
        require_train_task(playable.roster, task_spec)
        if (why := playable.unserved.get(str(task_spec))) is not None:
            raise _refuse(
                "task_unservable",
                f"The task {task_spec!r} cannot be served by this environment's sandbox: {why}",
                409,
            )
    if task_spec is None or body.get("split") is not None:
        require_train_split(body.get("split"))
    vetted = {
        field: body[field]
        for field in ("env_name", "task_spec", "split", "index")
        if field in body
    }
    if task_spec is None and "index" in vetted:
        index = vetted["index"]
        if playable.built:
            # A built sandbox leaves out scenarios it cannot run, so its index counts fewer tasks
            # than the lock's train list until a first sandbox has told which. Pass the handle,
            # which means one task.
            train = playable.train_tasks()
            if type(index) is not int or not 0 <= index < len(train):
                raise _refuse("invalid_index", "Invalid index", 400)
            vetted.pop("index")
            vetted = {
                **{field: vetted[field] for field in vetted if field != "split"},
                "task_spec": train[index],
            }
        else:
            train_count = playable.split_counts().get(TaskSplit.TRAIN, 0)
            if type(index) is not int or not 0 <= index < train_count:
                raise _refuse("invalid_index", "Invalid index", 400)
    return vetted


def check_create_weighted_reward(
    session: RlSession, body: Mapping[str, object]
) -> None:
    """Refuse `/create` if the body carries a weighted_reward that differs from the session opt-in."""
    asked = body.get(WEIGHTED_REWARD_KEY)
    if asked in (None, "") or asked == session.weighted_reward:
        return
    message = (
        "weighted_reward in /create body does not match X-FI-Weighted-Reward on create_session."
        if session.weighted_reward
        else "Send X-FI-Weighted-Reward on create_session."
    )
    raise _refuse("weighted_reward_header_required", message, 400)


def create_body(session: RlSession, vetted: Mapping[str, object]) -> dict[str, object]:
    """The `/create` body relayed to the sandbox: the vetted fields, plus the weighted reward a train session
    asked for. Never for a blind evaluation's session."""
    body = dict(vetted)
    if session.weighted_reward and session.test_evaluation_id is None:
        body[WEIGHTED_REWARD_KEY] = session.weighted_reward
    return body


def _check_test_create(
    body: Mapping[str, object], playable: Playable
) -> dict[str, object]:
    """A test evaluation's `/create`: one test handle, never a split or an index."""
    if body.get("split") is not None or body.get("index") is not None:
        raise _refuse("invalid_split", "Invalid split", 400)
    task_spec = body.get("task_spec")
    if task_spec is None or playable.roster.get(str(task_spec)) != TaskSplit.TEST:
        raise _refuse("unknown_task", "Unknown task.", 400)
    if playable.is_corpus:
        is_blind = (
            playable.roster.is_blind(str(task_spec))
            if hasattr(playable.roster, "is_blind")
            else str(task_spec) in playable.test_tasks()
        )
        if not is_blind:
            raise _refuse("unknown_task", "Unknown task.", 400)
    if (why := playable.unserved.get(str(task_spec))) is not None:
        raise _refuse(
            "task_unservable",
            f"The task {task_spec!r} cannot be served by this environment's sandbox: {why}",
            409,
        )
    return {"task_spec": task_spec}


# --- sessions ----------------------------------------------------------------------------


def require_admissions_open() -> None:
    """The kill switch: with admissions closed nothing new starts, and running sessions finish."""
    if not settings.RL_ADMISSIONS_OPEN:
        raise HostedHarnessError(
            "rl_admissions_closed",
            "New RL sessions are paused; sessions already running continue.",
            status_code=503,
            retryable=True,
        )


def _speech_tool_for(playable: Playable) -> str:
    """Resolve the release's speech tool name (``say``, or ``say_`` when ``say`` is taken)."""
    env_release = playable.environment_release
    if env_release is not None:
        manifest = env_release.manifest or {}
        tools_meta = manifest.get("tools")
        if isinstance(tools_meta, dict):
            named = tools_meta.get("speech_tool")
            if isinstance(named, dict):
                named = named.get("name")
            if isinstance(named, str) and named:
                return named
        tool_names: set[str] = set()
        for tool in env_release.tools or []:
            if not isinstance(tool, Mapping):
                continue
            name = tool.get("name") or (tool.get("function") or {}).get("name")
            if isinstance(name, str) and name:
                tool_names.add(name)
        candidate = "say"
        while candidate in tool_names:
            candidate += "_"
        return candidate
    return "say"


def parse_weighted_reward(raw: str | None) -> str:
    """The weighted reward a ``create_session`` asks for: "" for none, a known id, or a refusal."""
    value = (raw or "").strip()
    if not value:
        return ""
    if value not in KNOWN_WEIGHTED_REWARDS:
        raise _refuse(
            "weighted_reward_invalid",
            f"Unknown weighted reward {value[:80]!r}. Supported: {', '.join(sorted(KNOWN_WEIGHTED_REWARDS))}.",
            400,
        )
    return value


def require_public_ingress() -> None:
    """A session's trainer reaches the server in its sandbox through the provider's preview
    URL, so a provider without public ingress cannot run one."""
    if not hosted_sandbox.sandbox_supports_public_ingress():
        raise HostedHarnessError(
            "rl_ingress_unsupported",
            "RL sessions need public ingress into the sandbox, which "
            f"{hosted_sandbox.sandbox_provider_name()} sandboxes do not support.",
            status_code=501,
        )


def open_session(request, playable: Playable) -> RlSession:
    """A session holds no sandbox until its first episode. An organization out of credits is
    refused here, before anything is made for it."""
    from simulate.services.rl_training_runs import parse_attempt_labels

    training_run_name, round_value, checkpoint = parse_attempt_labels(
        training_run=request.headers.get("X-FI-Training-Run"),
        round_value=request.headers.get("X-FI-Round"),
        checkpoint=request.headers.get("X-FI-Checkpoint"),
        training_run_present="X-FI-Training-Run" in request.headers,
        round_present="X-FI-Round" in request.headers,
        checkpoint_present="X-FI-Checkpoint" in request.headers,
    )
    weighted_reward = parse_weighted_reward(request.headers.get(WEIGHTED_REWARD_HEADER))
    return open_session_for(
        playable,
        organization=request_organization(request),
        api_key=getattr(request, "org_api_key", None),
        training_run_name=training_run_name,
        round_value=round_value,
        checkpoint=checkpoint,
        weighted_reward=weighted_reward,
    )


def open_session_for(
    playable: Playable,
    *,
    organization,
    api_key,
    test_evaluation=None,
    training_run_name: str | None = None,
    round_value: int | None = None,
    checkpoint: str = "",
    weighted_reward: str = "",
) -> RlSession:
    """``open_session`` without a request: ``organization`` and ``api_key`` are the caller's.
    A blind test evaluation opens its trials' sessions with the key that started it, so the
    sweep's key and unlock checks stop them as they stop a trainer's."""
    from simulate.models import RlTrainingRun
    from simulate.services import rl_corpora
    from simulate.services.rl_training_runs import (
        join_or_create_training_run,
        resolve_key_workspace,
    )

    require_admissions_open()
    require_public_ingress()
    rl_corpora.require_corpus_source(playable.suite_release, organization)
    if test_evaluation is None and playable.evaluation_only:
        raise _refuse(
            "evaluation_only",
            "This corpus release is evaluation-only and cannot open training sessions.",
            403,
        )
    require_chat_environment(playable.lock)
    require_rl_usage(playable.lock, organization.id)
    now = timezone.now()
    key = api_key
    if playable.lock is not None:
        organization = playable.lock.environment.organization
        workspace = playable.lock.environment.workspace
    else:
        # A ready environment belongs to no organization: the session is the caller's.
        workspace = resolve_key_workspace(key, organization=organization)
    training_run = None
    if training_run_name is not None:
        training_run = join_or_create_training_run(
            organization=organization,
            workspace=workspace,
            environment=playable.lock.environment
            if playable.lock is not None
            else None,
            suite_release=playable.suite_release if playable.lock is None else None,
            name=training_run_name,
            trains=RlTrainingRun.Trains.MODEL,
            api_key=key,
            round_value=round_value,
            checkpoint=checkpoint,
        )
    return RlSession.no_workspace_objects.create(
        test_evaluation=test_evaluation,
        training_run=training_run,
        round=round_value,
        checkpoint=checkpoint,
        weighted_reward="" if test_evaluation is not None else weighted_reward,
        organization=organization,
        workspace=workspace,
        locked_version=playable.lock,
        environment_release=playable.environment_release,
        suite_release=playable.suite_release,
        api_key=key,
        sandbox_token=secrets.token_urlsafe(32),
        last_seen_at=now,
        expires_at=now + timedelta(seconds=IDLE_SECONDS),
        speech_tool=_speech_tool_for(playable),
        release={
            **playable.release_record,
            "lock": playable.label,
            "reward_version": REWARD_VERSION,
        },
    )


def session_of(request, session_id: str | None) -> RlSession:
    """The caller's session in any state; another organization's or workspace's is a 404."""
    if not session_id:
        raise _refuse("session_id_missing", "missing X-Session-ID header", 400)
    try:
        key = uuid.UUID(session_id)
    except ValueError:
        key = None
    session: RlSession | None = (
        rl_scope(
            request,
            RlSession.no_workspace_objects.select_related(
                "locked_version__environment",
                "locked_version__environment_version",
                "locked_version__suite_version",
                "environment_release",
                "suite_release__environment",
                "training_run",
            ).filter(id=key, test_evaluation__isnull=True),
            "locked_version__environment_id",
        ).first()
        if key
        else None
    )
    if session is None:
        raise _refuse("session_not_found", f"unknown session {session_id}", 404)
    return session


def _lock_is_active(session: RlSession) -> bool:
    # A ready environment's session has no lock to lose: its releases never change.
    if session.locked_version_id is None:
        return True
    # A deleted environment keeps its lock, but nothing more of it is played.
    return HarnessLockedVersion.no_workspace_objects.filter(
        id=session.locked_version_id,
        unlocked_at__isnull=True,
        environment__deleted=False,
    ).exists()


def cancel_sessions(sessions, reason: str) -> int:
    """End live sessions as cancelled (not scored), keeping their record; the sweep deletes
    their sandboxes. Returns how many ended."""
    ended: int = sessions.filter(state__in=_LIVE).update(
        state=RlSession.State.CLOSED, ended_at=timezone.now(), cancel_reason=reason
    )
    return ended


def live_session(request, session_id: str | None) -> RlSession:
    """The caller's live session with its idle deadline moved forward, or the refusal for
    one that has ended: 410, with the code saying how."""
    return touch_session(session_of(request, session_id))


def touch_session(session: RlSession) -> RlSession:
    """``live_session`` for a session already in hand: its idle deadline moved forward, or the
    410 for one that has ended."""
    now = timezone.now()
    refreshed = (
        RlSession.no_workspace_objects.filter(
            id=session.id, state__in=_LIVE, expires_at__gt=now
        )
        .exclude(_boot_overdue(now))
        .update(
            last_seen_at=now,
            # Never past the sandbox's own lifetime, nor a starting session past its boot's.
            # Postgres's LEAST skips the NULL a session that is not starting gives.
            expires_at=Least(
                F("created_at") + timedelta(seconds=_session_ttl_seconds()),
                Value(now + timedelta(seconds=IDLE_SECONDS)),
                Case(
                    When(
                        state=RlSession.State.STARTING,
                        then=F("boot_started_at") + timedelta(seconds=BOOT_SECONDS),
                    )
                ),
            ),
        )
    )
    if refreshed and _lock_is_active(session):
        if session.provider_ref:
            from simulate.services.sandbox_admission import (
                touch_active_slot_heartbeat_by_provider_ref,
            )

            touch_active_slot_heartbeat_by_provider_ref(str(session.provider_ref))
        return session
    if refreshed:
        # Unlocked or deleted since it opened: the episode can no longer be compared, so it
        # ends here.
        # Only a session with a lock can lose it; a ready one is always active.
        lock = session.locked_version
        deleted = lock is None or not (
            HostedHarnessJob.no_workspace_objects.filter(
                id=lock.environment_id
            ).exists()
        )
        cancel_sessions(
            RlSession.no_workspace_objects.filter(id=session.id),
            "environment_deleted" if deleted else "unlocked",
        )
        raise _refuse(
            "session_cancelled",
            f"the environment was {'deleted' if deleted else 'unlocked'}; this session was"
            " cancelled and is not scored",
            410,
        )
    if session.state in _LIVE:
        _end_lapsed(now, id=session.id)
        session.refresh_from_db(fields=["state", "failure"])
    if session.state == RlSession.State.EXPIRED:
        raise _refuse("session_expired", "the session expired; open a new one", 410)
    if session.state == RlSession.State.FAILED:
        failure = session.failure or {}
        raise _refuse(
            str(failure.get("code") or "session_failed"),
            str(failure.get("message") or "the session's sandbox could not be started"),
            410,
        )
    raise _refuse(f"session_{session.state}", f"the session is {session.state}", 410)


def wait_for_boot(
    session: RlSession, *, timeout: float = 90.0, poll_interval: float = 1.0
) -> RlSession | None:
    """Poll until ``session`` is READY (or terminal, which raises), or return None on timeout."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        fresh = RlSession.no_workspace_objects.get(id=session.id)
        if fresh.state == RlSession.State.READY:
            return fresh
        if fresh.state in _TERMINAL:
            touch_session(fresh)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(poll_interval, remaining))


_TOOL_FORMATS = ("ors", "openai", "anthropic", "mcp")
_TOOLS_CACHE = "rl_sandbox_tools:v1:"
# v2: an entry holds only what is true for every organization that plays the environment.
_TOOLS_NEGATIVE_CACHE = "rl_sandbox_tools_neg:v2:"
_TOOLS_INFLIGHT_CACHE = "rl_sandbox_tools_inflight:v1:"
_TOOLS_CACHE_SECONDS = 7 * 24 * 60 * 60
_TOOLS_NEGATIVE_SECONDS = 60
_TOOLS_FETCH_TIMEOUT = (5.0, 15.0)
_TOOLS_DISPATCH_LOCK_TIMEOUT = 30
# Must cover a built env boot (120s health + 480s serve).
_DISCOVERY_WAIT_SECONDS = float(_READY_TIMEOUT_SECONDS + BUILT_SERVE_SECONDS)


def _cache_get(key: str) -> Any:
    try:
        return cache.get(key)
    except Exception as exc:  # noqa: BLE001 - cache outage must not break RL routes
        logger.warning("rl_tools_cache_get_failed", key=key, error=str(exc))
        return None


def _cache_set(key: str, value: Any, timeout: int) -> None:
    try:
        cache.set(key, value, timeout)
    except Exception as exc:  # noqa: BLE001 - cache outage must not break RL routes
        logger.warning("rl_tools_cache_set_failed", key=key, error=str(exc))


def _cache_delete(key: str) -> None:
    try:
        cache.delete(key)
    except Exception as exc:  # noqa: BLE001 - cache outage must not break RL routes
        logger.warning("rl_tools_cache_delete_failed", key=key, error=str(exc))


def _normalize_tool_format(fmt: str | None) -> str:
    normalized = (fmt or "ors").strip().lower()
    if normalized not in _TOOL_FORMATS:
        raise _refuse(
            "unknown_tool_format",
            f"unknown tool format {fmt!r}; supported formats: {', '.join(_TOOL_FORMATS)}",
            400,
        )
    return normalized


def _tools_cache_base(playable: Playable) -> str:
    if playable.lock is not None:
        return f"lock:{playable.lock.id}:{playable.lock.environment_version.hash}"
    if playable.environment_release is not None and playable.suite_release is not None:
        base = (
            f"release:{playable.environment_release.digest}"
            f":{playable.suite_release.digest}"
        )
        # A ready release is shared; an organization's own release answers for it alone.
        owner = playable.suite_release.organization_id
        return base if owner is None else f"{base}:{owner}"
    return f"name:{playable.public_name}"


def _tools_cache_key(playable: Playable, fmt: str) -> str:
    return f"{_TOOLS_CACHE}{_tools_cache_base(playable)}:{fmt}"


def _tools_negative_key(playable: Playable) -> str:
    return f"{_TOOLS_NEGATIVE_CACHE}{_tools_cache_base(playable)}"


def _tools_inflight_key(playable: Playable) -> str:
    return f"{_TOOLS_INFLIGHT_CACHE}{_tools_cache_base(playable)}"


_TOOLS_NEGATIVE_FALLBACK_MAX = 1024
_TOOLS_NEGATIVE_FALLBACK: dict[str, tuple[float, dict[str, Any]]] = {}


def _set_tools_negative(
    playable: Playable, payload: dict[str, Any], ttl: int = _TOOLS_NEGATIVE_SECONDS
) -> None:
    """Record a bounded TTL negative-cache entry in Redis and a bounded local fallback."""
    key = _tools_negative_key(playable)
    expires_at = time.time() + max(1, int(ttl))
    entry = {**payload, "expires_at": expires_at}
    _cache_set(key, entry, max(1, int(ttl)))
    if len(_TOOLS_NEGATIVE_FALLBACK) >= _TOOLS_NEGATIVE_FALLBACK_MAX:
        now_ts = time.time()
        expired = [
            k for k, (exp, _) in _TOOLS_NEGATIVE_FALLBACK.items() if exp <= now_ts
        ]
        for k in expired:
            _TOOLS_NEGATIVE_FALLBACK.pop(k, None)
        if len(_TOOLS_NEGATIVE_FALLBACK) >= _TOOLS_NEGATIVE_FALLBACK_MAX:
            oldest_key = min(
                _TOOLS_NEGATIVE_FALLBACK,
                key=lambda k: _TOOLS_NEGATIVE_FALLBACK[k][0],
            )
            _TOOLS_NEGATIVE_FALLBACK.pop(oldest_key, None)
    _TOOLS_NEGATIVE_FALLBACK[key] = (expires_at, entry)


def _get_tools_negative(playable: Playable) -> dict[str, Any] | None:
    key = _tools_negative_key(playable)
    cached = _cache_get(key)
    if isinstance(cached, dict):
        return cached
    local = _TOOLS_NEGATIVE_FALLBACK.get(key)
    if local is not None:
        exp, entry = local
        if exp > time.time():
            return entry
        _TOOLS_NEGATIVE_FALLBACK.pop(key, None)
    return None


def _fetch_sandbox_tools(
    name: str,
    preview: SandboxPreview,
    token: str,
    fmt: str,
) -> tuple[int, bytes, str] | None:
    deadline = time.monotonic() + sum(_TOOLS_FETCH_TIMEOUT)
    upstream = None
    try:
        upstream = requests.get(
            target_url(preview.url, f"{name}/tools", f"format={fmt}"),
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                **preview.headers,
                "Authorization": f"Bearer {token}",
            },
            timeout=_TOOLS_FETCH_TIMEOUT,
            allow_redirects=False,
            stream=True,
        )
        # Stop at the cap instead of buffering whatever the sandbox sends.
        content = read_bounded_response(
            upstream,
            method="GET",
            max_bytes=MAX_RESPONSE_BYTES,
            deadline=deadline,
        )
    except (
        requests.RequestException,
        RelayResponseTooLargeError,
        RelayDeadlineExceededError,
        OSError,
        urllib3.exceptions.HTTPError,
        http.client.HTTPException,
    ):
        return None
    finally:
        _close_upstream(upstream)
    return (
        upstream.status_code,
        content,
        upstream.headers.get("Content-Type", "application/json"),
    )


def _warm_tools_cache(
    playable: Playable,
    name: str,
    preview: SandboxPreview,
    token: str,
    *,
    only: str | None = None,
) -> tuple[int, bytes, str] | None:
    """Fetch and cache the sandbox's `ListToolsOutput`. Returns the requested format's result."""
    target = only or "ors"
    fetched = _fetch_sandbox_tools(name, preview, token, target)
    if fetched is None:
        return None
    status, content, content_type = fetched
    if status != 200:
        _cache_set(
            _tools_negative_key(playable),
            {"kind": "unavailable"},
            _TOOLS_NEGATIVE_SECONDS,
        )
        return fetched
    _cache_set(_tools_cache_key(playable, target), content, _TOOLS_CACHE_SECONDS)
    for fmt in _TOOL_FORMATS:
        if fmt == target:
            continue
        other = _fetch_sandbox_tools(name, preview, token, fmt)
        if other is not None and other[0] == 200:
            _cache_set(_tools_cache_key(playable, fmt), other[1], _TOOLS_CACHE_SECONDS)
    return status, content, content_type


def _ready_session_for(request, playable: Playable) -> RlSession | None:
    qs = rl_scope(
        request,
        RlSession.no_workspace_objects.filter(
            state=RlSession.State.READY,
            test_evaluation__isnull=True,
        ),
        "locked_version__environment_id",
    )
    found: RlSession | None = None
    if playable.lock is not None:
        found = (
            qs.filter(locked_version_id=playable.lock.id)
            .order_by("-created_at")
            .first()
        )
    elif playable.suite_release is not None:
        found = (
            qs.filter(
                suite_release_id=playable.suite_release.id,
                locked_version__isnull=True,
            )
            .order_by("-created_at")
            .first()
        )
    return found


def _boot_failure_negative(exc: BaseException) -> dict[str, Any]:
    """The negative-cache entry for a discovery whose sandbox could not start: the
    session path's named error, terminal unless the refusal itself was retryable
    (a full organization, admissions paused), in which case the entry's lifetime is
    the backoff."""
    if isinstance(exc, HostedHarnessError):
        return {
            "kind": "failed",
            "code": exc.code,
            "message": exc.message,
            # A session's 410 is about that session; the environment's tools are
            # simply unavailable.
            "status": 503 if exc.status_code == 410 else exc.status_code,
            "retryable": bool(exc.retryable),
        }
    return {
        "kind": "failed",
        "code": "sandbox_start_failed",
        "message": "the environment's sandbox could not be started",
        "status": 503,
        "retryable": False,
    }


_ENDED_SESSION_CODES = frozenset(
    {"session_closed", "session_expired", "session_cancelled"}
)


def _concerns_only_the_caller(playable: Playable, exc: BaseException) -> bool:
    """Whether a discovery's error is about the organization that started it and not about
    the environment: its credits or, on a release, the end of its own session. Such an
    error is never remembered, as the entry answers everyone who plays the environment."""
    if not isinstance(exc, HostedHarnessError):
        return False
    return exc.code == "out_of_credits" or (
        playable.lock is None and exc.code in _ENDED_SESSION_CODES
    )


def _cached_or_negative(playable: Playable, fmt: str) -> tuple[int, bytes, str] | None:
    cached = _cache_get(_tools_cache_key(playable, fmt))
    if isinstance(cached, (bytes, bytearray)):
        return 200, bytes(cached), "application/json"
    neg = _get_tools_negative(playable)
    if neg:
        if isinstance(neg, dict) and neg.get("kind") == "boot_failed":
            raise _refuse(
                str(neg.get("code") or "sandbox_boot_failed"),
                str(
                    neg.get("message")
                    or "the environment's sandbox could not boot; check runtime logs before retrying"
                ),
                502,
            )
        if isinstance(neg, dict) and neg.get("kind") == "timeout":
            remaining = max(
                1,
                min(
                    _TOOLS_NEGATIVE_SECONDS,
                    int(math.ceil(float(neg.get("expires_at", 0)) - time.time())),
                ),
            )
            resp = starting_response(
                retry_after=remaining,
                message="tool discovery timed out while the sandbox was starting",
            )
            return 503, resp.content, "application/json"
        if isinstance(neg, dict) and neg.get("kind") == "failed":
            raise HostedHarnessError(
                str(neg.get("code") or "sandbox_start_failed"),
                str(
                    neg.get("message")
                    or "the environment's sandbox could not be started"
                ),
                status_code=int(neg.get("status") or 503),
                retryable=bool(neg.get("retryable")),
            )
        raise _refuse(
            "tools_unavailable",
            "the environment's sandbox did not return a tool listing",
            502,
        )
    return None


def _discovery_lock_timeout() -> int:
    return int(
        math.ceil(
            float(_DISCOVERY_WAIT_SECONDS)
            + len(_TOOL_FORMATS) * sum(_TOOLS_FETCH_TIMEOUT)
            + 30
        )
    )


def _start_tools_discovery(
    base_key: str,
    *,
    locked_version_id: str | None,
    suite_release_id: str | None,
    organization_id: str | None,
    api_key_id: str | None,
) -> None:
    from temporalio.common import WorkflowIDConflictPolicy

    from simulate.tasks.rl_sessions import discover_rl_tools

    discover_rl_tools.apply_async(
        args=[locked_version_id, suite_release_id, organization_id, api_key_id],
        task_id=f"rl-tools-discovery-{base_key}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


def run_tools_discovery(
    *,
    locked_version_id: str | None = None,
    suite_release_id: str | None = None,
    organization_id: str | None = None,
    api_key_id: str | None = None,
) -> None:
    """Background worker for sessionless tool discovery: boots a temporary sandbox within
    the discovery budget, caches every tool format (or negative-caches on timeout/failure),
    and closes the discovery session."""
    from accounts.models import Organization
    from accounts.models.user import OrgApiKey

    if locked_version_id is not None:
        playable = Playable.of(
            HarnessLockedVersion.no_workspace_objects.get(id=locked_version_id)
        )
    elif suite_release_id is not None:
        playable = Playable.of_release(
            HarnessSuiteRelease.no_workspace_objects.get(id=suite_release_id)
        )
    else:
        return

    base_key = _tools_cache_base(playable)
    inflight_key = _tools_inflight_key(playable)
    wait_budget = float(_DISCOVERY_WAIT_SECONDS)
    lock_timeout = _discovery_lock_timeout()
    organization = (
        Organization.objects.get(id=organization_id)
        if organization_id is not None
        else (
            playable.lock.environment.organization
            if playable.lock is not None
            else None
        )
    )
    api_key = OrgApiKey.objects.filter(id=api_key_id).first() if api_key_id else None

    try:
        try:
            with get_distributed_lock_manager().lock(
                f"rl_tools_discovery_worker:{base_key}",
                timeout=lock_timeout,
                blocking=False,
            ):
                if _cache_get(
                    _tools_cache_key(playable, "ors")
                ) is not None or _cache_get(_tools_negative_key(playable)):
                    return
                session = None
                try:
                    session = open_session_for(
                        playable, organization=organization, api_key=api_key
                    )
                    try:
                        ready_now = ensure_booting(session)
                    except HostedHarnessError as exc:
                        if exc.code in {"rl_session_limit", "sandbox_capacity_full"}:
                            _cache_set(
                                _tools_negative_key(playable),
                                {
                                    "kind": "busy",
                                    "expires_at": time.time() + CAPACITY_RETRY_SECONDS,
                                },
                                CAPACITY_RETRY_SECONDS,
                            )
                            return
                        raise
                    if not ready_now:
                        ready = wait_for_boot(session, timeout=wait_budget)
                        if ready is None:
                            _cache_set(
                                _tools_negative_key(playable),
                                {
                                    "kind": "timeout",
                                    "expires_at": time.time() + _TOOLS_NEGATIVE_SECONDS,
                                },
                                _TOOLS_NEGATIVE_SECONDS,
                            )
                            return
                        session = ready
                    preview = _preview(session.provider_ref)
                    token = session.bearer()
                    warmed = _warm_tools_cache(playable, playable.name, preview, token)
                    if warmed is None or warmed[0] != 200:
                        _set_tools_negative(playable, {"kind": "unavailable"})
                except Exception as exc:  # noqa: BLE001 - terminal boot failure must negative-cache (OME-2209)
                    # A sandbox that could not start (provider unavailable, SDK missing,
                    # capacity, a failed boot) is remembered like a timeout, so the next
                    # GET answers with the named error instead of "starting" and does not
                    # boot again (OME-2209).
                    if not _concerns_only_the_caller(playable, exc):
                        _set_tools_negative(playable, _boot_failure_negative(exc))
                    if not isinstance(exc, HostedHarnessError):
                        logger.exception(
                            "rl_tools_discovery_boot_failed",
                            error_type=type(exc).__name__,
                        )
                    return
                finally:
                    if session is not None:
                        close_session(session)
        except LockAcquisitionError:
            return
    finally:
        _cache_delete(inflight_key)


def discover_tools(
    request, playable: Playable, fmt: str | None = None
) -> tuple[int, bytes, str]:
    """Return the sandbox's own ``ListToolsOutput`` for ``playable`` without requiring a caller session."""
    normalized = _normalize_tool_format(fmt)
    hit = _cached_or_negative(playable, normalized)
    if hit is not None:
        return hit

    live = _ready_session_for(request, playable)
    if live is not None:
        preview: SandboxPreview | None = None
        token = ""
        try:
            preview = _preview(live.provider_ref)
            token = live.bearer()
        except (
            HostedHarnessError,
            SandboxNotFoundError,
            requests.RequestException,
        ) as exc:
            logger.warning(
                "rl_tools_ready_session_preview_failed",
                session_id=str(live.id),
                error=str(exc),
            )
        if preview is not None:
            warmed = _warm_tools_cache(
                playable, playable.name, preview, token, only=normalized
            )
            if warmed is not None:
                if warmed[0] == 200:
                    return warmed
                raise _refuse(
                    "tools_unavailable",
                    "the environment's sandbox did not return a tool listing",
                    502,
                )

    inflight_key = _tools_inflight_key(playable)
    if _cache_get(inflight_key):
        resp = starting_response(message="tool discovery is still in progress")
        return 503, resp.content, "application/json"

    base_key = _tools_cache_base(playable)
    lock_name = f"rl_tools_discovery:{base_key}"
    try:
        with get_distributed_lock_manager().lock(
            lock_name,
            timeout=_TOOLS_DISPATCH_LOCK_TIMEOUT,
            blocking=False,
        ):
            hit = _cached_or_negative(playable, normalized)
            if hit is not None:
                return hit
            if _cache_get(inflight_key):
                resp = starting_response(
                    message="tool discovery is still in progress",
                )
                return 503, resp.content, "application/json"
            organization_id = (
                str(request_organization(request).id)
                if request is not None
                else (
                    str(playable.lock.environment.organization_id)
                    if playable.lock is not None
                    else None
                )
            )
            api_key = (
                getattr(request, "org_api_key", None) if request is not None else None
            )
            api_key_id = str(api_key.id) if api_key is not None else None
            if request is not None and organization_id is not None:
                # The caller's own refusal over credits, answered to the caller only.
                try:
                    require_rl_usage(playable.lock, organization_id)
                except HostedHarnessError:
                    raise
                except Exception as exc:  # noqa: BLE001 - the discovery checks usage again
                    logger.warning(
                        "rl_tools_usage_check_failed",
                        error_type=type(exc).__name__,
                    )
            _cache_set(inflight_key, 1, _discovery_lock_timeout())
            try:
                _start_tools_discovery(
                    base_key,
                    locked_version_id=(
                        str(playable.lock.id) if playable.lock is not None else None
                    ),
                    suite_release_id=(
                        str(playable.suite_release.id)
                        if playable.suite_release is not None
                        else None
                    ),
                    organization_id=organization_id,
                    api_key_id=api_key_id,
                )
            except Exception:
                _cache_delete(inflight_key)
                raise
            resp = starting_response(message="tool discovery is starting")
            return 503, resp.content, "application/json"
    except LockAcquisitionError:
        hit = _cached_or_negative(playable, normalized)
        if hit is not None:
            return hit
        resp = starting_response(
            message="tool discovery is still in progress",
        )
        return 503, resp.content, "application/json"


def starting_response(
    *,
    retry_after: int | None = None,
    message: str | None = None,
) -> HttpResponse:
    """The stock client's signal to keep retrying while a backend comes up."""
    effective_retry = (
        STARTING_RETRY_SECONDS if retry_after is None else max(1, int(retry_after))
    )
    body: dict[str, Any] = {
        "error": "session_starting",
        "message": message or "the session's sandbox is starting",
        "retryable": True,
    }
    if retry_after is not None:
        body["retry_after"] = effective_retry
    response = HttpResponse(
        json.dumps(body),
        status=503,
        content_type="application/json",
    )
    response["X-Backend-State"] = "starting"
    response["Retry-After"] = str(effective_retry)
    return response


def buffered_http_response(
    status: int, content: bytes, content_type: str
) -> HttpResponse:
    """Build an HttpResponse from a buffered sandbox relay with safe response headers."""
    response = HttpResponse(content, status=status, content_type=content_type)
    apply_relayed_response_headers(response, {})
    return response


def tools_http_response(status: int, content: bytes, content_type: str) -> HttpResponse:
    """Build an HttpResponse from ``discover_tools`` output, preserving 503 retry headers."""
    if status == 503:
        retry_after = STARTING_RETRY_SECONDS
        try:
            payload = json.loads(content)
            if isinstance(payload, dict) and isinstance(
                payload.get("retry_after"), int
            ):
                retry_after = max(1, payload["retry_after"])
        except (ValueError, TypeError):
            pass
        response = buffered_http_response(503, content, content_type)
        response["X-Backend-State"] = "starting"
        response["Retry-After"] = str(retry_after)
        return response
    return buffered_http_response(status, content, content_type)


def ensure_booting(session: RlSession) -> bool:
    """Start the session's sandbox once; True when it already serves. A sandbox starts only
    within the organization's plan and its cap on sandboxes held at once."""
    from simulate.models import SandboxSlot
    from simulate.services.sandbox_admission import (
        ACQUIRING_LEASE_SECONDS,
        acquire_platform_slot,
        pre_resolve_waiting_org_limits,
        release_slot,
    )

    if session.state == RlSession.State.READY:
        return True
    if session.state == RlSession.State.OPEN:
        require_admissions_open()
        require_rl_usage(session.locked_version, session.organization_id)
    org_limits = (
        pre_resolve_waiting_org_limits()
        if session.state == RlSession.State.OPEN
        else None
    )
    acquired_slot_id: str | None = None
    with transaction.atomic():
        if session.state == RlSession.State.OPEN:
            _lock_organization_claims(session.organization_id)
            _require_sandbox_capacity(session)
            slot = acquire_platform_slot(
                SandboxSlot.Kind.RL_SESSION,
                str(session.id),
                organization_id=session.organization_id,
                lease_seconds=ACQUIRING_LEASE_SECONDS,
                caller_enqueued_at=session.created_at,
                pre_resolved_org_limits=org_limits,
            )
            if slot is None:
                raise HostedHarnessError(
                    "sandbox_capacity_full",
                    f"Platform sandbox capacity is full; retry in {CAPACITY_RETRY_SECONDS} seconds.",
                    status_code=429,
                    retryable=True,
                )
            acquired_slot_id = str(slot.id)
        claimed = RlSession.no_workspace_objects.filter(
            id=session.id, state=RlSession.State.OPEN
        ).update(state=RlSession.State.STARTING, boot_started_at=timezone.now())
        if not claimed and acquired_slot_id:
            release_slot(acquired_slot_id, reason="already_claimed")
            acquired_slot_id = None
    if claimed:
        try:
            _start_boot(session.id)
        except Exception as exc:
            # Unclaimed, so the trainer's retry boots it; nothing was started to clean up.
            RlSession.no_workspace_objects.filter(
                id=session.id, state=RlSession.State.STARTING
            ).update(state=RlSession.State.OPEN, boot_started_at=None)
            if acquired_slot_id:
                release_slot(acquired_slot_id, reason="schedule_failed")
            logger.exception(
                "rl_session_boot_not_scheduled", session_id=str(session.id)
            )
            raise HostedHarnessError(
                "sandbox_start_unavailable",
                "the session's sandbox could not be started; retry",
                status_code=503,
                retryable=True,
            ) from exc
    return False


def _lock_organization_claims(organization_id) -> None:
    """Hold the organization's row until the caller's transaction ends, so its sandbox
    claims run one at a time: the count a claim checks is the count it adds to."""
    from accounts.models.organization import Organization

    list(
        Organization.objects.select_for_update(no_key=True)
        .filter(id=organization_id)
        .values_list("id", flat=True)
    )


def _require_sandbox_capacity(session: RlSession) -> None:
    """Refuse a claim past the organization's cap. Called with its claims locked
    (``_lock_organization_claims``), in the transaction that makes the claim."""
    # A place is held while its sandbox may stand: a live session (a lapsed one too, until the
    # sweep ends it), and an ended one until the sweep deletes its sandbox or, if its boot
    # recorded none yet, until that boot's limit has passed.
    now = timezone.now()
    boot_window = now - timedelta(seconds=BOOT_SECONDS)
    grace_seconds = max(
        0,
        int(
            getattr(
                settings,
                "RL_DELETE_CAPACITY_GRACE_SECONDS",
                DELETE_CAPACITY_GRACE_SECONDS,
            )
        ),
    )
    delete_grace_cutoff = now - timedelta(seconds=grace_seconds)
    held = (
        RlSession.no_workspace_objects.filter(organization_id=session.organization_id)
        .filter(
            Q(state__in=(RlSession.State.STARTING, RlSession.State.READY))
            | Q(
                state__in=_TERMINAL,
                sandbox_deleted_at__isnull=True,
            )
            & (
                (
                    ~Q(provider_ref="")
                    & (
                        Q(sandbox_delete_tried_at__isnull=True)
                        | Q(ended_at__isnull=True)
                        | Q(ended_at__gt=delete_grace_cutoff)
                    )
                )
                # A boot still running may yet make one; a failed boot kept none it made.
                | (
                    Q(boot_started_at__gt=boot_window)
                    & ~Q(state=RlSession.State.FAILED)
                )
            )
        )
        .count()
    )
    # Per organization; a deployment may set it (RL_MAX_LIVE_SANDBOXES), e.g. by plan.
    limit = int(
        getattr(settings, "RL_MAX_LIVE_SANDBOXES", MAX_LIVE_SANDBOXES_PER_ORGANIZATION)
    )
    if held >= limit:
        # Refused, not queued: the trainer asks again after Retry-After (the view sets it).
        raise HostedHarnessError(
            "rl_session_limit",
            f"Your organization's {limit} episode {'place is' if limit == 1 else 'places are'} "
            f"all in use; retry in {CAPACITY_RETRY_SECONDS} seconds or close one.",
            status_code=429,
            retryable=True,
        )


def _start_boot(session_id) -> None:
    from temporalio.common import WorkflowIDConflictPolicy

    from simulate.tasks.rl_sessions import boot_rl_session

    boot_rl_session.apply_async(
        args=[str(session_id)],
        task_id=f"rl-session-boot-{session_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


_TOOL_FORMATS = ("ors", "openai", "anthropic", "mcp")
_NO_ARGUMENTS: dict[str, Any] = {"type": "object", "properties": {}}
_PROVIDER_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")
_PROVIDER_NAME_MAX = 64
_TERMINAL_TOOL = "end_conversation"
_TERMINAL_DESCRIPTION = (
    "End the episode. Freezes it, grades the trial and returns the reward with finished=true. "
    "The message is not used: grading reads what happened in the world."
)
_SPEECH_TOOL = "say"
_SPEECH_DESCRIPTION = "Say something to the customer you are helping. Their answer comes back as the result."
_SPEECH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "message": {"type": "string", "description": "What to say to the customer."}
    },
    "required": ["message"],
}


def _terminal_tool_name(published: Iterable[str]) -> str:
    taken = set(published)
    name = _TERMINAL_TOOL
    while name in taken:
        name += "_"
    return name


def _provider_tool_names(names: Iterable[str]) -> dict[str, str]:
    """Port of ALK ``ors_adapter.provider_tool_names``."""
    unique = sorted(set(names))
    mapping: dict[str, str] = {
        name: name
        for name in unique
        if len(name) <= _PROVIDER_NAME_MAX and not _PROVIDER_NAME_RE.search(name)
    }
    for name in unique:
        if mapping.get(name) == name:
            continue
        base = _PROVIDER_NAME_RE.sub("_", name)[:_PROVIDER_NAME_MAX] or "tool"
        candidate, n = base, 1
        while candidate in mapping:
            n += 1
            suffix = f"_{n}"
            candidate = base[: _PROVIDER_NAME_MAX - len(suffix)] + suffix
        mapping[candidate] = name
    return mapping


def _in_format(
    name: str, description: str, schema: Mapping[str, Any], fmt: str
) -> dict[str, Any]:
    if fmt == "openai":
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": dict(schema),
            },
        }
    if fmt == "mcp":
        return {"name": name, "description": description, "inputSchema": dict(schema)}
    return {"name": name, "description": description, "input_schema": dict(schema)}


def tools_listing(playable: Playable, fmt: str | None = None) -> dict[str, Any]:
    """Pre-session tools listing for built locks matching ALK ``ors_adapter.tools_response``."""
    asked = (fmt or "ors").strip().lower()
    if asked not in _TOOL_FORMATS:
        raise HostedHarnessError(
            "invalid_tool_format",
            f"unknown tool format {asked!r}; supported formats: {', '.join(_TOOL_FORMATS)}",
            status_code=400,
        )
    if playable.built_lock is None:
        raise HostedHarnessError(
            "tools_not_cached",
            "Pre-session tools listing is only available for built locks.",
            status_code=409,
        )
    data = rl_built.published_tools(playable.built_lock)
    raw_tools = [dict(t) for t in data["tools"]]
    speech_name: str | None = data["speech_tool"] or None
    if speech_name:
        raw_tools.append(
            {
                "name": speech_name,
                "description": _SPEECH_DESCRIPTION,
                "input_schema": _SPEECH_SCHEMA,
            }
        )
    terminal_name: str = _terminal_tool_name(t["name"] for t in raw_tools)
    terminal: dict[str, Any] = {
        "name": terminal_name,
        "arg": None,
        "description": _TERMINAL_DESCRIPTION,
    }
    listing: dict[str, Any] = {"tools": raw_tools, "terminal_tool": terminal}
    if asked == "ors":
        return listing
    if asked == "mcp":
        shaped = [
            _in_format(t["name"], t["description"], t["input_schema"], asked)
            for t in raw_tools
        ]
        shaped.append(
            _in_format(terminal_name, _TERMINAL_DESCRIPTION, _NO_ARGUMENTS, asked)
        )
        return {"format": asked, "tools": shaped, "terminal_tool": terminal}
    provider = {
        real: alias
        for alias, real in _provider_tool_names(
            [*(t["name"] for t in raw_tools), terminal_name]
        ).items()
    }
    shaped = [
        _in_format(provider[t["name"]], t["description"], t["input_schema"], asked)
        for t in raw_tools
    ]
    shaped.append(
        _in_format(provider[terminal_name], _TERMINAL_DESCRIPTION, _NO_ARGUMENTS, asked)
    )
    return {
        "format": asked,
        "tools": shaped,
        "terminal_tool": {**terminal, "name": provider[terminal_name]},
    }


def tools_response(
    request,
    *,
    sid: str | None,
    env_name: str | None,
    fmt: str | None,
    accept: str = "*/*",
):
    """Serve ``GET /tools``: built locks answer from Platform before ``READY`` (falling
    back to base relay semantics for legacy built locks with a live session), while ready
    releases keep pure-relay answers until ``READY``, when both relay to the sandbox."""
    if sid:
        session = live_session(request, sid)
        playable = Playable.of_session(session)
        verify_session_environment(playable, env_name)
        verify_request_pin(request, playable)
        if session.state == RlSession.State.READY:
            from urllib.parse import urlencode

            return relay(
                session,
                "GET",
                f"{playable.name}/tools",
                b"",
                accept=accept,
                query=urlencode({"format": fmt}) if fmt else "",
            )
        if playable.built_lock is not None:
            try:
                return tools_listing(playable, fmt)
            except HostedHarnessError as exc:
                if exc.code != "tools_not_cached":
                    raise
        if session.state == RlSession.State.OPEN:
            raise HostedHarnessError(
                "episode_missing", "call /create first", status_code=400
            )
        return starting_response()
    # Resolve/pin first so bad env names (404) or X-Lock-Id mismatches (409)
    # surface before the missing-session 400 on ready releases.
    playable = resolve_playable(request, env_name)
    if playable.built_lock is None:
        live_session(request, "")
    return tools_listing(playable, fmt)


def _schedule_sandbox_delete(session_id) -> None:
    """Schedule an asynchronous per-session sandbox delete; fail-open so sweep still catches it."""
    try:
        from temporalio.common import WorkflowIDConflictPolicy

        from simulate.tasks.rl_sessions import delete_rl_session_sandbox

        delete_rl_session_sandbox.apply_async(
            args=[str(session_id)],
            task_id=f"rl-session-delete-{session_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except Exception:  # noqa: BLE001 - best-effort async dispatch; sweep_sessions retries
        logger.warning("rl_session_delete_schedule_failed", session_id=str(session_id))


def delete_session_sandbox(session_id) -> bool:
    """Delete an ended session's sandbox asynchronously, recording a failed attempt for sweep."""
    if _delete_sandbox(session_id, fetch_log=True, wait=False):
        return True
    RlSession.no_workspace_objects.filter(id=session_id).update(
        sandbox_delete_tried_at=timezone.now()
    )
    return False


def close_session(session: RlSession) -> None:
    """`/delete_session`: record closure and dispatch async sandbox deletion so capacity frees promptly."""
    from simulate.services.sandbox_ephemeral_key import revoke_ephemeral_sandbox_key

    if session.provider_ref:
        _drop_preview(session.provider_ref)
    RlSession.no_workspace_objects.filter(id=session.id, state__in=_LIVE).update(
        state=RlSession.State.CLOSED, ended_at=timezone.now()
    )
    revoke_ephemeral_sandbox_key(f"rl-session-{session.id}")
    _revoke_metering_key(session.id)
    if (
        session.finished_at is None
        and getattr(session, "test_evaluation_id", None) is None
        and str(getattr(session, "metering_gateway_key_id", "") or "")
    ):
        emit_interrupted_usage(session)
    if session.provider_ref:
        _schedule_sandbox_delete(session.id)


def _revoke_metering_key(session_id) -> None:
    """Revoke an ended session's own gateway key; a failure is logged and the sweep retries."""
    try:
        rl_gateway_metering.revoke_session_key(session_id)
    except Exception:  # noqa: BLE001 - best-effort key revoke; sweep retries any missed keys
        logger.exception("rl_metering_key_revoke_error", session_id=str(session_id))


def _is_session_starting(session: Any) -> bool:
    """True when the session is still STARTING, checking the live DB row when available."""
    if getattr(session, "state", None) == RlSession.State.STARTING:
        return True
    if not isinstance(session, RlSession) or not getattr(session, "id", None):
        return False
    try:
        live_state = (
            RlSession.no_workspace_objects.filter(id=session.id)
            .values_list("state", flat=True)
            .first()
        )
    except DatabaseError:
        return False
    return live_state == RlSession.State.STARTING


def _provider_delete_sandbox(
    provider: Any, provider_ref: str, *, session_id: Any, wait: bool
) -> bool:
    """Invoke provider sandbox deletion without touching Django ORM connections."""
    try:
        if not provider.delete(
            provider.get(provider_ref, request_timeout=15),
            timeout=120,
            wait=wait,
        ):
            return False
    except SandboxNotFoundError:
        release_slot = getattr(provider, "release_slot", None)
        if callable(release_slot):
            release_slot(provider_ref)
    except Exception:
        logger.exception("rl_session_sandbox_delete_failed", session_id=str(session_id))
        return False
    else:
        release_slot = getattr(provider, "release_slot", None)
        if callable(release_slot):
            release_slot(provider_ref)
    return True


def _finalize_deleted_sandbox(session: RlSession, *, emit_usage: bool = True) -> None:
    """Record sandbox deletion and release capacity on the main thread."""
    # RL test trials explicitly decide billing on stop/retry paths (waiving
    # _PlatformFault, _Ungraded, and release_removed in rl_test_trials.py).
    if (
        emit_usage
        and session.finished_at is None
        and getattr(session, "test_evaluation_id", None) is None
        and not _is_session_starting(session)
    ):
        emit_interrupted_usage(session)
    deleted_at = timezone.now()
    # A boot that is tried again has served nobody, and the session has one runtime charge:
    # it belongs to the sandbox that ends the session.
    if emit_usage and getattr(session, "test_evaluation_id", None) is None:
        _emit_rl_sandbox_runtime_events(session, deleted_at=deleted_at)
    _revoke_rl_ephemeral_gateway_key(session.id)
    _revoke_metering_key(session.id)
    RlSession.no_workspace_objects.filter(id=session.id).update(
        sandbox_deleted_at=deleted_at
    )
    from simulate.services.sandbox_admission import release_slot_by_provider_ref

    release_slot_by_provider_ref(session.provider_ref, reason="deleted")


def _delete_sandbox(
    session_id, *, fetch_log: bool = True, emit_usage: bool = True, wait: bool = True
) -> bool:
    """Delete a session's sandbox and record it. A failure records nothing, so the sweep
    retries; the session's own outcome is never touched here."""
    session = RlSession.no_workspace_objects.get(id=session_id)
    if session.provider_ref:
        _drop_preview(session.provider_ref)
    if not session.provider_ref or session.sandbox_deleted_at is not None:
        if (
            emit_usage
            and session.finished_at is None
            and getattr(session, "test_evaluation_id", None) is None
            and str(getattr(session, "metering_gateway_key_id", "") or "")
            and not _is_session_starting(session)
        ):
            emit_interrupted_usage(session)
        return True
    if (
        fetch_log
        and not getattr(session, "log_key", None)
        and getattr(session, "sandbox_session_id", None)
        and getattr(session, "test_evaluation_id", None) is None
    ):
        try:
            fetch_episode_log(session_id)
        except Exception:  # noqa: BLE001 - a failed log fetch never blocks sandbox deletion
            logger.warning(
                "rl_episode_log_pre_delete_failed", session_id=str(session_id)
            )
    provider = hosted_sandbox.get_sandbox_provider()
    if not _provider_delete_sandbox(
        provider, session.provider_ref, session_id=session_id, wait=wait
    ):
        return False
    _finalize_deleted_sandbox(session, emit_usage=emit_usage)
    return True


_DEFAULT_DELETE_SANDBOX = _delete_sandbox


def _boot_overdue(now) -> Q:
    return Q(
        state=RlSession.State.STARTING,
        boot_started_at__lte=now - timedelta(seconds=BOOT_SECONDS),
    )


def _end_lapsed(now, **scope) -> tuple[int, int]:
    """Fail sessions still starting past the boot's limit, then expire idle ones."""
    timed_out = RlSession.no_workspace_objects.filter(
        _boot_overdue(now), **scope
    ).update(state=RlSession.State.FAILED, failure=_BOOT_TIMED_OUT, ended_at=now)
    expired = RlSession.no_workspace_objects.filter(
        state__in=_LIVE, expires_at__lte=now, **scope
    ).update(state=RlSession.State.EXPIRED, ended_at=now)
    return timed_out, expired


def sweep_sessions() -> dict[str, int]:
    """End lapsed sessions, cancel those whose key was revoked or whose environment was
    unlocked or deleted, and delete every ended session's sandbox still standing."""
    timed_out, expired = _end_lapsed(timezone.now())
    # Every session is opened with a key, so one with none had its key hard-deleted.
    revoked = cancel_sessions(
        RlSession.no_workspace_objects.filter(
            Q(api_key__isnull=True)
            | Q(api_key__enabled=False)
            | Q(api_key__deleted=True)
        ),
        "key_revoked",
    )
    unlocked = cancel_sessions(
        RlSession.no_workspace_objects.filter(
            locked_version__unlocked_at__isnull=False
        ),
        "unlocked",
    )
    environment_deleted = cancel_sessions(
        RlSession.no_workspace_objects.filter(
            locked_version__environment__deleted=True
        ),
        "environment_deleted",
    )
    pending = list(
        RlSession.no_workspace_objects.filter(
            state__in=_TERMINAL, sandbox_deleted_at__isnull=True
        )
        .exclude(provider_ref="")
        # Never tried first, then the longest since a failed try: a delete that keeps failing
        # never holds back newer ones.
        .order_by(F("sandbox_delete_tried_at").asc(nulls_first=True), "ended_at")
        .values_list("id", flat=True)[:_SWEEP_BATCH]
    )
    keys_revoked, key_revoke_failures = rl_gateway_metering.revoke_ended_session_keys(
        _TERMINAL
    )
    deleted = 0
    if len(pending) > 1 and _delete_sandbox is _DEFAULT_DELETE_SANDBOX:
        sessions_by_id = {
            s.id: s for s in RlSession.no_workspace_objects.filter(id__in=pending)
        }
        to_delete: list[RlSession] = []
        for session_id in pending:
            session = sessions_by_id.get(session_id)
            if session is None:
                continue
            if session.provider_ref:
                _drop_preview(session.provider_ref)
            if not session.provider_ref or session.sandbox_deleted_at is not None:
                if (
                    session.finished_at is None
                    and getattr(session, "test_evaluation_id", None) is None
                    and str(getattr(session, "metering_gateway_key_id", "") or "")
                    and not _is_session_starting(session)
                ):
                    emit_interrupted_usage(session)
                deleted += 1
                continue
            to_delete.append(session)
        if to_delete:
            provider = hosted_sandbox.get_sandbox_provider()
            workers = max(1, min(len(to_delete), _SWEEP_DELETE_WORKERS))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    (
                        session,
                        pool.submit(
                            _provider_delete_sandbox,
                            provider,
                            session.provider_ref,
                            session_id=session.id,
                            wait=False,
                        ),
                    )
                    for session in to_delete
                ]
                for session, future in futures:
                    ok = False
                    try:
                        ok = bool(future.result())
                    except Exception:
                        logger.exception(
                            "rl_session_sandbox_delete_failed",
                            session_id=str(session.id),
                        )
                    if ok:
                        _finalize_deleted_sandbox(session)
                        deleted += 1
                    else:
                        RlSession.no_workspace_objects.filter(id=session.id).update(
                            sandbox_delete_tried_at=timezone.now()
                        )
    else:
        for session_id in pending:
            if _delete_sandbox(session_id, fetch_log=False, wait=False):
                deleted += 1
            else:
                RlSession.no_workspace_objects.filter(id=session_id).update(
                    sandbox_delete_tried_at=timezone.now()
                )
    unsettled_metered = list(
        RlSession.no_workspace_objects.filter(
            state__in=(RlSession.State.CLOSED, RlSession.State.EXPIRED),
            finished_at__isnull=True,
            metering_settled_at__isnull=True,
            test_evaluation_id__isnull=True,
        )
        .exclude(metering_gateway_key_id="")
        .exclude(cancel_reason__in=_SERVER_PLATFORM_CANCEL_REASONS)
        .exclude(Q(failure__code__isnull=False) & ~Q(failure__code=""))
        .exclude(id__in=pending)
        .order_by("ended_at")[:_SWEEP_BATCH]
    )
    for unsettled in unsettled_metered:
        emit_interrupted_usage(unsettled)
    try:
        _revoke_ended_rl_ephemeral_gateway_keys()
    except Exception:  # noqa: BLE001 - best-effort key sweep; next pass retries
        logger.exception("rl_ephemeral_key_sweep_error")
    return {
        "boot_timeouts": timed_out,
        "expired": expired,
        "cancelled_key_revoked": revoked,
        "cancelled_unlocked": unlocked,
        "cancelled_environment_deleted": environment_deleted,
        "sandboxes_deleted": deleted,
        "delete_failures": len(pending) - deleted,
        "metering_keys_revoked": keys_revoked,
        "metering_key_revoke_failures": key_revoke_failures,
    }


# --- booting a sandbox for a session -----------------------------------------------------


def _release_archives(playable: Playable) -> list[tuple[str, bytes]]:
    """The two sealed releases a session plays, each with the directory (or root archive
    filename for bench releases) it lands in under BUNDLE_ROOT."""
    from simulate.services.harness_releases import _download

    environment, suite = playable.environment_release, playable.suite_release
    if environment.parent_id is not None or suite.environment_id != environment.id:
        # The sandbox loads one environment release and a suite proved against it.
        raise _refuse(
            "environment_not_stageable",
            "This lock's releases extend another release, which training can't stage yet.",
            409,
        )
    if playable.is_bench:
        return [
            ("environment_release.tar.gz", _download(environment.object_key)),
            ("suite_release.tar.gz", _download(suite.object_key)),
        ]
    return [
        ("environment", _download(environment.object_key)),
        ("suite", _download(suite.object_key)),
    ]


def _staged_archives(playable: Playable) -> list[tuple[str, str, bytes]]:
    """What the sandbox unpacks to serve a lock, each as (part, directory under BUNDLE_ROOT,
    tar.gz). A built lock's authoring tree is BUNDLE_ROOT itself, and its source archive is
    rooted at `source/`. A bench release stages its two archives as root files."""
    built = playable.built_lock
    if built is not None:
        return [(part, "", body) for part, body in rl_built.staged_archives(built)]
    if not playable.servable:
        raise rl_built.not_built()
    if playable.is_bench:
        return [(part, "", body) for part, body in _release_archives(playable)]
    return [(part, part, body) for part, body in _release_archives(playable)]


class _BootTimedOut(HostedHarnessError):
    """The sandbox came up but its server never answered in time: the one boot failure
    worth a second sandbox. A refusal to serve is an answer, and is never retried."""


def _wait_until_up(preview) -> dict[str, Any]:
    deadline = time.monotonic() + _READY_TIMEOUT_SECONDS
    while True:
        try:
            response = requests.get(
                target_url(preview.url, "health", ""),
                headers=dict(preview.headers),
                timeout=5,
            )
            if response.status_code == 200:
                payload = response.json()
                return payload if isinstance(payload, dict) else {}
        except (requests.RequestException, ValueError):
            pass
        if time.monotonic() > deadline:
            raise _BootTimedOut(
                "sandbox_not_ready",
                "the session's sandbox did not start",
                status_code=503,
            )
        time.sleep(1)


def _sse_task_id(body: str) -> str:
    """The data of the `task_id` event, which ORS sends raw, never JSON-encoded."""
    event = None
    for line in body.splitlines():
        if line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("data:") and event == "task_id":
            return line[len("data:") :].strip()
    raise ValueError("the sandbox's create_session carried no task_id")


def _is_retryable_boot_error(exc: Exception, *, has_provider_ref: bool) -> bool:
    """Whether a boot failure is transient and safe to retry without leaking a sandbox."""
    if isinstance(exc, _BootTimedOut):
        return True
    if isinstance(
        exc,
        (
            hosted_sandbox.SandboxProviderConfigurationError,
            SandboxNotFoundError,
            HostedHarnessError,
        ),
    ):
        return False
    if isinstance(exc, hosted_sandbox.SandboxProviderError):
        if exc.status_code in (429, 503):
            return True
        if exc.status_code is not None and exc.status_code >= 500:
            return has_provider_ref
        return False
    if isinstance(exc, (requests.Timeout, requests.ConnectionError, TimeoutError)):
        # Client-side create timeouts before provider_ref is recorded cannot be cleaned up
        # because the provider has no list-by-label lookup.
        return has_provider_ref
    return False


def boot(session_id) -> None:
    """Start the session's sandbox, stage its lock's releases and ask it to serve them. On
    any failure the session records a public code and its sandbox is deleted."""
    from simulate.models import SandboxSlot
    from simulate.services.sandbox_admission import release_acquiring_slot

    session = None
    try:
        try:
            provider = hosted_sandbox.get_sandbox_provider()
            max_attempts = 1 + len(_TRANSIENT_BOOT_BACKOFF_SECONDS)
            for attempt in range(max_attempts):
                session = RlSession.no_workspace_objects.select_related(
                    "locked_version__environment",
                    "locked_version__environment_version",
                    "locked_version__suite_version",
                    "environment_release",
                    "suite_release__environment",
                ).get(id=session_id)
                try:
                    _boot(session, provider)
                    break
                except Exception as exc:
                    if attempt >= len(_TRANSIENT_BOOT_BACKOFF_SECONDS):
                        raise
                    current = (
                        RlSession.no_workspace_objects.filter(
                            id=session_id, state=RlSession.State.STARTING
                        )
                        .values("provider_ref", "boot_started_at")
                        .first()
                    )
                    if current is None or current["boot_started_at"] is None:
                        raise
                    has_provider_ref = bool(current["provider_ref"])
                    if not _is_retryable_boot_error(
                        exc, has_provider_ref=has_provider_ref
                    ):
                        raise
                    backoff = _TRANSIENT_BOOT_BACKOFF_SECONDS[attempt]
                    remaining = (
                        BOOT_SECONDS
                        - (timezone.now() - current["boot_started_at"]).total_seconds()
                    )
                    needed = backoff + _READY_TIMEOUT_SECONDS + 60
                    if remaining < needed:
                        logger.warning(
                            "rl_session_boot_retry_skipped_budget",
                            session_id=str(session_id),
                            attempt=attempt + 1,
                            remaining=remaining,
                            needed=needed,
                        )
                        raise
                    logger.warning(
                        "rl_session_boot_retry",
                        session_id=str(session_id),
                        attempt=attempt + 1,
                        error_type=type(exc).__name__,
                    )
                    if not _forget_sandbox_for_retry(session_id):
                        raise
                    time.sleep(backoff)
        except Exception as exc:
            # A boot that failed after exhausting retries (or with a non-retryable error)
            # records its failure code and cleans up any sandbox.
            public = (
                exc
                if isinstance(exc, HostedHarnessError)
                else _refuse(
                    "sandbox_start_failed",
                    "the session's sandbox could not be started",
                    503,
                )
            )
            if not isinstance(exc, HostedHarnessError):
                logger.exception("rl_session_boot_failed", session_id=str(session_id))
            failure: dict[str, Any] = {"code": public.code, "message": public.message}
            # Of the last try: each has its own sandbox, and its own `session` object.
            if not getattr(session, "asked_to_serve", False):
                failure[_FAILED_BEFORE_SERVE] = True
            RlSession.no_workspace_objects.filter(
                id=session_id, state=RlSession.State.STARTING
            ).update(
                state=RlSession.State.FAILED,
                failure=failure,
                ended_at=timezone.now(),
            )
            _delete_sandbox(session_id)
    finally:
        release_acquiring_slot(
            SandboxSlot.Kind.RL_SESSION, str(session_id), reason="boot_exited"
        )


def _forget_sandbox_for_retry(session_id) -> bool:
    """Delete a still-starting session's sandbox and clear it from the session, so a
    retry can make its own. False when it could not be deleted, or the session is no
    longer starting (then there is nothing to retry)."""
    from simulate.services.sandbox_admission import release_slot_by_provider_ref

    old_ref = (
        RlSession.no_workspace_objects.filter(id=session_id)
        .values_list("provider_ref", flat=True)
        .first()
        or ""
    )
    if not _delete_sandbox(session_id, emit_usage=False):
        return False
    with transaction.atomic():
        cleared = bool(
            RlSession.no_workspace_objects.filter(
                id=session_id, state=RlSession.State.STARTING
            ).update(provider_ref="", sandbox_deleted_at=None)
        )
        if cleared and old_ref:
            release_slot_by_provider_ref(old_ref, reason="boot_timeout_retry")
        return cleared


def _boot(
    session_or_id: RlSession | uuid.UUID | str,
    provider: hosted_sandbox.SandboxRuntimeProvider | None = None,
) -> None:
    if isinstance(session_or_id, (str, uuid.UUID)):
        session: RlSession = RlSession.no_workspace_objects.select_related(
            "locked_version__environment",
            "locked_version__environment_version",
            "locked_version__suite_version",
            "environment_release",
            "suite_release__environment",
        ).get(id=session_or_id)
    else:
        session = session_or_id
    if provider is None:
        provider = hosted_sandbox.get_sandbox_provider()
    from simulate.services.browser_sites import browser_sites_at_pin
    from simulate.services.browser_surface import (
        detect_surface_kind,
        effective_surface_metadata,
        surface_summary_from_metadata,
    )
    from simulate.services.hosted_harness_gateway import (
        _CHAT_RUNTIME_PATH,
        _SIMULATOR_SECRETS_PATH,
        MODEL_ROUTING_EXPORTS,
        _alk_source_overlay,
        _platform_simulator_material,
        _resolved_egress_domains,
        _surface_launch_labels,
        _validate_resolved_egress_domains,
    )

    if session.state != RlSession.State.STARTING or session.provider_ref:
        return  # Ended meanwhile, or a replayed boot: one sandbox per session.
    import random

    from simulate.models import SandboxSlot
    from simulate.services.hosted_sandbox import SandboxCapacityError
    from simulate.services.sandbox_admission import (
        ACQUIRING_LEASE_SECONDS,
        acquire_platform_slot,
        activate_slot,
        refresh_acquiring_lease,
        release_slot,
        set_provider_cooldown,
        slot_lease_heartbeat,
    )

    existing_slot = SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.RL_SESSION,
        owner_id=str(session.id),
        state=SandboxSlot.State.ACQUIRING,
    ).first()
    if existing_slot is not None:
        refresh_acquiring_lease(existing_slot.id, ttl_seconds=ACQUIRING_LEASE_SECONDS)
    slot_ref: dict[str, Any] = {
        "id": existing_slot.id if existing_slot is not None else None
    }
    with slot_lease_heartbeat(
        lambda: slot_ref["id"],
        acquiring=True,
        lease_seconds=ACQUIRING_LEASE_SECONDS,
    ):
        playable = Playable.of_session(session)
        name = playable.name
        staged = _staged_archives(playable)
        # Resolved before a sandbox exists, so a secret that cannot be read starts none.
        built_lock = playable.built_lock
        boot_bundle_digest = (
            rl_built.active_bundle_identity(built_lock)[0]
            if built_lock is not None
            else None
        )
        secrets = rl_built.serve_secrets(built_lock) if built_lock is not None else {}
        from simulate.services import rl_corpora

        corpus_grant_bundle = rl_corpora.read_grant(
            playable,
            ttl_seconds=_session_ttl_seconds(),
            organization=session.organization,
        )
        token = session.bearer()
        simulator_env = rl_gateway_metering.bind_session_key(
            session, _platform_simulator_material()
        )
        if getattr(session, "metering_gateway_key_id", ""):
            simulator_env["AGENTCC_SESSION_ID"] = str(session.id)
        else:
            _bind_rl_ephemeral_gateway_key(session, simulator_env)
        try:
            # A ready environment has no job of the organization's: no customer egress of its own.
            from simulate.services.hosted_harness import authored_contract_data

            env_payload = (
                playable.lock.environment.payload if playable.lock is not None else {}
            )
            env_contract = (
                authored_contract_data(playable.lock.environment)
                if playable.lock is not None
                else {}
            )
            allowed_domains = _resolved_egress_domains(
                env_payload,
                {},
                simulator_env,
                browser_sites=browser_sites_at_pin(env_payload),
            )
            if corpus_grant_bundle is not None:
                allowed_domains = set(allowed_domains) | set(
                    corpus_grant_bundle["egress_hosts"]
                )
            _validate_resolved_egress_domains(
                allowed_domains, max_domains=provider.max_egress_domains
            )
            surface_kind = detect_surface_kind(
                env_payload, contract=env_contract, is_payload=True
            )
            surface_meta = effective_surface_metadata(env_payload)
            surface_summary = (
                surface_summary_from_metadata(surface_meta, contract=env_contract)
                if surface_kind is not None
                else None
            )

            spec = SandboxLaunchSpec(
                # The same size hosted runs get, so a Daytona sandbox matches production's E2B one.
                cpu_units=int(getattr(settings, "ALK_E2B_TEMPLATE_CPU_UNITS", 4)),
                memory_mb=int(getattr(settings, "ALK_E2B_TEMPLATE_MEMORY_MB", 8192)),
                disk_gb=int(getattr(settings, "ALK_E2B_TEMPLATE_DISK_GB", 10)),
                ttl_seconds=_session_ttl_seconds(),
                os_user=str(
                    getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control")
                ),
                labels={
                    "futureagi.rl_session": str(session.id),
                    **_surface_launch_labels(env_payload, contract=env_contract),
                },
                allowed_domains=tuple(sorted(allowed_domains)),
                unrestricted_egress=bool(
                    getattr(settings, "ALK_HOSTED_EGRESS_UNRESTRICTED", False)
                ),
            )
            boot_deadline = time.monotonic() + BOOT_SECONDS
            rate_limit_attempt = 0
            sandbox = None
            slot = None
            while True:
                slot = SandboxSlot.no_workspace_objects.filter(
                    kind=SandboxSlot.Kind.RL_SESSION,
                    owner_id=str(session.id),
                    state=SandboxSlot.State.ACQUIRING,
                ).first()
                if slot is None:
                    slot = acquire_platform_slot(
                        SandboxSlot.Kind.RL_SESSION,
                        str(session.id),
                        organization_id=session.organization_id,
                        lease_seconds=ACQUIRING_LEASE_SECONDS,
                        caller_enqueued_at=session.created_at,
                    )
                    if slot is None:
                        slot_ref["id"] = None
                        if time.monotonic() + 15 >= boot_deadline:
                            raise _BootTimedOut(
                                "sandbox_capacity_unavailable",
                                "sandbox capacity unavailable during RL boot",
                                status_code=503,
                            )
                        time.sleep(random.uniform(3.0, 8.0))
                        continue
                slot_ref["id"] = slot.id
                refresh_acquiring_lease(slot.id, ttl_seconds=ACQUIRING_LEASE_SECONDS)
                try:
                    sandbox = provider.create(
                        spec, timeout=provider.create_timeout_seconds
                    )
                    break
                except SandboxCapacityError as exc:
                    retry_after = float(exc.retry_after_seconds or 5.0)
                    slot_ref["id"] = None
                    if exc.unverified_sandbox_id:
                        activate_slot(
                            slot.id,
                            provider_ref=exc.unverified_sandbox_id,
                            ttl_seconds=_session_ttl_seconds(),
                            kind=SandboxSlot.Kind.RL_SESSION,
                            owner_id=str(session.id),
                            organization_id=session.organization_id,
                        )
                    else:
                        release_slot(slot.id, reason="rate_limited")
                    set_provider_cooldown(retry_after)
                    rate_limit_attempt += 1
                    floor = max(
                        min(5.0 * (2 ** min(rate_limit_attempt - 1, 3)), 60.0),
                        retry_after,
                    )
                    delay = random.uniform(floor * 0.5, floor)
                    if time.monotonic() + delay >= boot_deadline:
                        raise _BootTimedOut(
                            "sandbox_provider_rate_limited",
                            "provider rate limited during RL boot",
                            status_code=503,
                        ) from exc
                    time.sleep(delay)
                    continue
                except Exception as exc:
                    unverified_id = getattr(exc, "unverified_sandbox_id", None)
                    slot_ref["id"] = None
                    if unverified_id:
                        activate_slot(
                            slot.id,
                            provider_ref=unverified_id,
                            ttl_seconds=_session_ttl_seconds(),
                            kind=SandboxSlot.Kind.RL_SESSION,
                            owner_id=str(session.id),
                            organization_id=session.organization_id,
                        )
                    else:
                        release_slot(slot.id, reason="create_failed")
                    raise
            slot_ref["id"] = None
            activate_slot(
                slot.id,
                provider_ref=str(sandbox.id),
                ttl_seconds=_session_ttl_seconds(),
                kind=SandboxSlot.Kind.RL_SESSION,
                owner_id=str(session.id),
                organization_id=session.organization_id,
            )
        except Exception:
            _revoke_rl_ephemeral_gateway_key(session.id)
            _revoke_metering_key(session.id)
            raise
    # Recorded at once, so a crash from here on still leaves the sweep a sandbox to delete.
    RlSession.no_workspace_objects.filter(id=session.id).update(
        provider_ref=str(sandbox.id)
    )
    for part, _directory, body in staged:
        upload_name = (
            f"/work/rl-{part}"
            if part.endswith(".tar.gz")
            else f"/work/rl-{part}.tar.gz"
        )
        sandbox.fs.upload_file(body, upload_name)
    sandbox.fs.upload_file(
        json.dumps(simulator_env, sort_keys=True, separators=(",", ":")).encode(),
        _SIMULATOR_SECRETS_PATH,
    )
    overlay = _alk_source_overlay()
    if overlay is not None:
        sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")
    prepared = sandbox.process.exec(
        "".join(
            (
                f"mkdir -p {BUNDLE_ROOT} && "
                f"mv /work/rl-{part} {BUNDLE_ROOT}/{part} && "
                f"chmod 0600 {BUNDLE_ROOT}/{part} && "
                if part.endswith(".tar.gz")
                else f"mkdir -p {BUNDLE_ROOT}/{directory} && "
                f"tar -xzf /work/rl-{part}.tar.gz -C {BUNDLE_ROOT}/{directory} && "
                f"rm /work/rl-{part}.tar.gz && "
            )
            for part, directory, _body in staged
        )
        + (
            "mkdir -p /work/alk-src && tar -xzf /work/alk-src.tar.gz -C /work/alk-src && "
            "rm /work/alk-src.tar.gz && "
            if overlay is not None
            else ""
        )
        + f"chown -R svc-control:svc-control {SANDBOX_ROOT} && "
        f"chmod 0600 {_SIMULATOR_SECRETS_PATH}",
        timeout=120,
    )
    if prepared.exit_code:
        raise _refuse(
            "sandbox_stage_failed", "the locked environment could not be staged", 503
        )
    server_env = {
        key: value
        for key, value in simulator_env.items()
        if key in MODEL_ROUTING_EXPORTS
    }
    server_env.update(
        {
            "PATH": _CHAT_RUNTIME_PATH,
            # In the environment, never on a command line a process listing shows.
            "ALK_SANDBOX_TOKEN": token,
            "ALK_SANDBOX_HOST": "0.0.0.0",
            "ALK_SANDBOX_PORT": str(SANDBOX_PORT),
            "ALK_SANDBOX_ROOT": SANDBOX_ROOT,
            # Without it the server has no /rl/serve and no trainer routes at all.
            "ALK_SANDBOX_RL_SERVE": "1",
            "AGENTCC_SESSION_ID": str(session.id),
        }
    )
    if overlay is not None:
        server_env["PYTHONPATH"] = "/work/alk-src"
    sandbox.process.create_session(_SERVER_SESSION)
    require_isolation = bool(getattr(settings, "RL_SESSION_REQUIRE_ISOLATION", False))
    try:
        sandbox.process.execute_session_command(
            _SERVER_SESSION,
            SandboxCommandRequest(
                command=SERVER_COMMAND,
                env=server_env,
                run_async=True,
                suppress_input_echo=True,
                steps=(SandboxCommandStep(SERVER_COMMAND, harness=True),),
                require_isolation=require_isolation,
            ),
        )
    except SandboxIsolationUnavailable as exc:
        logger.error(
            "rl_session_isolation_unavailable",
            session_id=str(session.id),
            provider=getattr(provider, "name", settings.HOSTED_SANDBOX_PROVIDER),
            hint=_ISOLATION_OPERATOR_HINT,
            exc_info=exc,
        )
        raise _refuse(SANDBOX_ISOLATION_UNAVAILABLE, ISOLATION_MESSAGE, 503) from exc
    preview = provider.create_preview_url(
        sandbox, SANDBOX_PORT, expires_in_seconds=_session_ttl_seconds()
    )
    health = _wait_until_up(preview)
    isolation = health.get("isolation")
    # Older templates with the isolation marker grant ambient capabilities to a harness=True
    # command; an older server that omits "isolation" from /health never drops them, so refuse
    # even when require_isolation=False.
    if isolation not in ("per_user", "fixed_user") or (
        require_isolation and isolation != "per_user"
    ):
        logger.error(
            "rl_session_isolation_unavailable",
            session_id=str(session.id),
            provider=getattr(provider, "name", settings.HOSTED_SANDBOX_PROVIDER),
            isolation=isolation,
            require_isolation=require_isolation,
            hint=_ISOLATION_OPERATOR_HINT,
        )
        raise _refuse(SANDBOX_ISOLATION_UNAVAILABLE, ISOLATION_MESSAGE, 503)
    if isolation != "per_user":
        logger.warning(
            "rl_session_unisolated",
            session_id=str(session.id),
            isolation=isolation,
            provider=getattr(provider, "name", settings.HOSTED_SANDBOX_PROVIDER),
        )
    logger.info(
        "rl_session_booted",
        session_id=str(session.id),
        isolation=isolation,
        provider=getattr(provider, "name", settings.HOSTED_SANDBOX_PROVIDER),
    )
    headers = {**preview.headers, "Authorization": f"Bearer {token}"}
    built = built_lock is not None
    cua_serve_fields: dict[str, Any] = {}
    if surface_kind in ("browser", "desktop"):
        cua_serve_fields["surface"] = surface_kind
        if not built:
            allowed_sites = browser_sites_at_pin(env_payload)
            if allowed_sites:
                cua_serve_fields["browser_sites"] = list(allowed_sites)
        if surface_kind == "desktop":
            vp = (surface_summary or {}).get("viewport") or {
                "width": 1280,
                "height": 800,
            }
            cua_serve_fields["desktop_environment"] = {
                "enabled": True,
                "width": int(vp.get("width", 1280)),
                "height": int(vp.get("height", 800)),
            }
    # For `boot`, on this object only: a failure from here on can be the environment's own.
    session.asked_to_serve = True  # type: ignore[attr-defined]
    served = requests.post(
        target_url(preview.url, "rl/serve", ""),
        json={
            "environment": name,
            "bundle_root": BUNDLE_ROOT,
            "roster": playable.serve_roster(),
            **({"lanes": BUILT_LANES} if built else {}),
            **({"secrets": secrets} if secrets else {}),
            **(
                {"corpus": corpus_grant_bundle["grant"]}
                if corpus_grant_bundle is not None
                else {}
            ),
            **cua_serve_fields,
        },
        headers=headers,
        # A built environment starts its world first: its database, and the agent's own build.
        timeout=(10.0, BUILT_SERVE_SECONDS if built else 120.0),
    )
    # A fresh sandbox serves once, so its 409 "already serving" is never ours to accept.
    served_body: dict = {}
    if served.status_code == 200:
        try:
            parsed = served.json()
        except ValueError:
            parsed = {}
        if isinstance(parsed, dict):
            served_body = parsed
    if served.status_code != 200 or served_body.get("environment") != name:
        from simulate.services.hosted_harness_diagnostics import (
            _redact,
            _secret_fragments,
        )

        # A refusal may quote the request, which carried secret values: redacted whole,
        # before the cut, so no secret's prefix survives it.
        redact_inputs: list[str] = [one["value"] for one in secrets.values()]
        if corpus_grant_bundle is not None:
            redact_inputs.extend(corpus_grant_bundle["redact_values"])
        detail = _redact(served.text, _secret_fragments(redact_inputs))
        logger.warning(
            "rl_serve_refused",
            session_id=str(session.id),
            status=served.status_code,
            # The head names what failed; a process's last output, the why, is the tail.
            detail=detail
            if len(detail) <= 1500
            else f"{detail[:300]} … {detail[-1200:]}",
        )
        raise _refuse(
            "sandbox_serve_failed", "the sandbox could not serve this lock", 503
        )
    if built_lock is not None:
        unserved = served_body.get("unserved") or {}
        rl_built.remember_unserved(
            built_lock, unserved, bundle_digest=boot_bundle_digest
        )
        if unserved:
            logger.info(
                "rl_built_scenarios_not_served",
                session_id=str(session.id),
                unserved=unserved,
            )
    served_speech_tool = served_body.get("speech_tool")
    if isinstance(served_speech_tool, str) and served_speech_tool:
        RlSession.no_workspace_objects.filter(id=session.id).update(
            speech_tool=served_speech_tool
        )
    opened = requests.post(
        target_url(preview.url, "create_session", ""),
        headers=headers,
        timeout=(10.0, 30.0),
    )
    opened.raise_for_status()
    now = timezone.now()
    # Only a session still starting becomes ready; one that ended meanwhile keeps its
    # outcome, and the sweep deletes the sandbox recorded above.
    RlSession.no_workspace_objects.filter(
        id=session.id, state=RlSession.State.STARTING
    ).update(
        state=RlSession.State.READY,
        sandbox_session_id=_sse_task_id(opened.text),
        last_seen_at=now,
        expires_at=now + timedelta(seconds=IDLE_SECONDS),
    )


# --- relaying to the session's sandbox ---------------------------------------------------


_ALK_ERROR_INSPECT_MAX_BYTES = 64 * 1024


def _inspect_alk_ors_error(upstream: requests.Response) -> tuple[bool, bytes, bool]:
    """Inspect a 503/504 response without mutating ``upstream`` private attributes.

    Returns ``(is_alk_error, pre_read_bytes, stream_eof)`` so streaming callers can replay
    any already-read bytes (including when giving up past the 64 KiB cap) without loss.
    """
    if upstream.headers.get("X-ORS-Server") == "alk":
        return True, b"", False
    content_type = (
        (upstream.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    )
    if content_type != "application/json" and not content_type.endswith("+json"):
        return False, b"", False
    raw_len = upstream.headers.get("Content-Length")
    if raw_len is not None:
        try:
            if int(raw_len) > _ALK_ERROR_INSPECT_MAX_BYTES:
                return False, b"", False
        except ValueError:
            pass
    pre_read = b""
    stream_eof = False
    try:
        if getattr(upstream, "_content_consumed", False) or not hasattr(
            upstream, "iter_content"
        ):
            raw = getattr(upstream, "content", b"") or b""
            if len(raw) > _ALK_ERROR_INSPECT_MAX_BYTES:
                return False, b"", False
        else:
            chunks: list[bytes] = []
            total = 0
            for chunk in upstream.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total > _ALK_ERROR_INSPECT_MAX_BYTES:
                    return False, b"".join(chunks), False
            raw = b"".join(chunks)
            pre_read = raw
            stream_eof = True
        body = json.loads(raw)
    except Exception:  # noqa: BLE001 - treat unreadable JSON as edge error
        return False, pre_read, stream_eof
    if not isinstance(body, dict) or "detail" not in body:
        return False, pre_read, stream_eof
    detail = body["detail"]
    if isinstance(detail, str):
        return bool(_ALK_DETAIL_RE.match(detail)), pre_read, stream_eof
    return isinstance(detail, dict) and "error" in detail, pre_read, stream_eof


def _is_alk_ors_error(upstream: requests.Response) -> bool:
    """Whether a 503/504 came from ALK's own sandbox server rather than the provider edge."""
    is_alk, _, _ = _inspect_alk_ors_error(upstream)
    return is_alk


def _send_upstream(
    session: RlSession,
    method: str,
    path: str,
    body: bytes,
    *,
    stream: bool,
    accept: str = "*/*",
    query: str = "",
) -> tuple[requests.Response, bytes, bool]:
    """One call to the session's sandbox. Only the protocol's own headers go upstream: the
    trainer's API key and cookies never leave Platform."""
    if len(body) > MAX_REQUEST_BYTES:
        raise _refuse("request_too_large", "request body is too large", 413)
    try:
        preview = _preview(session.provider_ref)
        upstream = requests.request(
            method,
            target_url(preview.url, path, query),
            headers={
                "Accept": accept,
                "Accept-Encoding": "identity",
                "Content-Type": "application/json",
                "X-Session-ID": session.sandbox_session_id,
                **preview.headers,
                "Authorization": f"Bearer {session.bearer()}",
            },
            data=body,
            timeout=_RELAY_TIMEOUT,
            stream=stream,
            allow_redirects=False,
        )
    except HostedHarnessError:
        raise
    except Exception as exc:
        logger.warning(
            "rl_relay_failed",
            session_id=str(session.id),
            error_type=type(exc).__name__,
            error=str(exc),
        )
        _drop_preview(session.provider_ref)
        if _sandbox_gone(session):
            raise _sandbox_lost(session) from exc
        raise HostedHarnessError(
            "sandbox_unavailable",
            "the session's sandbox could not be reached",
            status_code=502,
            retryable=True,
        ) from exc
    prefix = b""
    prefix_eof = False
    if upstream.status_code == 502:
        # A provider's edge answers for a sandbox that is gone with a 502 of its own; a live
        # sandbox's 502 is its answer and is relayed as it came. Pop cached preview so stale
        # preview URLs self-heal even when the sandbox is still alive.
        _drop_preview(session.provider_ref)
        if _sandbox_gone(session):
            upstream.close()
            raise _sandbox_lost(session)
    elif upstream.status_code in (503, 504):
        is_alk, prefix, prefix_eof = _inspect_alk_ors_error(upstream)
        if not is_alk:
            _drop_preview(session.provider_ref)
            if _sandbox_gone(session, gone_statuses=frozenset({404, 502})):
                upstream.close()
                raise _sandbox_lost(session)
    return upstream, prefix, prefix_eof


def _upstream(
    session: RlSession,
    method: str,
    path: str,
    body: bytes,
    *,
    stream: bool,
    accept: str = "*/*",
    query: str = "",
) -> requests.Response:
    return _send_upstream(
        session, method, path, body, stream=stream, accept=accept, query=query
    )[0]


def _sandbox_lost(session: RlSession) -> HostedHarnessError:
    """End the session: its episode cannot be recovered on another sandbox, so it ends with
    no reward and the trainer opens a new session. The sweep deletes the sandbox."""
    RlSession.no_workspace_objects.filter(id=session.id, state__in=_LIVE).update(
        state=RlSession.State.FAILED,
        failure=_SANDBOX_LOST,
        ended_at=timezone.now(),
    )
    return _refuse(_SANDBOX_LOST["code"], _SANDBOX_LOST["message"], 410)


# A sandbox's address by provider ref, with when it was looked up: one lookup on the provider's
# control plane per sandbox and window, not one per relayed call, which at 20 sessions hit
# E2B's limits. Reused well inside the preview's own lifetime (IDLE_SECONDS); a failed call
# drops it. Per process, so each web worker looks up once.
_PREVIEWS: dict[str, tuple[SandboxPreview, float]] = {}
_PREVIEW_REUSE_SECONDS = 300


def _drop_preview(provider_ref: str) -> None:
    _PREVIEWS.pop(provider_ref, None)
    invalidate_sandbox_preview(provider_ref, SANDBOX_PORT)


def _preview(provider_ref: str) -> SandboxPreview:
    hit = _PREVIEWS.get(provider_ref)
    if hit is not None and time.monotonic() - hit[1] < _PREVIEW_REUSE_SECONDS:
        return hit[0]
    preview = sandbox_preview(
        provider_ref, SANDBOX_PORT, expires_in_seconds=IDLE_SECONDS
    )
    if len(_PREVIEWS) > 4096:
        _PREVIEWS.clear()  # dead sandboxes' entries; a live one is looked up again
    _PREVIEWS[provider_ref] = (preview, time.monotonic())
    return preview


def _sandbox_gone(
    session: RlSession, *, gone_statuses: frozenset[int] | None = None
) -> bool:
    """Whether the session's sandbox is definitely gone: the provider no longer has it, or it
    answers its health check with a gone status. Anything less certain, such as the provider's
    API, transient 503/504/429 edge overload, or the network failing, keeps the session."""
    try:
        preview = sandbox_preview(
            session.provider_ref,
            SANDBOX_PORT,
            expires_in_seconds=60,
            bypass_cache=True,
        )
        health = requests.get(
            target_url(preview.url, "health", ""),
            headers=dict(preview.headers),
            timeout=5,
        )
    except SandboxNotFoundError:
        return True
    except Exception:  # noqa: BLE001 - not an answer either way
        return False
    if gone_statuses is not None:
        return health.status_code in gone_statuses
    return health.status_code != 200


def _too_large() -> HostedHarnessError:
    return HostedHarnessError(
        "response_too_large",
        "the sandbox's answer is larger than Platform relays",
        status_code=502,
    )


def _next_chunk(chunks: Iterator[bytes]) -> bytes | None:
    """The upstream's next chunk, or None once it has ended."""
    return next(chunks, None)


async def _chunks(
    upstream: requests.Response,
    *,
    event_stream: bool,
    on_done=None,
    prefix: bytes = b"",
    prefix_eof: bool = False,
    keepalive_seconds: float | None = None,
) -> AsyncIterator[bytes]:
    # Off the request's thread: a slow chunk must hold neither it nor its teardown.
    read = sync_to_async(_next_chunk, thread_sensitive=False)
    chunks = None if prefix_eof else upstream.iter_content(chunk_size=None)
    sent = 0
    seen: list[bytes] = []
    heartbeat = (
        _SSE_KEEPALIVE_SECONDS if keepalive_seconds is None else keepalive_seconds
    )
    pending: asyncio.Task[bytes | None] | None = None
    at_boundary = True
    tail = b""
    try:
        if prefix:
            sent += len(prefix)
            if sent > MAX_RESPONSE_BYTES:
                logger.warning(
                    "rl_relay_response_too_large", limit_bytes=MAX_RESPONSE_BYTES
                )
                if event_stream:
                    yield b"\n\nevent: error\ndata: response_too_large\n\n"
                    return
                raise _too_large()
            if on_done is not None:
                seen.append(prefix)
            tail = (tail + prefix)[-4:]
            at_boundary = tail.endswith((b"\n\n", b"\r\n\r\n"))
            yield prefix
        while chunks is not None:
            if event_stream and heartbeat > 0:
                pending = asyncio.create_task(read(chunks))
                while True:
                    done, _ = await asyncio.wait({pending}, timeout=heartbeat)
                    if done:
                        chunk = pending.result()
                        pending = None
                        break
                    if at_boundary:
                        yield _SSE_KEEPALIVE_BYTES
            else:
                chunk = await read(chunks)
            if chunk is None:
                break
            sent += len(chunk)
            if sent > MAX_RESPONSE_BYTES:
                # The status is sent, so the trainer must see the cut, never a short success.
                logger.warning(
                    "rl_relay_response_too_large", limit_bytes=MAX_RESPONSE_BYTES
                )
                if event_stream:
                    yield b"\n\nevent: error\ndata: response_too_large\n\n"
                    return
                raise _too_large()
            if on_done is not None:
                seen.append(chunk)
            tail = (tail + chunk)[-4:]
            at_boundary = tail.endswith((b"\n\n", b"\r\n\r\n"))
            yield chunk
        if on_done is not None:
            try:
                # Thread-sensitive, as ORM work must be: the same connection as the request.
                await sync_to_async(on_done, thread_sensitive=True)(b"".join(seen))
            except Exception:  # noqa: BLE001 - the trainer has its answer; the record is ours
                logger.exception("rl_episode_record_failed")
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        upstream.close()


def relay(
    session: RlSession,
    method: str,
    path: str,
    body: bytes,
    *,
    accept: str = "*/*",
    query: str = "",
    request: Any = None,
) -> StreamingHttpResponse:
    """Forward a protocol call to the session's sandbox and stream its answer back as it
    comes, so a long tool call's SSE reaches the trainer chunk by chunk. A tool call's
    answer is also kept on the session's record once it has been sent. ``query`` is the
    already-vetted query string, if any (the tools listing's ``format``)."""
    upstream, prefix, prefix_eof = _send_upstream(
        session, method, path, body, stream=True, accept=accept, query=query
    )
    if int(upstream.headers.get("Content-Length") or 0) > MAX_RESPONSE_BYTES:
        upstream.close()
        raise _too_large()
    event_stream = upstream.headers.get("Content-Type", "").startswith(
        "text/event-stream"
    )
    on_done = None
    if path.endswith("/call") and method == "POST" and upstream.status_code == 200:
        session_id = session.id

        def on_done(answer: bytes) -> None:
            record_call(session_id, body, answer)
    elif path.endswith("/prompt") and upstream.status_code == 200:
        session_id = session.id

        def on_done(answer: bytes) -> None:
            record_prompt(session_id, answer)

    content = _chunks(
        upstream,
        event_stream=event_stream,
        on_done=on_done,
        prefix=prefix,
        prefix_eof=prefix_eof,
    )
    if request is not None:
        content = astream_while_member(content, request, session.organization_id)
    response = StreamingHttpResponse(
        content,
        status=upstream.status_code,
    )
    # A response replaced or dropped before its body is iterated still releases the
    # upstream connection when Django closes it; closing twice is harmless.
    cast(Any, response)._resource_closers.append(upstream.close)
    apply_relayed_response_headers(response, upstream.headers)
    return response


def relay_buffered(
    session: RlSession, method: str, path: str, body: bytes, *, query: str = ""
):
    """A call whose answer names the session: read into memory up to the size limit, so the
    caller can answer with the trainer's session id instead of the sandbox's. ``query`` is an
    already-vetted query string (a test evaluation asks for its tools in one format)."""
    # A 503/504 JSON answer is pre-read to tell ALK's errors from the provider edge's; those
    # bytes come back as ``prefix`` and must start the answer, or it is lost or truncated.
    deadline = time.monotonic() + sum(_RELAY_TIMEOUT)
    upstream, prefix, prefix_eof = _send_upstream(
        session, method, path, body, stream=True, query=query
    )
    try:
        content = _read_buffered(upstream, method, prefix, prefix_eof, deadline)
    except RelayResponseTooLargeError as exc:
        logger.warning("rl_relay_response_too_large", limit_bytes=MAX_RESPONSE_BYTES)
        raise _too_large() from exc
    except (
        RelayDeadlineExceededError,
        requests.RequestException,
        OSError,
        urllib3.exceptions.HTTPError,
        http.client.HTTPException,
    ) as exc:
        logger.warning(
            "rl_relay_failed",
            session_id=str(session.id),
            error_type=type(exc).__name__,
            error=str(exc),
        )
        raise HostedHarnessError(
            "sandbox_unavailable",
            "the session's sandbox could not be reached",
            status_code=502,
            retryable=True,
        ) from exc
    finally:
        _close_upstream(upstream)
    return (
        upstream.status_code,
        content,
        upstream.headers.get("Content-Type", "application/json"),
    )


def _close_upstream(upstream: Any) -> None:
    close = getattr(upstream, "close", None)
    if callable(close):
        close()


def _read_buffered(
    upstream: requests.Response,
    method: str,
    prefix: bytes,
    prefix_eof: bool,
    deadline: float,
) -> bytes:
    """A streamed answer read whole, at most MAX_RESPONSE_BYTES, by ``deadline``. ``prefix``
    is what the 503/504 inspection already read; ``prefix_eof`` means that was all of it."""
    if prefix_eof:
        if len(prefix) > MAX_RESPONSE_BYTES:
            raise RelayResponseTooLargeError("upstream response is too large")
        return prefix
    if not prefix:
        return read_bounded_response(
            upstream, method=method, max_bytes=MAX_RESPONSE_BYTES, deadline=deadline
        )
    # The inspection stopped part way through the body: refuse a declared oversized answer
    # up front, then finish it the same way, counting.
    try:
        declared = int(upstream.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared > MAX_RESPONSE_BYTES or len(prefix) > MAX_RESPONSE_BYTES:
        raise RelayResponseTooLargeError("upstream response is too large")
    chunks = [prefix]
    received = len(prefix)
    for chunk in upstream.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        received += len(chunk)
        if received > MAX_RESPONSE_BYTES:
            raise RelayResponseTooLargeError("upstream response is too large")
        if time.monotonic() > deadline:
            raise RelayDeadlineExceededError("upstream response timed out")
        chunks.append(chunk)
    return b"".join(chunks)


# --- the episode's record ----------------------------------------------------------------


def _cut(value: Any, limit: int = _MOVE_TEXT_CHARS) -> Any:
    """A JSON value kept short enough to store per move."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


_MAX_MEDIA_PER_MOVE = 8


def _digest_b64_payload(raw_b64: Any) -> tuple[str, int]:
    if not isinstance(raw_b64, str) or not raw_b64:
        return "", 0
    try:
        decoded = base64.b64decode(raw_b64, validate=False)
    except (ValueError, TypeError):
        return "", 0
    return hashlib.sha256(decoded).hexdigest(), len(decoded)


def _extract_media_digests(
    blocks: Any, *, max_items: int = _MAX_MEDIA_PER_MOVE
) -> list[dict[str, Any]]:
    """Extract digest-only media descriptors (zero base64) from ORS observation blocks."""
    if not isinstance(blocks, list):
        return []
    media: list[dict[str, Any]] = []
    for block in blocks:
        if len(media) >= max_items:
            break
        if not isinstance(block, Mapping):
            continue
        block_type = block.get("type")
        raw_detail = block.get("detail")
        detail: Mapping[str, Any] = (
            raw_detail if isinstance(raw_detail, Mapping) else {}
        )
        if block_type == "image":
            mime = str(block.get("mimeType") or block.get("mime_type") or "")
            sha = detail.get("sha256") or block.get("frame_sha256") or ""
            size = detail.get("bytes")
            if not sha or not isinstance(size, int) or isinstance(size, bool):
                computed_sha, computed_size = _digest_b64_payload(block.get("data"))
                sha = str(sha or computed_sha)
                size = (
                    computed_size
                    if not isinstance(size, int) or isinstance(size, bool)
                    else size
                )
            media.append(
                {
                    "mimeType": mime[:64],
                    "sha256": str(sha)[:128],
                    "bytes": max(0, int(size or 0)),
                }
            )
        elif block_type == "text" and isinstance(
            detail.get("futureagi_audio"), Mapping
        ):
            audio = detail["futureagi_audio"]
            mime = str(audio.get("mimeType") or audio.get("mime_type") or "audio/wav")
            sha = detail.get("sha256") or audio.get("sha256") or ""
            size = detail.get("bytes")
            if not isinstance(size, int) or isinstance(size, bool):
                size = audio.get("bytes")
            if not sha or not isinstance(size, int) or isinstance(size, bool):
                computed_sha, computed_size = _digest_b64_payload(audio.get("data"))
                sha = str(sha or computed_sha)
                size = (
                    computed_size
                    if not isinstance(size, int) or isinstance(size, bool)
                    else size
                )
            media.append(
                {
                    "mimeType": mime[:64],
                    "sha256": str(sha)[:128],
                    "bytes": max(0, int(size or 0)),
                }
            )
    return media


def _extract_prompt_text(body: bytes) -> str:
    """Extract the customer's opening message from a /prompt response body."""
    if not body:
        return ""
    try:
        parsed = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return ""
    if isinstance(parsed, list):
        parts = [
            str(b.get("text") or "")
            for b in parsed
            if isinstance(b, Mapping) and b.get("text") is not None
        ]
        return "\n".join(parts)
    if isinstance(parsed, Mapping):
        if isinstance(parsed.get("blocks"), list):
            parts = [
                str(b.get("text") or "")
                for b in parsed["blocks"]
                if isinstance(b, Mapping) and b.get("text") is not None
            ]
            return "\n".join(parts)
        if parsed.get("text") is not None:
            return str(parsed["text"])
    return ""


def record_prompt(session_id, response_body: bytes) -> None:
    """Store the opening message once per session."""
    text = _extract_prompt_text(response_body)
    if not text:
        return
    if len(text) > _SPEECH_TEXT_CHARS:
        text = text[:_SPEECH_TEXT_CHARS] + "…"
    RlSession.no_workspace_objects.filter(id=session_id, first_message="").update(
        first_message=text
    )


def _enqueue_episode_log(session_id) -> None:
    from simulate.tasks.rl_sessions import fetch_rl_episode_log

    try:
        fetch_rl_episode_log.apply_async(args=[str(session_id)])
    except Exception:  # noqa: BLE001 - the episode record is already committed
        logger.exception("rl_episode_log_enqueue_failed", session_id=str(session_id))


def _cap_jsonl_bytes(
    rows: list[Any], max_bytes: int = _LOG_MAX_BYTES
) -> tuple[bytes, bool]:
    """Serialize log rows as JSONL capped at ``max_bytes``, returning ``(payload, truncated)``."""
    lines: list[bytes] = []
    total = 0
    truncated = False
    for row in rows:
        encoded = (json.dumps(row, default=str) + "\n").encode("utf-8")
        if total + len(encoded) > max_bytes:
            truncated = True
            if not lines:
                lines.append(encoded[:max_bytes])
            break
        lines.append(encoded)
        total += len(encoded)
    return b"".join(lines), truncated


def allows_failure_sentences_for_lock(lock) -> bool:
    """Fail closed: failure sentences are allowed only for user-built locks."""
    return lock is not None and lock.ready_release_id is None


def _allows_failure_sentences(session: RlSession) -> bool:
    """Fail closed: failure sentences are kept only for user-built train trainer sessions."""
    if session.test_evaluation_id is not None or session.split != "train":
        return False
    locked_version = session.locked_version
    if locked_version is None:
        return False
    return allows_failure_sentences_for_lock(locked_version)


def _redact_stored_grading(
    session: RlSession, raw_grading: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Strip hidden failure sentences / ready-lock sub-goal metadata and blind-eval weighted blocks."""
    grading = dict(raw_grading) if isinstance(raw_grading, Mapping) else {}
    if not _allows_failure_sentences(session):
        obs = grading.get("observations")
        if isinstance(obs, dict) and "sub_goal_reasons" in obs:
            obs = dict(obs)
            obs.pop("sub_goal_reasons", None)
            grading["observations"] = obs
        wr = grading.get(WEIGHTED_REWARD_KEY)
        if isinstance(wr, Mapping) and isinstance(wr.get("sub_goals"), Mapping):
            wr = dict(wr)
            wr["sub_goals"] = {
                k: (
                    {
                        sk: sv
                        for sk, sv in v.items()
                        if sk not in ("role", "weight", "reason")
                    }
                    if isinstance(v, Mapping)
                    else v
                )
                for k, v in wr["sub_goals"].items()
            }
            grading[WEIGHTED_REWARD_KEY] = wr
    if session.test_evaluation_id is not None:
        grading.pop(WEIGHTED_REWARD_KEY, None)
    return grading


def normalize_episode_log_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize an ALK ``_alk_tool_trace`` or structured log row into ``{at, level, text}``."""
    raw_at = row.get("at")
    if raw_at in (None, ""):
        raw_at = row.get("timestamp")
    if raw_at in (None, ""):
        at_val: str | None = None
    elif isinstance(raw_at, (int, float)) and not isinstance(raw_at, bool):
        try:
            at_val = datetime.fromtimestamp(raw_at, tz=UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            at_val = str(raw_at)
    else:
        at_val = str(raw_at)

    raw_level = row.get("level")
    if raw_level is not None and str(raw_level).strip():
        level = str(raw_level).strip().lower()
    elif row.get("ok") is False or bool(row.get("error")):
        level = "error"
    else:
        outcome = row.get("outcome")
        if outcome is not None and str(outcome).strip().lower() not in (
            "",
            "committed",
            "ok",
            "success",
        ):
            level = "error"
        else:
            level = "info"

    raw_text = row.get("text") or row.get("message") or row.get("msg")
    if raw_text is not None and str(raw_text).strip():
        text = str(raw_text)
    else:
        name = str(row.get("name") or "").strip()
        error = row.get("error")
        error_str = str(error).strip() if error not in (None, "") else ""
        if name and error_str:
            text = f"{name}: {error_str}"
        elif name:
            status = "failed" if level == "error" else "ok"
            text = f"{name} ({status})"
        elif error_str:
            text = error_str
        else:
            text = ""

    return {"at": at_val, "level": level, "text": text}


def fetch_episode_log(session_id) -> bool:
    """Fetch the episode log and train-only sub-goal failure sentences from the sandbox.

    Stores the JSONL log in object storage and updates ``log_key`` / ``log_truncated`` (and
    ``grading.observations.sub_goal_reasons`` for train trainer sessions) on ``RlSession``.
    Never raises on network or storage failures so it can run safely before sandbox delete.
    """
    from minio.error import MinioException
    from urllib3.exceptions import HTTPError

    from tfc.utils.private_storage import put_private_object
    from tfc.utils.storage_client import get_storage_client

    session = RlSession.no_workspace_objects.filter(id=session_id).first()
    if session is None or session.log_key or session.test_evaluation_id is not None:
        return True
    if not session.provider_ref or not session.sandbox_session_id:
        return False

    try:
        preview = _preview(session.provider_ref)
        upstream = requests.get(
            target_url(preview.url, "episode_log", ""),
            headers={
                "Accept": "application/json",
                "X-Session-ID": session.sandbox_session_id,
                **preview.headers,
                "Authorization": f"Bearer {session.bearer()}",
            },
            timeout=(5.0, 15.0),
            allow_redirects=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "rl_episode_log_fetch_failed",
            session_id=str(session_id),
            error_type=type(exc).__name__,
        )
        return False

    if upstream.status_code != 200:
        logger.warning(
            "rl_episode_log_fetch_status",
            session_id=str(session_id),
            status=upstream.status_code,
        )
        return False

    try:
        data = upstream.json()
    except ValueError:
        logger.warning("rl_episode_log_invalid_json", session_id=str(session_id))
        return False

    if isinstance(data, list):
        rows = data
        reasons = None
    elif isinstance(data, Mapping):
        raw_rows = data.get("rows")
        if raw_rows is None:
            raw_rows = data.get("lines")
        rows = list(raw_rows) if isinstance(raw_rows, list) else []
        reasons = data.get("sub_goal_reasons")
    else:
        return False

    payload, truncated = _cap_jsonl_bytes(rows, _LOG_MAX_BYTES)
    error_count = sum(
        1
        for row in rows
        if isinstance(row, Mapping)
        and normalize_episode_log_row(row)["level"] in ("error", "critical", "fatal")
    )
    key = f"rl-logs/{session.organization_id}/{session.id}.jsonl"
    try:
        client = get_storage_client()
        put_private_object(
            key,
            io.BytesIO(payload),
            len(payload),
            content_type="application/x-ndjson",
            client=client,
        )
    except (MinioException, HTTPError, OSError):
        logger.warning(
            "rl_episode_log_upload_failed",
            session_id=str(session_id),
            exc_info=True,
        )
        return False

    with transaction.atomic():
        locked = (
            RlSession.no_workspace_objects.select_for_update(of=("self",))
            .select_related("locked_version")
            .get(id=session_id)
        )
        updates: dict[str, Any] = {
            "log_key": key,
            "log_truncated": truncated,
            "log_error_count": error_count,
        }
        if (
            isinstance(reasons, Mapping)
            and reasons
            and _allows_failure_sentences(locked)
        ):
            grading = dict(locked.grading or {})
            observations = dict(grading.get("observations") or {})
            observations["sub_goal_reasons"] = {
                str(k): str(v) for k, v in reasons.items() if v is not None
            }
            grading["observations"] = observations
            updates["grading"] = grading
        RlSession.no_workspace_objects.filter(id=session_id).update(**updates)
    return True


def _answer_of(stream: bytes) -> dict[str, Any] | None:
    """The `RunToolOutput` an SSE answer carries, reassembled as a stock ORS client does:
    the data of every `chunk` and the final `end`, joined."""
    parts: list[str] = []
    name = ""
    for line in stream.decode("utf-8", "replace").split("\n"):
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:") and name in ("chunk", "end"):
            parts.append(line[5:].removeprefix(" "))
    try:
        answer = json.loads("".join(parts)) if parts else None
    except ValueError:
        return None
    return answer if isinstance(answer, dict) else None


def _task_of(vetted: Mapping[str, Any], playable: Playable) -> str:
    """The task a vetted `/create` names: its handle, or the train task at its index."""
    task = str(vetted.get("task_spec") or "")
    if task:
        return task
    tasks = playable.train_tasks()
    index = vetted.get("index") or 0
    return tasks[index] if isinstance(index, int) and 0 <= index < len(tasks) else ""


def record_start(
    session: RlSession,
    vetted: Mapping[str, Any],
    playable: Playable,
    *,
    split: str = "train",
) -> None:
    """The task an episode plays, kept when the sandbox accepted the episode: a train task, or
    for a blind test evaluation's own session (``split="test"``) its test task."""
    RlSession.no_workspace_objects.filter(id=session.id).update(
        task=_task_of(vetted, playable), split=split
    )


# What the ORS spec answers, with a 400, to a `/create` on a session that holds its episode.
_EPISODE_EXISTS_DETAIL = "Session already exists"


def episode_already_created(
    session: RlSession,
    status: int,
    content: bytes,
    vetted: Mapping[str, Any],
    playable: Playable,
) -> bool:
    """Whether the sandbox refused a `/create` only because this session's episode is already
    there and untouched: the same `/create` sent again (a proxy's replay, a client's retry
    after a lost answer). An episode that took a move or finished, or that recorded another
    task, is a second episode and stays the sandbox's refusal.

    One case cannot be told apart: a first `/create` the sandbox took but whose answer never
    reached here recorded no task, so a repeat naming a different task is answered as that
    repeat. A client resending its own `/create` sends the identical body."""
    if status != 400:
        return False
    try:
        answer = json.loads(content)
    except ValueError:
        return False
    if (
        not isinstance(answer, Mapping)
        or answer.get("detail") != _EPISODE_EXISTS_DETAIL
    ):
        return False
    record = (
        RlSession.no_workspace_objects.filter(id=session.id)
        .values_list("task", "moves", "finished_at")
        .first()
    )
    if record is None:
        return False
    task, moves, finished_at = record
    return (
        not moves
        and finished_at is None
        and (not task or task == _task_of(vetted, playable))
    )


def record_call(session_id, request_body: bytes, stream: bytes) -> None:
    """Keep one move on the session's record, and the reward once the episode finishes."""
    answer = _answer_of(stream)
    if answer is None:
        return
    try:
        sent = json.loads(request_body or b"{}")
    except ValueError:
        sent = {}
    answer_output = answer.get("output")
    # The answer is the sandbox's: a non-object output must not stop the move or the
    # episode's charge from being recorded.
    output: Mapping[str, Any] = (
        answer_output if isinstance(answer_output, Mapping) else {}
    )
    raw_output = (
        "\n".join(str(b.get("text") or "") for b in output.get("blocks") or [])
        if answer.get("ok")
        else None
    )
    tool_name = sent.get("name")
    raw_output_obs = output.get("observation") if isinstance(output, Mapping) else None
    raw_answer_obs = answer.get("observation")
    observation: Mapping[str, Any] = (
        raw_output_obs
        if isinstance(raw_output_obs, Mapping)
        else raw_answer_obs
        if isinstance(raw_answer_obs, Mapping)
        else {}
    )
    raw_out_meta = output.get("metadata") if isinstance(output, Mapping) else None
    out_meta: Mapping[str, Any] = (
        raw_out_meta if isinstance(raw_out_meta, Mapping) else {}
    )
    screenshot_digest = (
        observation.get("screenshot_digest")
        or (output.get("screenshot_digest") if isinstance(output, Mapping) else None)
        or out_meta.get("screenshot_digest")
        or answer.get("screenshot_digest")
    )
    rlds_digest = (
        observation.get("rlds_digest")
        or (output.get("rlds_digest") if isinstance(output, Mapping) else None)
        or out_meta.get("rlds_digest")
        or answer.get("rlds_digest")
    )
    with transaction.atomic():
        session = (
            RlSession.no_workspace_objects.select_for_update(of=("self",))
            .select_related("locked_version")
            .get(id=session_id)
        )
        prior_moves = list(session.moves or [])
        prior_move_count = len(prior_moves)
        moves = list(prior_moves)
        speech_tool = session.speech_tool or "say"
        is_speech = tool_name == speech_tool
        moves_truncated = bool(session.moves_truncated)
        if raw_output is None:
            stored_output = None
        elif is_speech and not moves_truncated:
            candidate = _cut(raw_output, _SPEECH_TEXT_CHARS)
            existing_bytes = sum(
                len(str(m.get("output") or "").encode("utf-8")) for m in moves
            )
            if (
                existing_bytes + len(candidate.encode("utf-8"))
                > _MOVES_OUTPUT_BUDGET_BYTES
            ):
                stored_output = _cut(raw_output, _MOVE_TEXT_CHARS)
                moves_truncated = True
            else:
                stored_output = candidate
        else:
            stored_output = _cut(raw_output, _MOVE_TEXT_CHARS)
        move: dict[str, Any] = {
            "tool": tool_name,
            "arguments": _cut(sent.get("input") or {}),
            "ok": bool(answer.get("ok")),
            "error": answer.get("error"),
            "reason": answer.get("reason"),
            "output": stored_output,
            "at": timezone.now().isoformat(),
        }
        if isinstance(screenshot_digest, str) and screenshot_digest.strip():
            move["screenshot_digest"] = screenshot_digest.strip()[:128]
        if isinstance(rlds_digest, str) and rlds_digest.strip():
            move["rlds_digest"] = rlds_digest.strip()[:128]
        move_media = _extract_media_digests(
            output.get("blocks") if answer.get("ok") else None
        )
        if move_media:
            move["media"] = move_media
        if len(moves) < _MAX_MOVES:
            moves.append(move)
        else:
            moves_truncated = True
        fields: dict[str, Any] = {"moves": moves, "moves_truncated": moves_truncated}
        if answer.get("ok") and output.get("finished") and session.finished_at is None:
            metadata = output.get("metadata")
            if not isinstance(metadata, Mapping):
                metadata = {}
            grading = _redact_stored_grading(session, metadata.get("futureagi_grading"))
            if session.weighted_reward and session.test_evaluation_id is None:
                wr = grading.get(WEIGHTED_REWARD_KEY)
                if not isinstance(wr, Mapping) or wr.get("value") is None:
                    reason = wr.get("reason") if isinstance(wr, Mapping) else "missing"
                    if reason != "ungraded":
                        logger.warning(
                            "rl_weighted_reward_unavailable",
                            session_id=str(session.id),
                            reason=reason,
                        )
            fields.update(
                finished_at=timezone.now(),
                reward=output.get("reward") if grading.get("graded") else None,
                grading=grading,
            )
            # Charged whatever the answer says about grading: the relay carried this
            # terminal answer itself, so the episode ran on the platform (OME-1938).
            # Platform gateway usage and server-recorded moves set the floor.
            _charge_finished_episode(
                session,
                metadata.get("futureagi_usage"),
                billable=True,
                server_move_count=prior_move_count,
                server_platform_failure=_is_server_platform_failure(session),
            )
            transaction.on_commit(lambda: _enqueue_episode_log(session_id))
        RlSession.no_workspace_objects.filter(id=session_id).update(**fields)


def _out_of_credits(reason: str) -> HostedHarnessError:
    return HostedHarnessError(
        "out_of_credits",
        f"Out of credits: {reason} Raise your credit limit to train again.",
        status_code=402,
    )


def require_rl_usage(
    lock: HarnessLockedVersion | None, organization_id: str | uuid.UUID
) -> None:
    """Refuse an RL session or run the plan does not allow, with the simulation's own check:
    ``require_harness_call_usage`` on the environment's job, which picks the chat or voice rail.
    A ready environment has no job, so its chat rail is checked with ``check_harness_action``.

    The existing refusal is translated for the trainer as 402 ``out_of_credits``, not retryable."""
    try:
        if lock is not None:
            require_harness_call_usage(lock.environment)
            return
        decision = check_harness_action(str(organization_id), "text_call")
    except Exception as exc:
        refused = usage_limit_error(exc)
        if refused is None:
            raise
        raise _out_of_credits(refused.message) from exc
    if decision.get("allowed"):
        return
    raise _out_of_credits(
        decision.get("reason") or "the organization's usage limit is reached"
    )


_VOICE_RL_REFUSAL = (
    "RL sessions run chat environments only; this environment is a voice environment."
)
_UNLOCKED_RL_REFUSAL = "This environment has no active lock; lock it to train on it."


# v2: the cached value carries the refusal's code before its message.
_LOCK_REFUSAL_CACHE = "rl_access:lock_refusal:v2:"
_LOCK_REFUSAL_SECONDS = 60


# The access tab's code for each refusal; one it has no code for reads "other".
_UNAVAILABLE_REASONS = {
    "environment_live_site": "live_site",
    "environment_cua_uncertified": "cua_uncertified",
    "environment_not_built": "not_built",
    "environment_compose_unsupported": "compose_unsupported",
}


def _reason_code(refusal: HostedHarnessError) -> str:
    return _UNAVAILABLE_REASONS.get(refusal.code, "other")


def _cached_built_refusal(lock: HarnessLockedVersion) -> tuple[str, str] | None:
    """Cached ``rl_built.refusal`` (reason code, message) for a built lock, or None.

    Caches ``""`` for allowed locks, retryable refusals, and failed reads so
    polling avoids hitting storage repeatedly.
    """
    key = f"{_LOCK_REFUSAL_CACHE}{lock.id}"
    cached = cache.get(key)
    if cached is not None:
        code, _, message = cached.partition("\n")
        return (code, message) if cached else None
    try:
        refusal = rl_built.refusal(lock)
    except Exception:
        logger.warning(
            "rl_access_lock_refusal_failed",
            lock_id=str(lock.id),
            exc_info=True,
        )
        cache.set(key, "", _LOCK_REFUSAL_SECONDS)
        return None
    if refusal is not None and refusal.retryable:
        cache.set(key, "", _LOCK_REFUSAL_SECONDS)
        return None
    if refusal is None:
        cache.set(key, "", _LOCK_REFUSAL_SECONDS)
        return None
    found = (_reason_code(refusal), refusal.message)
    cache.set(key, "\n".join(found), _LOCK_REFUSAL_SECONDS)
    return found


def rl_availability(
    environment: HostedHarnessJob,
    lock: HarnessLockedVersion | None,
    cua_refusal: Any,
) -> tuple[bool, str | None, str | None]:
    """Whether trainer sessions can run on ``environment``, and when not, a plain reason and
    its code.

    Checks voice modality, CUA refusal, active lock presence, and (for active
    built locks, matching ``_built_locks`` / ``_built_playable``) cached
    ``rl_built.refusal(lock)`` (not built or compose-unsupported). Transient
    storage errors are skipped here; ``_built_playable`` stays the real gate at
    session open. Does not predict runtime ``create_session`` refusals (not
    servable, org usage cap, or admissions closed).
    """
    from simulate.services.hosted_harness import _resolve_scenario_modality

    if _resolve_scenario_modality(environment, {}) == "voice":
        return False, _VOICE_RL_REFUSAL, "voice"
    if cua_refusal is not None:
        return False, cua_refusal.message, _reason_code(cua_refusal)
    if lock is None:
        return False, _UNLOCKED_RL_REFUSAL, "not_locked"
    if rl_built.is_built(lock):
        if (found := _cached_built_refusal(lock)) is not None:
            return False, found[1], found[0]
    return True, None, None


def require_chat_environment(lock: HarnessLockedVersion | None) -> None:
    """RL episodes are chat: a voice environment is refused, as train-my-model refuses it, so a
    session is only ever checked and charged on the chat rail. The modality is read the way the
    credit check reads it (``require_harness_call_usage``), so the two never disagree."""
    from simulate.services.hosted_harness import _resolve_scenario_modality

    if lock is not None and _resolve_scenario_modality(lock.environment, {}) == "voice":
        raise _refuse("environment_not_chat", _VOICE_RL_REFUSAL, 422)


def _valid_usage_record(session: RlSession, record: Any) -> dict | None:
    """The sandbox's record, checked by the same serializer the hosted path checks a simulation
    call's record with, and only ever a chat call. An older sandbox sends no ``id``, so the
    session's own deterministic id stands in. Anything else is logged and charges nothing."""
    from simulate.serializers.harness_usage import HarnessUsageRecordSerializer

    if not isinstance(record, Mapping):
        return None
    data = {"id": str(_usage_event_id(session)), **record}
    serializer = HarnessUsageRecordSerializer(data=data)
    if not serializer.is_valid() or serializer.validated_data["action"] != "text_call":
        logger.warning(
            "rl_usage_record_rejected",
            session_id=str(session.id),
            errors=serializer.errors if serializer.errors else "not a chat call",
        )
        return None
    return dict(serializer.validated_data)


def usage_event_id(session: RlSession) -> uuid.UUID:
    # The charge is keyed on the session, not on the sandbox record's own id (which only satisfies
    # the serializer), so a repeated terminal answer with any record id is still one charge.
    return uuid.uuid5(uuid.UUID(str(session.id)), "rl-episode")


_usage_event_id = usage_event_id


def _judge_usage_record(session: RlSession) -> dict:
    """The one-unit text_call record a finished episode is charged when the sandbox's own
    record is missing or refused (or reports nothing used on an episode with no turn or
    grading the server saw), and an interrupted one after a customer turn ran."""
    return {
        "id": str(_usage_event_id(session)),
        "action": "text_call",
        "scenario_key": session.task or str(session.id),
        "amount": 1,
        "funding": "platform",
        "outcome": "completed",
        "failure_domain": None,
        "occurred_at": timezone.now().isoformat(),
    }


_RL_GATEWAY_KEY_CACHE_PREFIX = "simulate:rl_session_gateway_key:"
_RL_GATEWAY_KEY_IDS: dict[str, dict[str, str] | str] = {}
_SERVER_PLATFORM_CANCEL_REASONS = frozenset({"boot_failed", "sandbox_lost"})


@dataclass(frozen=True)
class _PlatformGatewayUsage:
    request_count: int = 0
    total_tokens: int = 0
    key_id: str | None = None
    source: str = "none"

    @property
    def observed(self) -> bool:
        return self.request_count > 0 or self.total_tokens > 0

    @property
    def authoritative_amount(self) -> int:
        if not self.observed:
            return 0
        return max(int(self.total_tokens), int(self.request_count))


def _rl_gateway_run_id(session_id: Any) -> str:
    return f"rl-session-{session_id}"


def _current_platform_org_id() -> str:
    try:
        org = rl_gateway_metering.platform_org()
    except Exception as exc:  # noqa: BLE001 - non-DB tests or transient DB lookup failures fall back safely
        logger.warning(
            "rl_platform_org_lookup_failed",
            error_type=type(exc).__name__,
        )
        return ""
    return str(getattr(org, "id", "") or "").strip()


def _parse_rl_gateway_key_record(raw: Any) -> tuple[str | None, str | None]:
    if isinstance(raw, str):
        key_id = raw.strip()
        return (key_id or None), None
    if isinstance(raw, Mapping):
        key_id = str(raw.get("key_id") or "").strip()
        org_id = str(raw.get("organization_id") or "").strip()
        return (key_id or None), (org_id or None)
    return None, None


def _rl_gateway_key_org_cache_key(sid: str) -> str:
    return f"{_RL_GATEWAY_KEY_CACHE_PREFIX}{sid}:org"


def _remember_rl_gateway_key_id(
    session_id: Any, key_id: str, *, organization_id: Any = None
) -> None:
    sid = str(session_id)
    resolved_org_id = str(organization_id or "").strip()
    record: dict[str, str] = {"key_id": key_id}
    if resolved_org_id:
        record["organization_id"] = resolved_org_id
    _RL_GATEWAY_KEY_IDS[sid] = record
    try:
        cache.set(
            f"{_RL_GATEWAY_KEY_CACHE_PREFIX}{sid}",
            key_id,
            timeout=MAX_SESSION_SECONDS + 3600,
        )
        if resolved_org_id:
            cache.set(
                _rl_gateway_key_org_cache_key(sid),
                resolved_org_id,
                timeout=MAX_SESSION_SECONDS + 3600,
            )
        else:
            cache.delete(_rl_gateway_key_org_cache_key(sid))
    except (OSError, RuntimeError, ValueError):
        logger.debug("rl_gateway_key_cache_store_failed", session_id=sid)


def _lookup_rl_gateway_key(session_id: Any) -> tuple[str | None, str | None]:
    sid = str(session_id)
    key_id, org_id = _parse_rl_gateway_key_record(_RL_GATEWAY_KEY_IDS.get(sid))
    if key_id:
        return key_id, org_id
    try:
        cached = cache.get(f"{_RL_GATEWAY_KEY_CACHE_PREFIX}{sid}")
        key_id, org_id = _parse_rl_gateway_key_record(cached)
        if key_id:
            if not org_id:
                cached_org = cache.get(_rl_gateway_key_org_cache_key(sid))
                if isinstance(cached_org, str) and cached_org.strip():
                    org_id = cached_org.strip()
            return key_id, org_id
    except (OSError, RuntimeError, ValueError):
        logger.debug("rl_gateway_key_cache_read_failed", session_id=sid)
    return None, None


def _lookup_rl_gateway_key_id(session_id: Any) -> str | None:
    return _lookup_rl_gateway_key(session_id)[0]


def _forget_rl_gateway_key_id(session_id: Any) -> None:
    sid = str(session_id)
    _RL_GATEWAY_KEY_IDS.pop(sid, None)
    try:
        cache.delete(f"{_RL_GATEWAY_KEY_CACHE_PREFIX}{sid}")
        cache.delete(_rl_gateway_key_org_cache_key(sid))
    except (OSError, RuntimeError, ValueError):
        logger.debug("rl_gateway_key_cache_delete_failed", session_id=sid)


def _rl_ephemeral_allowed_models(simulator_env: Mapping[str, str]) -> list[str]:
    """Collect the full model set required by RL simulator, harness, and judge calls
    (matching _platform_simulator_material) so ephemeral keys never block episodes."""
    models: list[str] = []
    sim_model = str(simulator_env.get("SIMULATOR_LLM_MODEL") or "").strip()
    fallback_raw = str(simulator_env.get("SIMULATOR_LLM_FALLBACK_MODELS") or "").strip()
    if not sim_model or not fallback_raw:
        try:
            from simulate.services.hosted_harness_gateway import simulator_settings

            sim_cfg = simulator_settings()
            if not sim_model:
                sim_model = str(sim_cfg.get("SIMULATOR_LLM_MODEL") or "").strip()
            if not fallback_raw:
                fallback_raw = str(
                    sim_cfg.get("SIMULATOR_LLM_FALLBACK_MODELS") or ""
                ).strip()
        except (ImportError, OSError, RuntimeError, ValueError):
            logger.debug("rl_ephemeral_simulator_settings_unavailable")
    import os

    harness_model = str(simulator_env.get("ALK_HARNESS_MODEL") or "").strip()
    agentcc_model = str(
        os.environ.get("ALK_HOSTED_AGENTCC_MODEL") or "vertex_ai/gemini-3.7-flash"
    ).strip()
    for candidate in (
        sim_model,
        harness_model,
        agentcc_model,
        *(part.strip() for part in fallback_raw.split(",") if part.strip()),
    ):
        if candidate and candidate not in models:
            models.append(candidate)
    return models


def _bind_rl_ephemeral_gateway_key(
    session: RlSession, simulator_env: dict[str, str]
) -> str | None:
    """Mint a per-session ephemeral AgentCC key owned by the platform org,
    scoped to all simulator/harness/judge models, with customer org/workspace
    metadata attached for fairness bucketing and audit."""
    simulator_env["AGENTCC_SESSION_ID"] = str(session.id)
    if not (
        simulator_env.get("AGENTCC_BASE_URL")
        or simulator_env.get("ALK_CLAUDE_GATEWAY_URL")
    ):
        return None
    from simulate.services.sandbox_ephemeral_key import issue_platform_sandbox_key

    org_id = str(session.organization_id or "").strip()
    workspace_id = getattr(session, "workspace_id", None)
    ephemeral = issue_platform_sandbox_key(
        run_id=_rl_gateway_run_id(session.id),
        models=_rl_ephemeral_allowed_models(simulator_env),
        customer_organization_id=org_id,
        customer_workspace_id=workspace_id,
        ttl_seconds=_session_ttl_seconds(),
        extra_metadata={"rl_session_id": str(session.id)},
    )
    if ephemeral is None:
        return None
    simulator_env["AGENTCC_API_KEY"] = ephemeral.api_key
    if "ALK_CLAUDE_GATEWAY_API_KEY" in simulator_env:
        simulator_env["ALK_CLAUDE_GATEWAY_API_KEY"] = ephemeral.api_key
    key_org_id = (
        str(getattr(ephemeral, "organization_id", "") or "").strip()
        or _current_platform_org_id()
    )
    _remember_rl_gateway_key_id(
        session.id, ephemeral.key_id, organization_id=key_org_id
    )
    return ephemeral.key_id


_RL_EPHEMERAL_RUN_ID_PREFIX = "rl-session-"
_EPHEMERAL_REVOKE_BATCH = 100
_EPHEMERAL_REVOKE_SECONDS = 60.0


def _parse_rl_gateway_run_session_id(run_id: str) -> uuid.UUID | None:
    """Extract the RL session UUID from an ephemeral sandbox key run id."""
    if not run_id.startswith(_RL_EPHEMERAL_RUN_ID_PREFIX):
        return None
    candidate = run_id[len(_RL_EPHEMERAL_RUN_ID_PREFIX) :].strip()
    try:
        return uuid.UUID(candidate)
    except ValueError:
        return None


def _revoke_rl_ephemeral_gateway_key(session_id: Any) -> None:
    from simulate.services.sandbox_ephemeral_key import revoke_ephemeral_sandbox_key

    if revoke_ephemeral_sandbox_key(run_id=_rl_gateway_run_id(session_id)):
        _forget_rl_gateway_key_id(session_id)


def _revoke_ended_rl_ephemeral_gateway_keys() -> None:
    """Revoke tracked RL ephemeral sandbox keys whose session ended or vanished.

    Reads from the tracked sandbox key registry rather than scanning historical
    ``RlSession`` rows, so keys minted before ``provider_ref`` was recorded are
    still revoked once the session ends without adding table-scan overhead.
    """
    from simulate.services.sandbox_ephemeral_key import (
        list_tracked_sandbox_keys,
        revoke_ephemeral_sandbox_key,
    )

    tracked = list_tracked_sandbox_keys()
    if not tracked:
        return
    candidates: list[tuple[tuple[bool, bool, str, str], str, str, uuid.UUID]] = []
    for key_id, entry in tracked.items():
        run_id = str(entry.get("run_id") or "").strip()
        session_id = _parse_rl_gateway_run_session_id(run_id)
        if session_id is None:
            continue
        revoke_requested = bool(entry.get("revoke_requested"))
        last_attempt = str(entry.get("last_attempt_at") or "")
        sort_key = (revoke_requested, bool(last_attempt), last_attempt, key_id)
        candidates.append((sort_key, key_id, run_id, session_id))
    if not candidates:
        return
    candidates.sort(key=lambda item: item[0])
    session_ids = {session_id for _, _, _, session_id in candidates}
    sessions_by_id = {
        sid: (state, provider_ref, sandbox_deleted_at)
        for sid, state, provider_ref, sandbox_deleted_at in (
            RlSession.no_workspace_objects.filter(id__in=session_ids).values_list(
                "id", "state", "provider_ref", "sandbox_deleted_at"
            )
        )
    }
    deadline = time.monotonic() + _EPHEMERAL_REVOKE_SECONDS
    attempted = 0
    for _, key_id, run_id, session_id in candidates:
        if attempted >= _EPHEMERAL_REVOKE_BATCH or time.monotonic() >= deadline:
            break
        row = sessions_by_id.get(session_id)
        if row is not None and row[0] not in _TERMINAL:
            continue
        attempted += 1
        if revoke_ephemeral_sandbox_key(run_id, key_id=key_id):
            if row is None or not row[1] or row[2] is not None:
                _forget_rl_gateway_key_id(session_id)


def _is_server_platform_failure(session: RlSession) -> bool:
    """True only when the platform server itself recorded an infrastructure failure
    on the session row — never derived from untrusted sandbox SSE output."""
    if session.state == RlSession.State.FAILED:
        return True
    if session.cancel_reason in _SERVER_PLATFORM_CANCEL_REASONS:
        return True
    failure = session.failure
    if isinstance(failure, Mapping) and failure.get("code"):
        return True
    return False


def _resolve_platform_gateway_usage(session: RlSession) -> _PlatformGatewayUsage:
    """Read authoritative platform-side gateway metering for an RL session.

    When a per-session ephemeral key was minted, matches strictly on the
    platform-owned ``api_key_id`` via ``rl_gateway_metering.metered_tokens``
    (covering both stored ``AgentccRequestLog`` rows and ZDR-off
    ``AgentccRequestMetricBucket`` counters) across the platform org (current
    keys) and ``session.organization`` (pre-deploy in-flight keys) so sandbox
    code cannot evade attribution by altering ``x-agentcc-session-id``.
    """
    key_id, key_org_id = _lookup_rl_gateway_key(session.id)
    from django.core.exceptions import ValidationError

    try:
        if key_id:
            candidate_org_ids: list[str] = []
            for raw_org_id in (
                key_org_id,
                _current_platform_org_id(),
                str(session.organization_id or "").strip(),
            ):
                if raw_org_id and raw_org_id not in candidate_org_ids:
                    candidate_org_ids.append(raw_org_id)

            tok_total = 0
            req_count = 0
            for org_id in candidate_org_ids:
                org_tokens, org_requests = rl_gateway_metering.metered_tokens(
                    key_id, organization_id=org_id
                )
                tok_total += org_tokens
                req_count += org_requests
            if req_count > 0 or tok_total > 0:
                return _PlatformGatewayUsage(
                    request_count=req_count,
                    total_tokens=tok_total,
                    key_id=key_id,
                    source="gateway_ledger",
                )
            return _PlatformGatewayUsage(key_id=key_id)

        from agentcc.models.request_log import AgentccRequestLog

        agg = AgentccRequestLog.no_workspace_objects.filter(
            session_id=str(session.id),
            organization_id=session.organization_id,
            deleted=False,
        ).aggregate(
            req_count=Count("id"),
            tok_total=Sum("total_tokens"),
        )
        req_count = int(agg.get("req_count") or 0)
        tok_total = int(agg.get("tok_total") or 0)
        if req_count > 0 or tok_total > 0:
            return _PlatformGatewayUsage(
                request_count=req_count,
                total_tokens=tok_total,
                key_id=key_id,
                source="gateway_ledger",
            )
    except (DatabaseError, ImportError, ValidationError, ValueError, TypeError):
        logger.warning(
            "rl_platform_gateway_ledger_lookup_failed",
            session_id=str(session.id),
        )

    return _PlatformGatewayUsage(key_id=key_id)


def _emit_episode_usage(
    session: RlSession,
    record: Any,
    *,
    billable: bool = True,
    server_move_count: int = 0,
    server_platform_failure: bool = False,
) -> None:
    """Emit server-authoritative usage for a finished RL episode.

    Because built environments execute customer code inside the sandbox, the
    sandbox's SSE answer (``metadata.futureagi_usage`` and ``graded``) is
    untrusted:
    - Platform-side gateway metering (``AgentccRequestLog`` / ephemeral key
      usage) establishes an authoritative floor that sandbox code cannot
      reduce, forge as ``customer``-funded, or evade via ``graded=False``.
    - A sandbox-supplied ``failure_domain`` in ``PLATFORM_FAILURE_DOMAINS``
      never cancels billing; only a server-observed platform failure
      (``server_platform_failure=True``) waives the charge.
    - When the server observed turns/grading/gateway calls (``billable``,
      ``server_move_count > 0``, or gateway usage), a missing, malformed, or
      tiny sandbox usage amount cannot reduce the charge below the server- and
      gateway-observed minimum.
    """
    if server_platform_failure:
        return
    gateway_usage = _resolve_platform_gateway_usage(session)
    gateway_observed = gateway_usage.observed
    effective_billable = (
        bool(billable) or bool(server_move_count > 0) or gateway_observed
    )
    server_min_amount = (
        max(1, int(server_move_count), gateway_usage.authoritative_amount)
        if effective_billable
        else 0
    )
    if record is None:
        if server_min_amount <= 0:
            return
        valid = _valid_usage_record(session, _judge_usage_record(session))
    else:
        valid = _valid_usage_record(session, record)
        if valid is None:
            if server_min_amount <= 0:
                return
            valid = _valid_usage_record(session, _judge_usage_record(session))
    if valid is None:  # pragma: no cover - the platform's own record always passes
        logger.error(
            "rl_episode_usage_floor_record_rejected", session_id=str(session.id)
        )
        return
    # Never trust a sandbox-claimed platform failure domain to waive billing.
    if valid.get("failure_domain") in PLATFORM_FAILURE_DOMAINS:
        logger.warning(
            "rl_usage_untrusted_platform_failure_domain_ignored",
            session_id=str(session.id),
            claimed_failure_domain=valid.get("failure_domain"),
        )
        valid["failure_domain"] = "agent"
    # Never allow sandbox code to forge customer-funded billing when platform
    # gateway calls or a server-minted ephemeral gateway key were used.
    if (gateway_observed or gateway_usage.key_id) and valid.get(
        "funding"
    ) != "platform":
        logger.warning(
            "rl_usage_untrusted_funding_overridden",
            session_id=str(session.id),
            claimed_funding=valid.get("funding"),
            gateway_source=gateway_usage.source,
        )
        valid["funding"] = "platform"
    sandbox_amount = int(valid.get("amount") or 0)
    amount = (
        max(sandbox_amount, server_min_amount)
        if server_min_amount > 0
        else sandbox_amount
    )
    if amount <= 0:
        return
    if gateway_observed and sandbox_amount < gateway_usage.authoritative_amount:
        logger.warning(
            "rl_usage_underreported_amount_overridden",
            session_id=str(session.id),
            sandbox_amount=sandbox_amount,
            gateway_amount=gateway_usage.authoritative_amount,
            gateway_source=gateway_usage.source,
        )
    valid["amount"] = amount
    if gateway_observed:
        valid["metering_source"] = gateway_usage.source
    elif server_min_amount > sandbox_amount:
        valid["metering_source"] = "server_floor"
    else:
        valid["metering_source"] = "sandbox_reconciled"
    valid["gateway_request_count"] = gateway_usage.request_count
    valid["gateway_total_tokens"] = gateway_usage.total_tokens
    transaction.on_commit(lambda: _emit_usage_event(session=session, record=valid))


def _charge_finished_episode(
    session: RlSession,
    record: Any,
    *,
    billable: bool = False,
    server_move_count: int = 0,
    server_platform_failure: bool = False,
) -> None:
    """A session on its own metering key is charged what the gateway logged on that key, once
    the gateway has flushed its logs (``rl_gateway_metering``); the sandbox's record is then
    only a hint. Any other session is charged the sandbox's record with server floor guards."""
    if server_platform_failure:
        return
    if not getattr(session, "metering_gateway_key_id", ""):
        _emit_episode_usage(
            session,
            record,
            billable=billable,
            server_move_count=server_move_count,
            server_platform_failure=False,
        )
        return
    session_id = session.id
    transaction.on_commit(
        lambda: rl_gateway_metering.schedule_or_charge_now(
            session_id,
            record,
            billable=billable,
            server_move_count=server_move_count,
        )
    )


def mark_customer_turn(session: RlSession) -> None:
    """Record on an unfinished session that at least one customer turn has run."""
    RlSession.no_workspace_objects.filter(
        Q(grading__isnull=True) | Q(grading={}),
        id=session.id,
        finished_at__isnull=True,
    ).update(grading={"customer_spoke": True})


def _is_metering_already_settled(session: Any) -> bool:
    if getattr(session, "metering_settled_at", None) is not None:
        return True
    if not isinstance(session, RlSession) or not getattr(session, "id", None):
        return False
    try:
        return RlSession.no_workspace_objects.filter(
            id=session.id, metering_settled_at__isnull=False
        ).exists()
    except DatabaseError:
        return False


def emit_interrupted_usage(session: RlSession) -> None:
    """Charge once when an episode stops mid-flight after at least one customer
    turn, server-observed move, or platform gateway call has run; never if it
    already finished normally.

    Sessions bound to a per-session metering key settle through
    ``rl_gateway_metering`` so gateway-logged tokens on that key are billed
    even when the episode is closed, deleted, or swept unfinished.
    """
    if session.finished_at is not None:
        return
    if _is_metering_already_settled(session):
        return
    grading = session.grading or {}
    prior_move_count = len(session.moves or [])
    key_id = str(getattr(session, "metering_gateway_key_id", "") or "")
    if key_id:
        has_activity = bool(grading.get("customer_spoke") or prior_move_count > 0)
        _charge_finished_episode(
            session,
            None,
            billable=has_activity,
            server_move_count=prior_move_count,
            server_platform_failure=_is_server_platform_failure(session),
        )
        return
    gateway_usage = _resolve_platform_gateway_usage(session)
    if not (
        grading.get("customer_spoke") or prior_move_count > 0 or gateway_usage.observed
    ):
        return
    _emit_episode_usage(
        session,
        None,
        billable=True,
        server_move_count=prior_move_count,
        server_platform_failure=_is_server_platform_failure(session),
    )


def _emit_usage_event(*, session: RlSession, record: dict) -> None:
    if is_oss():
        return
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit
    from simulate.services import rl_ledger

    occurred_at = (
        getattr(session, "metering_settled_at", None)
        or getattr(session, "ended_at", None)
        or getattr(session, "finished_at", None)
        or getattr(session, "sandbox_deleted_at", None)
        or getattr(session, "created_at", None)
        or timezone.now()
    )
    emit(
        UsageEvent(
            event_id=str(_usage_event_id(session)),
            org_id=str(session.organization_id),
            event_type=record["action"],
            amount=record["amount"],
            timestamp=occurred_at,
            properties={
                "source": "rl_session",
                "source_id": str(session.id),
                "scenario_key": session.task,
                "workspace_id": str(session.workspace_id or ""),
                "funding": record.get("funding", "platform"),
                "outcome": record.get("outcome", "completed"),
                "failure_domain": record.get("failure_domain"),
                "metering_source": record.get("metering_source", "sandbox_reconciled"),
                "gateway_request_count": int(record.get("gateway_request_count") or 0),
                "gateway_total_tokens": int(record.get("gateway_total_tokens") or 0),
            },
        )
    )
    rl_ledger.record_rl_episode_ledger_debit(
        session, record=record, occurred_at=occurred_at
    )


def check_key(request, env_name: str | None) -> dict[str, Any]:
    """What the calling key can train on, without opening a session: the environments it
    reaches, and for ``env_name`` how many train tasks it would get and the release and lock
    they come from. The key was already checked (authenticated, RL turned on for its
    organization); an environment it can't reach is the usual 404."""
    body: dict[str, Any] = {
        "ok": True,
        "bound_environment_id": (
            str(bound_environment_id(request))
            if bound_environment_id(request)
            else None
        ),
        "environments": list_environments(request),
        "environment": None,
    }
    if not env_name:
        return body
    playable = resolve_playable(request, env_name)
    body["environment"] = {
        "env_name": playable.public_name,
        "train_tasks": len(playable.train_tasks()),
        "lock": playable.label,
        "ready": playable.lock is None,
        "release": playable.release_record,
        "reward_version": REWARD_VERSION,
    }
    return body


def reward_version(session: RlSession) -> str | None:
    """The definition that scored this attempt's reward."""
    return (session.grading or {}).get("reward_definition") or (
        session.release or {}
    ).get("reward_version")


def session_view(session: RlSession) -> dict[str, Any]:
    """What the trainer and the user read back about one session. The grading block is the
    one the trainer already received; no hidden check or test answer is ever stored."""
    grading = session.grading or {}
    return {
        "session_id": str(session.id),
        "task": session.task or None,
        "split": session.split or "train",
        "release": session.release,
        "reward_version": reward_version(session),
        "weighted_reward_definition": session.weighted_reward or None,
        "status": session.outcome,
        "ended": grading.get("ended"),
        "reward": session.reward
        if session.outcome in ("complete", "step_limit")
        else None,
        "scored": session.outcome in ("complete", "step_limit"),
        "grading": grading or None,
        "cancel_reason": session.cancel_reason or None,
        "moves": session.moves or [],
        "moves_truncated": bool(session.moves_truncated),
        "training_run": (
            session.training_run.name if session.training_run is not None else None
        ),
        "round": session.round,
        "checkpoint": session.checkpoint or None,
        "opened_at": session.created_at.isoformat() if session.created_at else None,
        "finished_at": session.finished_at.isoformat() if session.finished_at else None,
        "ended_at": session.ended_at.isoformat() if session.ended_at else None,
    }


def _rl_base_scheme(request: HttpRequest) -> str:
    """Derive the public scheme from ``BASE_URL`` so proxy-terminated TLS emits ``https``."""
    base_url = getattr(settings, "BASE_URL", "") or ""
    scheme = urlsplit(base_url).scheme
    return scheme or request.scheme or "https"


def rl_api_base_url(request: HttpRequest) -> str:
    """Return the stock-client base URL for the RL API.

    When ``RL_API_HOSTS`` is configured, return ``<scheme>://<first RL host>``
    using the scheme from ``BASE_URL`` (preserving any non-default port from
    ``request.get_host()``); otherwise fall back to ``/simulate/api/rl/v1`` on the
    request's host, with the scheme the caller used (``_rl_fallback_scheme``): behind a
    TLS-terminating proxy the request itself arrives as plain http.
    """
    rl_hosts = getattr(settings, "RL_API_HOSTS", ()) or ()
    for raw_host in rl_hosts:
        rl_domain, rl_port = split_domain_port(raw_host.strip().lower())
        rl_domain = rl_domain.rstrip(".")
        if not rl_domain or "*" in rl_domain or rl_domain.startswith(".") or rl_port:
            continue
        _, req_port = split_domain_port(request.get_host())
        netloc = f"{rl_domain}:{req_port}" if req_port else rl_domain
        return f"{_rl_base_scheme(request)}://{netloc}"
    absolute = urlsplit(request.build_absolute_uri("/simulate/api/rl/v1"))
    return urlunsplit(absolute._replace(scheme=_rl_fallback_scheme(request, absolute)))


def _rl_fallback_scheme(request: HttpRequest, absolute: SplitResult) -> str:
    """The scheme the caller reached us on. A request for ``BASE_URL``'s own host takes
    ``BASE_URL``'s scheme whatever it arrived as: TLS ends at the load balancer, and the
    proxy behind it forwards plain http. Any other host takes https only when a proxy
    says so (``X-Forwarded-Proto: https``), else the request's own scheme, so a LAN
    address or localhost serving plain http is never handed an https address. The
    header only shapes the address handed back to the same caller. With the self-hosted
    default ``BASE_URL`` of ``http://localhost:8000`` behind a TLS proxy the address stays
    http; set ``BASE_URL`` to the https address to get https."""
    base_url = getattr(settings, "BASE_URL", "") or ""
    base_host = (urlsplit(base_url).hostname or "").rstrip(".")
    if base_host and (absolute.hostname or "").rstrip(".") == base_host:
        return _rl_base_scheme(request)
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
    if forwarded.lower() == "https":
        return "https"
    return absolute.scheme


def trainer_key_of(environment: HostedHarnessJob) -> dict[str, Any] | None:
    """The active RL trainer key a trainer can use on ``environment``, masked, or None so the
    screen offers to make one. A key bound to this environment comes before one that reaches
    every environment of its workspace; the newest of each first. A key with no workspace is
    left out: which workspace it reaches is decided per call."""
    from accounts.models import OrgApiKey
    from model_hub.models.api_key import mask_key

    reaches = Q(simulation_environment_id=environment.id)
    if environment.workspace_id is not None:
        reaches |= Q(
            simulation_environment_id__isnull=True,
            workspace=environment.workspace_id,
        )
    key = (
        OrgApiKey.no_workspace_objects.filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
            reaches,
            organization=environment.organization_id,
            type="rl_trainer",
            enabled=True,
        )
        .order_by(F("simulation_environment_id").desc(nulls_last=True), "-created_at")
        .first()
    )
    if key is None:
        return None
    return {
        "id": str(key.id),
        "name": key.name,
        "api_key": mask_key(key.api_key),
        "scope": "environment" if key.simulation_environment_id else "workspace",
        "created_at": key.created_at.isoformat(),
        "expires_at": key.expires_at.isoformat() if key.expires_at else None,
    }


def rl_access(
    request,
    environment_id,
    *,
    extra_attempts: Callable[[HostedHarnessJob], list[dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    """What the RL access tab shows for one of the caller's environments, or None if it
    cannot see it: the active lock with its train and test task counts, the address and names
    a trainer uses, and its attempts, newest first. ``extra_attempts`` adds rows of another
    kind ("train my model" episodes) for the same environment."""
    from simulate.services.browser_surface import (
        effective_surface_metadata,
        surface_summary_from_metadata,
    )
    from simulate.services.harness_environment import environment_name

    environment = rl_environments(request).filter(id=environment_id).first()
    if environment is None:
        return None
    from simulate.services.hosted_harness import (
        authored_contract_data,
        stage_output_data,
    )

    env_surface = surface_summary_from_metadata(
        effective_surface_metadata(environment.payload),
        contract=authored_contract_data(environment),
        certification=stage_output_data(environment, "cua_certification"),
        coverage=stage_output_data(environment, "procedural_coverage"),
    )
    lock = (
        HarnessLockedVersion.no_workspace_objects.filter(
            environment=environment, unlocked_at__isnull=True
        )
        .select_related("environment_version", "suite_version")
        .order_by("-locked_at")
        .first()
    )
    cua_refusal = rl_built.cua_rl_refusal(environment)
    available, reason, reason_code = rl_availability(environment, lock, cua_refusal)
    body: dict[str, Any] = {
        "environment_id": str(environment.id),
        "locked": lock is not None,
        "lock": None,
        "surface": env_surface,
        "trainer_key": trainer_key_of(environment),
        "rl_available": available,
        "reason": reason,
        "unavailable_reason": reason_code,
        "sessions": [],
    }
    if lock is None:
        return body
    playable = Playable.of(lock)
    splits = list(playable.roster.values())
    train_tasks = playable.train_tasks()
    served = playable.servable and len(train_tasks) > 0 and cua_refusal is None
    body["lock"] = {
        "id": str(lock.id),
        "label": lock.label,
        "locked_at": lock.locked_at.isoformat(),
        # Whether the environment has a newer scenario or environment version than the
        # lock froze, and since when.
        **lock_drift(lock, environment, default_pair(environment)),
        "train_tasks": splits.count("train"),
        "test_tasks": splits.count("test"),
        "servable_train_tasks": len(train_tasks),
        "unserved_count": len(playable.unserved),
        # A sealed release, or a bundle built from the user's agent, is what "train my whole
        # agent" serves; without either only "train my model" can run this environment.
        "served_to_trainers": served,
        "env_name": playable.public_name if served else None,
        # "Train my model" names the environment itself, released or not.
        "model_env_name": environment_name(environment),
        "base_url": rl_api_base_url(request),
        "reward_version": REWARD_VERSION,
    }
    # A session that ended without ever starting an episode (opened to list tasks, say) is no
    # attempt, so the screen leaves it out; the trainer's own sessions list keeps it.
    sessions = (
        RlSession.no_workspace_objects.filter(
            locked_version__environment=environment, test_evaluation__isnull=True
        )
        .select_related("training_run")
        .exclude(task="", state__in=(RlSession.State.CLOSED, RlSession.State.EXPIRED))
        .order_by("-created_at")[:50]
    )
    rows = []
    for session in sessions:
        row = session_view(session)
        row.pop("moves")
        rows.append({"kind": "whole_agent", "run_id": None, "episode_id": None, **row})
    if extra_attempts is not None:
        rows.extend(extra_attempts(environment))
        rows.sort(key=lambda row: row.get("opened_at") or "", reverse=True)
    body["sessions"] = rows[:50]
    return body


def sessions_of(
    request, env_name: str | None, *, limit: int = 100
) -> list[dict[str, Any]]:
    """The caller's sessions on one environment (or on every environment it may see),
    newest first, without their moves."""
    sessions = rl_scope(
        request,
        RlSession.no_workspace_objects.filter(
            test_evaluation__isnull=True
        ).select_related("training_run"),
        "locked_version__environment_id",
    )
    if env_name and READY_NAME_SEPARATOR in env_name:
        environment, _, suite = env_name.partition(READY_NAME_SEPARATOR)
        sessions = sessions.filter(
            locked_version__isnull=True,
            release__environment__name=environment,
            release__suite__name=suite,
        )
    elif env_name:
        sessions = sessions.filter(
            locked_version__isnull=False, release__environment__name=env_name
        )
    rows = []
    for session in sessions.order_by("-created_at")[:limit]:
        row = session_view(session)
        row.pop("moves")
        rows.append(row)
    return rows


def _default_rl_sandbox_shape() -> tuple[float, float]:
    """Derive default RL sandbox shape from the same settings _boot launches with."""
    default_vcpu = float(getattr(settings, "ALK_E2B_TEMPLATE_CPU_UNITS", 4) or 4)
    default_ram_mb = float(
        getattr(settings, "ALK_E2B_TEMPLATE_MEMORY_MB", 8192) or 8192
    )
    return default_vcpu, round(default_ram_mb / 1024.0, 4)


def _rl_sandbox_allocated_shape(session: RlSession) -> tuple[float, float]:
    """Return (vcpu, ram_gib) allocated for this RL session sandbox."""
    default_vcpu, default_ram_gib = _default_rl_sandbox_shape()
    vcpu = getattr(session, "sandbox_vcpu", None)
    ram_gib = getattr(session, "sandbox_ram_gib", None)
    if vcpu is None or ram_gib is None:
        try:
            lock = getattr(session, "locked_version", None)
            env = getattr(lock, "environment", None) if lock is not None else None
            payload = getattr(env, "payload", None) or {}
            runtime = payload.get("runtime") if isinstance(payload, dict) else {}
            if isinstance(runtime, dict):
                vcpu = vcpu if vcpu is not None else runtime.get("vcpu")
                ram_gib = ram_gib if ram_gib is not None else runtime.get("ram_gib")
        except Exception as exc:  # noqa: BLE001 - fall back to default shape safely
            logger.debug("rl_sandbox_shape_lookup_fallback", error=str(exc))
    try:
        vcpu_f = float(vcpu) if vcpu is not None and float(vcpu) > 0 else default_vcpu
    except (TypeError, ValueError):
        vcpu_f = default_vcpu
    try:
        ram_f = (
            float(ram_gib)
            if ram_gib is not None and float(ram_gib) > 0
            else default_ram_gib
        )
    except (TypeError, ValueError):
        ram_f = default_ram_gib
    return vcpu_f, ram_f


def _platform_failed_to_boot(session: RlSession) -> bool:
    """Whether the boot failed before the customer's environment was asked to serve, so
    the environment cannot be the cause. A start that hangs or is refused is billed."""
    failure = getattr(session, "failure", None)
    return isinstance(failure, Mapping) and bool(failure.get(_FAILED_BEFORE_SERVE))


def _sandbox_started_at(session: RlSession) -> datetime | None:
    """When the session's present sandbox was made: its slot took the sandbox's id then.
    Without a slot, when the boot was claimed, which includes any wait for capacity."""
    from simulate.models import SandboxSlot

    created_at = None
    if isinstance(session, RlSession) and session.provider_ref:
        created_at = (
            SandboxSlot.no_workspace_objects.filter(
                kind=SandboxSlot.Kind.RL_SESSION,
                owner_id=str(session.id),
                provider_ref=session.provider_ref,
                acquired_at__isnull=False,
            )
            .order_by("acquired_at")
            .values_list("acquired_at", flat=True)
            .first()
        )
    return (
        created_at
        or getattr(session, "boot_started_at", None)
        or getattr(session, "created_at", None)
    )


def _emit_rl_sandbox_runtime_events(session: RlSession, *, deleted_at=None) -> int:
    """OME-1601: Emit one sandbox_vcpu_seconds and one sandbox_ram_gib_seconds
    UsageEvent per RL training session for its allocated shape, from the creation of its
    sandbox to the delete. None when the platform failed to boot it.
    """
    if is_oss():
        return 0
    org_id = getattr(session, "organization_id", None)
    if not org_id or _platform_failed_to_boot(session):
        return 0
    start_ts = _sandbox_started_at(session)
    end_ts = (
        deleted_at or getattr(session, "sandbox_deleted_at", None) or timezone.now()
    )
    if start_ts is None or end_ts is None:
        return 0
    elapsed_s = max(
        0.0, min(float(MAX_SESSION_SECONDS), (end_ts - start_ts).total_seconds())
    )
    if elapsed_s <= 0.0:
        return 0
    vcpu, ram_gib = _rl_sandbox_allocated_shape(session)
    from ee.usage.schemas.event_types import V2BillingEventType
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.emitter import emit

    emitted = 0
    base_props = {
        "session_id": str(session.id),
        "workspace_id": str(getattr(session, "workspace_id", None) or ""),
        "provider_ref": str(getattr(session, "provider_ref", "") or ""),
        "vcpu": vcpu,
        "ram_gib": ram_gib,
        "active_seconds": round(elapsed_s, 3),
        "source": "rl_session",
    }
    vcpu_seconds = round(elapsed_s * vcpu, 4)
    ram_gib_seconds = round(elapsed_s * ram_gib, 4)
    for event_type, amount in (
        (V2BillingEventType.SANDBOX_VCPU_SECONDS, vcpu_seconds),
        (V2BillingEventType.SANDBOX_RAM_GIB_SECONDS, ram_gib_seconds),
    ):
        emit(
            UsageEvent(
                org_id=str(org_id),
                event_type=event_type,
                amount=amount,
                event_id=str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"rl-sandbox:{session.id}:{event_type.value}",
                    )
                ),
                properties=dict(base_props),
            )
        )
        emitted += 1
    from simulate.services import rl_ledger

    rl_ledger.record_rl_sandbox_ledger_debits(
        session,
        vcpu_seconds=vcpu_seconds,
        ram_gib_seconds=ram_gib_seconds,
        occurred_at=end_ts,
    )
    return emitted
