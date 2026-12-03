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

import json
import logging
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import requests
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Least
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    HarnessSuiteRelease,
    HostedHarnessJob,
    RlSession,
)
from simulate.models.harness_versioning import HashKind, TaskSplit
from simulate.services import hosted_sandbox, rl_built
from simulate.services.harness_environment import environment_name
from simulate.services.harness_provider import request_organization, scope_jobs
from simulate.services.harness_usage import require_harness_call_usage
from simulate.services.harness_versioning.locked_versions import locked_version_splits
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import (
    SandboxCommandRequest,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxPreview,
)
from simulate.services.sandbox_relay import (
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    RESPONSE_HEADERS_TO_SKIP,
    sandbox_preview,
    target_url,
)

logger = logging.getLogger(__name__)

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
_READY_TIMEOUT_SECONDS = 120
# A tool call streams for as long as the episode's world takes; the gap between chunks is bounded.
_RELAY_TIMEOUT = (10.0, 300.0)
_LIVE = (RlSession.State.OPEN, RlSession.State.STARTING, RlSession.State.READY)
_TERMINAL = (
    RlSession.State.CLOSED,
    RlSession.State.EXPIRED,
    RlSession.State.FAILED,
)
_SWEEP_BATCH = 100
_SANDBOX_LOST = {
    "code": "sandbox_lost",
    "message": "the session's sandbox stopped answering; open a new session",
}
_BOOT_TIMED_OUT = {
    "code": "sandbox_start_timed_out",
    "message": "the session's sandbox did not start in time",
}


def _refuse(code: str, message: str, status_code: int) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status_code)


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


def _name(lock: HarnessLockedVersion, environment_release: Any) -> str:
    return (
        environment_release.name
        if environment_release is not None
        else environment_name(lock.environment)
    )


def served_name(lock: HarnessLockedVersion) -> str:
    """The ORS env_name of a lock, the one name path A and path B both give it: its release's
    name when its versions index sealed releases, so a prebuilt environment keeps the name it
    always had; otherwise the name of the environment it locks."""
    return _name(lock, served_releases(lock)[0])


@dataclass(frozen=True)
class Playable:
    lock: HarnessLockedVersion
    # Scenario key to split: the lock's roster as it locked it.
    roster: Mapping[str, str]
    environment_release: Any
    suite_release: Any
    # The scenarios a sandbox of a built lock said it cannot serve, with why; empty until a
    # first sandbox has served it (``rl_built``).
    unserved: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, lock: HarnessLockedVersion) -> Playable:
        return cls(
            lock,
            locked_version_splits(lock.id).splits,
            *served_releases(lock),
            unserved=rl_built.unserved(lock) if rl_built.is_built(lock) else {},
        )

    @property
    def built(self) -> bool:
        """Whether a sandbox serves it from the authoring archive of an environment built
        from the user's agent, rather than from sealed releases."""
        return rl_built.is_built(self.lock)

    @property
    def servable(self) -> bool:
        return self.built or None not in (self.environment_release, self.suite_release)

    @property
    def name(self) -> str:
        return _name(self.lock, self.environment_release)

    def train_tasks(self) -> list[str]:
        # Sorted, as the sandbox orders a split, so an index means the same task on both sides.
        return sorted(
            key
            for key, split in self.roster.items()
            if split == TaskSplit.TRAIN and key not in self.unserved
        )


def active_locks(request):
    """Active locks of environments the caller may see, latest first."""
    return HarnessLockedVersion.no_workspace_objects.filter(
        unlocked_at__isnull=True,
        environment__in=scope_jobs(
            HostedHarnessJob.no_workspace_objects.filter(
                organization=request_organization(request), environment__isnull=True
            ),
            request,
        ),
    ).order_by("-locked_at")


def _published_locks(request):
    """Active locks whose versions index sealed releases, which is what a trainer's sandbox runs."""
    return (
        active_locks(request)
        .filter(
            environment_version__hash_kind=HashKind.RELEASE,
            suite_version__hash_kind=HashKind.RELEASE,
        )
        .select_related("environment", "environment_version", "suite_version")
    )


def _named_releases(request):
    """The environment releases the caller's organization may use: its own and the system's."""
    from simulate.services.harness_releases import _usable

    return _usable(HarnessEnvironmentRelease, request_organization(request))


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
    )


def _listed(lock: HarnessLockedVersion) -> bool:
    """Whether a built lock is offered: playable, or only unreadable for now."""
    why = rl_built.refusal(lock)
    return why is None or why.retryable


def list_environments(request) -> list[str]:
    """The ORS names of every environment the caller may train on. A built name two
    environments share is listed once and refused when used (``environment_ambiguous``)."""
    return sorted(
        {
            *_named_releases(request)
            .filter(
                digest__in=_published_locks(request).values("environment_version__hash")
            )
            .values_list("name", flat=True),
            *(served_name(lock) for lock in _built_locks(request) if _listed(lock)),
        }
    )


def environment_ambiguous(env_name: str) -> HostedHarnessError:
    return _refuse(
        "environment_ambiguous",
        f"More than one environment is named {env_name!r}; rename one so the name"
        " picks a single environment.",
        409,
    )


def _built_playable(request, env_name: str) -> Playable | None:
    """The latest playable lock of the built environment named ``env_name``. None when no
    lock bears the name; when some do and none can be played, the refusal of the latest.
    Two environments bearing it are refused, never told apart by which lock is newer."""
    named = [lock for lock in _built_locks(request) if served_name(lock) == env_name]
    if len({lock.environment_id for lock in named}) > 1:
        raise environment_ambiguous(env_name)
    refused = None
    for lock in named:
        why = rl_built.refusal(lock)
        if why is None:
            return Playable.of(lock)
        refused = refused or why
    if refused is not None:
        raise refused
    return None


def resolve_playable(request, env_name: str | None) -> Playable:
    playable = None
    if env_name:
        lock = (
            _published_locks(request)
            .filter(
                environment_version__hash__in=_named_releases(request)
                .filter(name=env_name)
                .values("digest")
            )
            .first()
        )
        playable = (
            Playable.of(lock)
            if lock is not None
            else _built_playable(request, env_name)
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


def require_train_task(roster: Mapping[str, str], task_spec: object) -> None:
    """A handle in the lock's train split; a test handle is refused as its split is."""
    split = roster.get(str(task_spec))
    if split == TaskSplit.TEST:
        require_train_split(split)
    if split != TaskSplit.TRAIN:
        raise _refuse("unknown_task", "Unknown task.", 400)


def check_create(body: Mapping[str, object], playable: Playable) -> dict[str, object]:
    """Refuse a `/create` that names another environment or reaches a test task, by
    either form. Fails closed: a handle not in the train roster never reaches the sandbox.
    Returns the body to relay: the protocol's fields only, as vetted here."""
    named = body.get("env_name")
    if named not in (None, "") and named != playable.name:
        raise _refuse(
            "environment_mismatch", "env_name is not this session's environment.", 400
        )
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
    if playable.built and task_spec is None and "index" in vetted:
        # A built sandbox leaves out scenarios it cannot run, so its index counts fewer tasks
        # than the lock's train list until a first sandbox has told which. Pass the handle,
        # which means one task.
        train, index = playable.train_tasks(), vetted.pop("index")
        if type(index) is not int or not 0 <= index < len(train):
            raise _refuse("invalid_index", "Invalid index", 400)
        vetted = {
            **{field: vetted[field] for field in vetted if field != "split"},
            "task_spec": train[index],
        }
    # `index` picks within the train split checked above; the sandbox validates its type.
    return vetted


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


def open_session(request, playable: Playable) -> RlSession:
    """A session holds no sandbox until its first episode."""
    require_admissions_open()
    now = timezone.now()
    return RlSession.no_workspace_objects.create(
        organization=playable.lock.environment.organization,
        workspace=playable.lock.environment.workspace,
        locked_version=playable.lock,
        api_key=getattr(request, "org_api_key", None),
        sandbox_token=secrets.token_urlsafe(32),
        last_seen_at=now,
        expires_at=now + timedelta(seconds=IDLE_SECONDS),
    )


def session_of(request, session_id: str | None) -> RlSession:
    """The caller's session in any state; another organization's or workspace's is a 404."""
    if not session_id:
        raise _refuse("session_id_missing", "missing X-Session-ID header", 400)
    try:
        key = uuid.UUID(session_id)
    except ValueError:
        key = None
    session = (
        scope_jobs(
            RlSession.no_workspace_objects.select_related(
                "locked_version__environment",
                "locked_version__environment_version",
                "locked_version__suite_version",
            ).filter(id=key, organization=request_organization(request)),
            request,
        ).first()
        if key
        else None
    )
    if session is None:
        raise _refuse("session_not_found", f"unknown session {session_id}", 404)
    return session


def live_session(request, session_id: str | None) -> RlSession:
    """The caller's live session with its idle deadline moved forward, or the refusal for
    one that has ended: 410, with the code saying how."""
    session = session_of(request, session_id)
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
                F("created_at") + timedelta(seconds=MAX_SESSION_SECONDS),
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
    if refreshed:
        return session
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


def starting_response() -> HttpResponse:
    """The stock client's signal to keep retrying while a backend comes up."""
    response = HttpResponse(
        json.dumps(
            {
                "error": "session_starting",
                "message": "the session's sandbox is starting",
                "retryable": True,
            }
        ),
        status=503,
        content_type="application/json",
    )
    response["X-Backend-State"] = "starting"
    response["Retry-After"] = str(STARTING_RETRY_SECONDS)
    return response


def ensure_booting(session: RlSession) -> bool:
    """Start the session's sandbox once; True when it already serves. A sandbox starts only
    within the organization's plan and its cap on sandboxes held at once."""
    if session.state == RlSession.State.READY:
        return True
    if session.state == RlSession.State.OPEN:
        require_admissions_open()
        _require_sandbox_capacity(session)
        require_harness_call_usage(session.locked_version.environment)
    claimed = RlSession.no_workspace_objects.filter(
        id=session.id, state=RlSession.State.OPEN
    ).update(state=RlSession.State.STARTING, boot_started_at=timezone.now())
    if claimed:
        try:
            _start_boot(session.id)
        except Exception as exc:
            # Unclaimed, so the trainer's retry boots it; nothing was started to clean up.
            RlSession.no_workspace_objects.filter(
                id=session.id, state=RlSession.State.STARTING
            ).update(state=RlSession.State.OPEN, boot_started_at=None)
            logger.exception("rl session boot not scheduled session=%s", session.id)
            raise HostedHarnessError(
                "sandbox_start_unavailable",
                "the session's sandbox could not be started; retry",
                status_code=503,
                retryable=True,
            ) from exc
    return False


def _require_sandbox_capacity(session: RlSession) -> None:
    # shortcut: count-then-claim lets concurrent first episodes overshoot the cap by a few;
    # lock the organization's row if that ever matters.
    held = RlSession.no_workspace_objects.filter(
        organization_id=session.organization_id,
        state__in=(RlSession.State.STARTING, RlSession.State.READY),
        expires_at__gt=timezone.now(),
    ).count()
    if held >= MAX_LIVE_SANDBOXES_PER_ORGANIZATION:
        raise _refuse(
            "rl_session_limit",
            f"At most {MAX_LIVE_SANDBOXES_PER_ORGANIZATION} sessions may run an episode "
            "at once; close one first.",
            429,
        )


def _start_boot(session_id) -> None:
    from temporalio.common import WorkflowIDConflictPolicy

    from simulate.tasks.rl_sessions import boot_rl_session

    boot_rl_session.apply_async(
        args=[str(session_id)],
        task_id=f"rl-session-boot-{session_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


def close_session(session: RlSession) -> None:
    """`/delete_session`: the session records that it was closed; the sweep deletes its
    sandbox, so the trainer never waits on the provider."""
    RlSession.no_workspace_objects.filter(id=session.id, state__in=_LIVE).update(
        state=RlSession.State.CLOSED, ended_at=timezone.now()
    )


def _delete_sandbox(session_id) -> bool:
    """Delete a session's sandbox and record it. A failure records nothing, so the sweep
    retries; the session's own outcome is never touched here."""
    session = RlSession.no_workspace_objects.get(id=session_id)
    if not session.provider_ref or session.sandbox_deleted_at is not None:
        return True
    provider = hosted_sandbox.get_sandbox_provider()
    try:
        if not provider.delete(
            provider.get(session.provider_ref, request_timeout=15),
            timeout=120,
            wait=True,
        ):
            return False
    except SandboxNotFoundError:
        pass
    except Exception:
        logger.exception("rl session sandbox deletion failed session=%s", session_id)
        return False
    RlSession.no_workspace_objects.filter(id=session_id).update(
        sandbox_deleted_at=timezone.now()
    )
    return True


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
    """End lapsed sessions and delete every ended session's sandbox still standing."""
    timed_out, expired = _end_lapsed(timezone.now())
    pending = list(
        RlSession.no_workspace_objects.filter(
            state__in=_TERMINAL, sandbox_deleted_at__isnull=True
        )
        .exclude(provider_ref="")
        .order_by("ended_at")
        .values_list("id", flat=True)[:_SWEEP_BATCH]
    )
    deleted = sum(_delete_sandbox(session_id) for session_id in pending)
    return {
        "boot_timeouts": timed_out,
        "expired": expired,
        "sandboxes_deleted": deleted,
        "delete_failures": len(pending) - deleted,
    }


# --- booting a sandbox for a session -----------------------------------------------------


def _release_archives(lock: HarnessLockedVersion) -> list[tuple[str, bytes]]:
    """The lock's two sealed releases, each with the directory it lands in under BUNDLE_ROOT."""
    from simulate.services.harness_releases import _download

    environment, suite = served_releases(lock)
    if environment.parent_id is not None or suite.environment_id != environment.id:
        # The sandbox loads one environment release and a suite proved against it.
        raise _refuse(
            "environment_not_stageable",
            "This lock's releases extend another release, which training can't stage yet.",
            409,
        )
    return [
        ("environment", _download(environment.object_key)),
        ("suite", _download(suite.object_key)),
    ]


def _staged_archives(playable: Playable) -> list[tuple[str, str, bytes]]:
    """What the sandbox unpacks to serve a lock, each as (part, directory under BUNDLE_ROOT,
    tar.gz). A built lock's authoring tree is BUNDLE_ROOT itself, and its source archive is
    rooted at `source/`."""
    if playable.built:
        return [
            (part, "", body) for part, body in rl_built.staged_archives(playable.lock)
        ]
    if not playable.servable:
        raise rl_built.not_built()
    return [(part, part, body) for part, body in _release_archives(playable.lock)]


def _wait_until_up(preview) -> None:
    deadline = time.monotonic() + _READY_TIMEOUT_SECONDS
    while True:
        try:
            if (
                requests.get(
                    target_url(preview.url, "health", ""),
                    headers=dict(preview.headers),
                    timeout=5,
                ).status_code
                == 200
            ):
                return
        except requests.RequestException:
            pass
        if time.monotonic() > deadline:
            raise _refuse(
                "sandbox_not_ready", "the session's sandbox did not start", 503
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


def boot(session_id) -> None:
    """Start the session's sandbox, stage its lock's releases and ask it to serve them. On
    any failure the session records a public code and its sandbox is deleted."""
    try:
        _boot(session_id)
    except Exception as exc:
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
            logger.exception("rl session boot failed session=%s", session_id)
        RlSession.no_workspace_objects.filter(
            id=session_id, state=RlSession.State.STARTING
        ).update(
            state=RlSession.State.FAILED,
            failure={"code": public.code, "message": public.message},
            ended_at=timezone.now(),
        )
        _delete_sandbox(session_id)


def _boot(session_id) -> None:
    from simulate.services.hosted_harness_gateway import (
        _CHAT_RUNTIME_PATH,
        _SIMULATOR_SECRETS_PATH,
        MODEL_ROUTING_EXPORTS,
        _alk_source_overlay,
        _platform_simulator_material,
        _resolved_egress_domains,
        _validate_resolved_egress_domains,
    )

    session = RlSession.no_workspace_objects.select_related(
        "locked_version__environment",
        "locked_version__environment_version",
        "locked_version__suite_version",
    ).get(id=session_id)
    if session.state != RlSession.State.STARTING or session.provider_ref:
        return  # Ended meanwhile, or a replayed boot: one sandbox per session.
    lock = session.locked_version
    playable = Playable.of(lock)
    name = playable.name
    staged = _staged_archives(playable)
    # Resolved before a sandbox exists, so a secret that cannot be read starts none.
    secrets = rl_built.serve_secrets(lock) if playable.built else {}
    token = session.bearer()
    provider = hosted_sandbox.get_sandbox_provider()
    simulator_env = _platform_simulator_material()
    allowed_domains = _resolved_egress_domains(
        lock.environment.payload, {}, simulator_env
    )
    _validate_resolved_egress_domains(
        allowed_domains, max_domains=provider.max_egress_domains
    )
    sandbox = provider.create(
        SandboxLaunchSpec(
            cpu_units=2,
            memory_mb=4096,
            disk_gb=10,
            ttl_seconds=MAX_SESSION_SECONDS,
            os_user=str(getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control")),
            labels={"futureagi.rl_session": str(session.id)},
            allowed_domains=tuple(sorted(allowed_domains)),
            unrestricted_egress=bool(
                getattr(settings, "ALK_HOSTED_EGRESS_UNRESTRICTED", False)
            ),
        ),
        timeout=provider.create_timeout_seconds,
    )
    # Recorded at once, so a crash from here on still leaves the sweep a sandbox to delete.
    RlSession.no_workspace_objects.filter(id=session.id).update(
        provider_ref=str(sandbox.id)
    )
    for part, _directory, body in staged:
        sandbox.fs.upload_file(body, f"/work/rl-{part}.tar.gz")
    sandbox.fs.upload_file(
        json.dumps(simulator_env, sort_keys=True, separators=(",", ":")).encode(),
        _SIMULATOR_SECRETS_PATH,
    )
    overlay = _alk_source_overlay()
    if overlay is not None:
        sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")
    prepared = sandbox.process.exec(
        "".join(
            f"mkdir -p {BUNDLE_ROOT}/{directory} && "
            f"tar -xzf /work/rl-{part}.tar.gz -C {BUNDLE_ROOT}/{directory} && "
            f"rm /work/rl-{part}.tar.gz && "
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
        }
    )
    if overlay is not None:
        server_env["PYTHONPATH"] = "/work/alk-src"
    sandbox.process.create_session(_SERVER_SESSION)
    sandbox.process.execute_session_command(
        _SERVER_SESSION,
        SandboxCommandRequest(
            command="python -m fi.alk.harness.sandbox_server",
            env=server_env,
            run_async=True,
            suppress_input_echo=True,
        ),
    )
    preview = provider.create_preview_url(
        sandbox, SANDBOX_PORT, expires_in_seconds=MAX_SESSION_SECONDS
    )
    _wait_until_up(preview)
    headers = {**preview.headers, "Authorization": f"Bearer {token}"}
    built = playable.built
    served = requests.post(
        target_url(preview.url, "rl/serve", ""),
        json={
            "environment": name,
            "bundle_root": BUNDLE_ROOT,
            "roster": dict(playable.roster),
            **({"lanes": BUILT_LANES} if built else {}),
            **({"secrets": secrets} if secrets else {}),
        },
        headers=headers,
        # A built environment starts its world first: its database, and the agent's own build.
        timeout=(10.0, BUILT_SERVE_SECONDS if built else 120.0),
    )
    # A fresh sandbox serves once, so its 409 "already serving" is never ours to accept.
    if served.status_code != 200 or served.json().get("environment") != name:
        from simulate.services.hosted_harness_diagnostics import (
            _redact,
            _secret_fragments,
        )

        # A refusal may quote the request, which carried secret values: redacted whole,
        # before the cut, so no secret's prefix survives it.
        detail = _redact(
            served.text, _secret_fragments(one["value"] for one in secrets.values())
        )
        logger.warning(
            "rl serve refused session=%s status=%s detail=%s",
            session.id,
            served.status_code,
            # The head names what failed; a process's last output, the why, is the tail.
            detail if len(detail) <= 1500 else f"{detail[:300]} … {detail[-1200:]}",
        )
        raise _refuse(
            "sandbox_serve_failed", "the sandbox could not serve this lock", 503
        )
    if built:
        unserved = served.json().get("unserved") or {}
        rl_built.remember_unserved(lock, unserved)
        if unserved:
            logger.info(
                "rl built scenarios not served session=%s %s", session.id, unserved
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


def _upstream(
    session: RlSession,
    method: str,
    path: str,
    body: bytes,
    *,
    stream: bool,
    accept: str = "*/*",
) -> requests.Response:
    """One call to the session's sandbox. Only the protocol's own headers go upstream: the
    trainer's API key and cookies never leave Platform."""
    if len(body) > MAX_REQUEST_BYTES:
        raise _refuse("request_too_large", "request body is too large", 413)
    try:
        preview = _preview(session.provider_ref)
        upstream = requests.request(
            method,
            target_url(preview.url, path, ""),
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
            "rl relay failed session=%s: %s: %s", session.id, type(exc).__name__, exc
        )
        _PREVIEWS.pop(session.provider_ref, None)
        if _sandbox_gone(session):
            raise _sandbox_lost(session) from exc
        raise HostedHarnessError(
            "sandbox_unavailable",
            "the session's sandbox could not be reached",
            status_code=502,
            retryable=True,
        ) from exc
    if upstream.status_code == 502:
        # A provider's edge answers for a sandbox that is gone with a 502 of its own; a live
        # sandbox's 502 is its answer and is relayed as it came.
        _PREVIEWS.pop(session.provider_ref, None)
        if _sandbox_gone(session):
            upstream.close()
            raise _sandbox_lost(session)
    return upstream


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


def _sandbox_gone(session: RlSession) -> bool:
    """Whether the session's sandbox is definitely gone: the provider no longer has it, or it
    answers its health check with an error. Anything less certain, such as the provider's API
    or the network failing, keeps the session, and the failed call stays retryable."""
    try:
        preview = sandbox_preview(
            session.provider_ref, SANDBOX_PORT, expires_in_seconds=60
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
    return health.status_code != 200


def _too_large() -> HostedHarnessError:
    return HostedHarnessError(
        "response_too_large",
        "the sandbox's answer is larger than Platform relays",
        status_code=502,
    )


async def _chunks(
    upstream: requests.Response, *, event_stream: bool
) -> AsyncIterator[bytes]:
    # Off the request's thread: a slow chunk must hold neither it nor its teardown.
    read = sync_to_async(next, thread_sensitive=False)
    chunks = upstream.iter_content(chunk_size=None)
    sent = 0
    try:
        while (chunk := await read(chunks, None)) is not None:
            sent += len(chunk)
            if sent > MAX_RESPONSE_BYTES:
                # The status is sent, so the trainer must see the cut, never a short success.
                logger.warning("rl relay response cut at %s bytes", MAX_RESPONSE_BYTES)
                if event_stream:
                    yield b"\n\nevent: error\ndata: response_too_large\n\n"
                    return
                raise _too_large()
            yield chunk
    finally:
        upstream.close()


def relay(
    session: RlSession, method: str, path: str, body: bytes, *, accept: str = "*/*"
) -> StreamingHttpResponse:
    """Forward a protocol call to the session's sandbox and stream its answer back as it
    comes, so a long tool call's SSE reaches the trainer chunk by chunk."""
    upstream = _upstream(session, method, path, body, stream=True, accept=accept)
    if int(upstream.headers.get("Content-Length") or 0) > MAX_RESPONSE_BYTES:
        upstream.close()
        raise _too_large()
    event_stream = upstream.headers.get("Content-Type", "").startswith(
        "text/event-stream"
    )
    response = StreamingHttpResponse(
        _chunks(upstream, event_stream=event_stream), status=upstream.status_code
    )
    for name, value in upstream.headers.items():
        if name.lower() not in RESPONSE_HEADERS_TO_SKIP:
            response[name] = value
    return response


def relay_buffered(session: RlSession, method: str, path: str, body: bytes):
    """A call whose answer names the session: read whole, so the caller can answer with
    the trainer's session id instead of the sandbox's."""
    upstream = _upstream(session, method, path, body, stream=False)
    if len(upstream.content) > MAX_RESPONSE_BYTES:
        raise _too_large()
    return (
        upstream.status_code,
        upstream.content,
        upstream.headers.get("Content-Type", "application/json"),
    )
