"""New agent versions from changes made outside the credentials editor.

A push to a watched public GitHub repository (by webhook or by the poller), an
uploaded folder, a prompt edit or a settings edit each make the next agent version
through ``create_agent_version``; its check and activation follow as for any version.
"""

from __future__ import annotations

import copy
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote
from uuid import UUID

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.harness_agent_versions import (
    CONNECTED_OWNER,
    _agent_versions_unavailable,
    _busy,
    _default_lineage,
    _moved_by_hand_since,
    _outstanding_request,
    _requested_at,
    _side_row,
    agent_definition_owner,
    create_agent_version,
    environment_owned,
    lent_side_row,
    next_version_number,
    queue_check,
    requested_here,
    uploaded_fingerprint,
)
from simulate.services.harness_github import (
    GitHubResponse,
    ReadCredential,
    ReadStatus,
    _workspace_installation,
    background_read_allowed,
    github_get,
    read_credential,
    read_refused,
    safe_ref,
    safe_repository,
    short_ref,
    take_workspace_read,
    waiting_until_for_read,
)
from simulate.services.hosted_harness import HostedHarnessError

logger = logging.getLogger(__name__)

Status = HarnessAgentVersionRuntime.PreflightStatus
Trigger = HarnessAgentVersionRuntime.Trigger
SourceKind = HarnessAgentVersionRuntime.SourceKind

_SHA = re.compile(r"^[0-9a-f]{40}$")
_PINNED_REF = re.compile(r"^[0-9a-fA-F]{40}$")
_DAY = 86400
# A passed version an environment asked for from where it stands is observed, unless
# its move was held back by one of these: asking again moves it.
_ASK_AGAIN = (
    "environment_busy",
    "environment_not_ready",
    "rollback_unavailable",
    "validation_retry",
    "failed",
)
# A move held back by one of these this many times in a row may never be possible: no
# more asks.
_CAPPED_ASKS = ("rollback_unavailable", "validation_retry")
_ROLLBACK_ASKS = 3
# A pair read for a push is not read again for another this soon: the poller is.
_PUSH_COOLDOWN = 60
# Reads made in the background, by the poller or for a push: they leave GitHub's
# shared anonymous limit a reserve for interactive reads.
_BACKGROUND = ("poll", "webhook")
# Agent settings a person may change, by connector; anything else is refused.
# TODO: call_direction (read from the bundle contract, step 14), a different
# assistant_id / agent_id (a different agent) and the LiveKit URL (a credential).
_SETTINGS = {
    "phone": ("phone_number", "target_speaks_first"),
    "livekit": ("agent_name", "target_speaks_first"),
    "vapi": ("target_speaks_first",),
    "retell": ("target_speaks_first",),
}
_PROMPT_KINDS = (SourceKind.PROVIDER, SourceKind.PHONE, SourceKind.LIVEKIT)
# Environment metadata: the head a pre-versioning environment was first seen at.
_SEEN_KEY = "agent_source_seen"
# Environment metadata: GitHub's id for a source whose version doesn't record one.
_REPOSITORY_ID_KEY = "agent_source_repository_id"
# Environment metadata: the caller supplied a commit SHA, so branch pushes must not
# move this environment's default even when its source ref is a branch.
_EXPLICIT_COMMIT_KEY = "agent_source_explicit_commit"


@dataclass(frozen=True)
class WatchedSource:
    environment_id: UUID | None
    definition_id: UUID
    parent_version_id: UUID
    repository: str
    ref: str | None
    commit_sha: str | None
    organization_id: Any = None
    # GitHub's id for the repository: its head is read by id, never by a name a
    # later owner could take.
    repository_id: int | None = None
    connected: bool = False
    installation_id: str | None = None
    workspace_id: Any = None


@dataclass(frozen=True)
class HeadResult:
    status: ReadStatus
    sha: str | None = None
    reset_at: float | None = None


def _facts(environment: HostedHarnessJob) -> Any:
    """The facts the environment's default agent version stands for in its runs; a
    row a build recorded is none unless this is the build made from it."""
    from simulate.services.harness_versioning.backfill import effective_runtime

    return effective_runtime(
        environment,
        lent_side_row(environment, _side_row(environment.agent_version_id)),
        version=environment.agent_version,
    )


def watched_sources(
    *, repository: str | None = None, definition_id: Any = None
) -> list[WatchedSource]:
    """Live, pinned, built environments whose effective default agent version is a
    GitHub source, and connected agents on a GitHub source with no such
    environment; a private source is read through its installation. Optionally
    only those on ``repository`` (any case)."""
    jobs = HostedHarnessJob.no_workspace_objects.filter(
        environment__isnull=True,
        deleted=False,
        state=HostedHarnessJob.State.COMPLETED,
        agent_version__isnull=False,
        agent_version__deleted=False,
        agent_version__agent_definition__deleted=False,
    ).select_related("agent_version")
    # Narrows only, as below: a GitHub source by the payload (a legacy or unrecorded
    # default) or by the default's own side row.
    jobs = jobs.filter(
        Q(payload__source__kind=SourceKind.GITHUB)
        | Q(agent_version__harness_runtime__source_kind=SourceKind.GITHUB)
    )
    if definition_id is not None:
        jobs = jobs.filter(agent_version__agent_definition_id=definition_id)
    if repository is not None:
        # The facts come from each environment's effective version.
        jobs = jobs.filter(
            Q(payload__source__repository__iexact=repository)
            | Q(agent_version__harness_runtime__source__repository__iexact=repository)
        )
    found = []
    for job in jobs.order_by("created_at"):
        connected = agent_definition_owner(job) == "connected"
        if not connected and _busy(job):
            continue
        facts = _facts(job)
        if facts is None or facts.source_kind != SourceKind.GITHUB:
            continue
        source = facts.source or {}
        metadata = (job.payload or {}).get("metadata") or {}
        if metadata.get(_EXPLICIT_COMMIT_KEY) is True:
            continue
        built = (job.payload or {}).get("source") or {}
        access = (facts.agent_payload or {}).get("source_access") or {}
        visibility = access.get("visibility") or built.get("visibility")
        name = str(source.get("repository") or "")
        stored_ref = str(source.get("ref") or "")
        if not safe_repository(name) or _PINNED_REF.fullmatch(stored_ref):
            # A ref that is a commit never moves.
            continue
        if repository is not None and name.lower() != repository.lower():
            continue
        ref = short_ref(stored_ref)
        if ref is not None and not safe_ref(ref):
            continue
        recorded = metadata.get(_REPOSITORY_ID_KEY) or {}
        if str(recorded.get("repository") or "").lower() != name.lower():
            recorded = {}
        found.append(
            WatchedSource(
                environment_id=job.id,
                definition_id=job.agent_version.agent_definition_id,
                parent_version_id=job.agent_version_id,
                repository=name,
                ref=ref,
                # A version still naming the branch alone (a shared one is never
                # stamped) stands for the commit this environment's build checked out.
                commit_sha=source.get("commit_sha")
                or (
                    built.get("commit_sha")
                    if str(built.get("repository") or "").lower() == name.lower()
                    else None
                ),
                organization_id=job.organization_id,
                workspace_id=job.workspace_id,
                repository_id=access.get("repository_id") or recorded.get("id"),
                connected=connected,
                installation_id=_private_installation(visibility, access, built),
            )
        )
    watched = {one.definition_id for one in found if one.connected}
    found.extend(
        one
        for one in _connected_agents(repository=repository, definition_id=definition_id)
        if one.definition_id not in watched
    )
    return found


def _private_installation(
    visibility: Any, access: Mapping[str, Any], built: Mapping[str, Any]
) -> str | None:
    if visibility != "private":
        return None
    return str(access.get("installation_id") or built.get("installation_id") or "")


def _connected_agents(
    *, repository: str | None, definition_id: Any
) -> list[WatchedSource]:
    """Connected agents whose production version is a GitHub source, one each."""
    rows = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_payload__definition_owner=CONNECTED_OWNER,
        source_kind=SourceKind.GITHUB,
        agent_version__status=AgentVersion.StatusChoices.ACTIVE,
        agent_version__deleted=False,
        agent_definition__deleted=False,
    ).defer("credential_blob", "diff")
    if definition_id is not None:
        rows = rows.filter(agent_definition_id=definition_id)
    if repository is not None:
        rows = rows.filter(source__repository__iexact=repository)
    found: dict[Any, WatchedSource] = {}
    for row in rows.order_by("agent_definition_id", "-created_at"):
        if row.agent_definition_id in found:
            continue
        source = row.source or {}
        access = (row.agent_payload or {}).get("source_access") or {}
        name = str(source.get("repository") or "")
        stored_ref = str(source.get("ref") or "")
        ref = short_ref(stored_ref)
        if (
            not safe_repository(name)
            or _PINNED_REF.fullmatch(stored_ref)
            or (ref is not None and not safe_ref(ref))
        ):
            continue
        found[row.agent_definition_id] = WatchedSource(
            environment_id=None,
            definition_id=row.agent_definition_id,
            parent_version_id=row.agent_version_id,
            repository=name,
            ref=ref,
            commit_sha=source.get("commit_sha"),
            organization_id=row.organization_id,
            workspace_id=row.workspace_id,
            repository_id=access.get("repository_id"),
            connected=True,
            installation_id=_private_installation(access.get("visibility"), access, {}),
        )
    return list(found.values())


def _outcome_key(watched: WatchedSource) -> str:
    return str(watched.environment_id or watched.definition_id)


def read_head(
    watched: WatchedSource,
    *,
    purpose: str,
    credential: ReadCredential | None = None,
) -> HeadResult:
    """Read private heads through their installation. For public heads, use the
    caller's credential or request one with anonymous fallback."""
    if watched.installation_id is None:
        if credential is not None:
            return github_head(
                watched.repository,
                watched.ref,
                credential=credential,
                purpose=purpose,
                repository_id=watched.repository_id,
            )
        with read_credential(
            watched.organization_id, watched.workspace_id, allow_public=True
        ) as held:
            return github_head(
                watched.repository,
                watched.ref,
                credential=held,
                purpose=purpose,
                repository_id=watched.repository_id,
            )
    if not watched.installation_id:
        return HeadResult("error")
    from integrations.services.github_app import (
        GitHubAppError,
        branch_head,
        installation_connected,
    )

    if not installation_connected(
        organization_id=watched.organization_id,
        workspace_id=watched.workspace_id,
        installation_id=watched.installation_id,
    ):
        logger.info(
            "harness_agent_private_head_disconnected definition=%s",
            watched.definition_id,
        )
        return HeadResult("error")

    try:
        sha = branch_head(
            watched.installation_id,
            repository=watched.repository,
            repository_id=watched.repository_id,
            ref=watched.ref,
        )
    except GitHubAppError:
        logger.warning(
            "harness_agent_private_head_unreadable definition=%s",
            watched.definition_id,
            exc_info=True,
        )
        return HeadResult("error")
    if sha is None:
        return HeadResult("not_found")
    return HeadResult("ok", sha) if _SHA.fullmatch(sha) else HeadResult("error")


def _pair(watched: WatchedSource) -> tuple[str, str | None]:
    """The (repository, ref) a head is read for: by GitHub's id once it is known."""
    name = watched.repository.lower()
    if watched.repository_id is not None:
        name = f"{name}#{watched.repository_id}"
    return name, watched.ref


Scope = tuple[str, ...]
Read = tuple[tuple[str, str | None], Scope]
FALLBACK_SCOPE: Scope = ("fallback",)


def _scope(
    watched: WatchedSource, known: dict[tuple[Any, Any, str | None], Scope]
) -> Scope:
    key = (watched.organization_id, watched.workspace_id, watched.installation_id)
    if key not in known:
        known[key] = _read_scope(watched)
    return known[key]


def _read_scope(watched: WatchedSource) -> Scope:
    if watched.installation_id is None:
        installation = _workspace_installation(
            watched.organization_id, watched.workspace_id
        )
        return ("workspace", installation) if installation else FALLBACK_SCOPE
    from integrations.services.github_app import installation_connected

    if watched.installation_id and installation_connected(
        organization_id=watched.organization_id,
        workspace_id=watched.workspace_id,
        installation_id=watched.installation_id,
    ):
        return ("private", watched.installation_id)
    return (
        "unavailable",
        str(watched.organization_id),
        str(watched.workspace_id),
        watched.installation_id,
    )


def _read_name(pair: tuple[str, str | None], scope: Scope) -> str:
    return f"{pair[0]}:{pair[1] or 'HEAD'}:{':'.join(scope)}"


def _head_key(
    repository: str, ref: str | None, repository_id: int | None = None
) -> str:
    return f"harness:gh-head:{repository_id or repository.lower()}:{ref or 'HEAD'}"


def github_head(
    repository: str,
    ref: str | None,
    *,
    credential: ReadCredential,
    purpose: str,
    repository_id: int | None = None,
) -> HeadResult:
    """The commit ``ref`` (the default branch when ``None``) points at now; read by
    GitHub's id for the repository when given."""
    key = _head_key(repository, ref, repository_id)
    cached = cache.get(key) or {}
    path = (
        f"/repositories/{int(repository_id)}"
        if repository_id is not None
        else f"/repos/{repository}"
    )
    response = github_get(
        f"{path}/commits/{quote(ref or 'HEAD', safe='/')}",
        accept="application/vnd.github.sha",
        credential=credential,
        etag=cached.get("etag"),
        purpose=purpose,
    )
    if response.status == "not_modified" and cached.get("sha"):
        return HeadResult("not_modified", cached["sha"])
    if response.status == "not_modified":
        return HeadResult("error")
    if response.status != "ok":
        return HeadResult(response.status, reset_at=response.reset_at)
    sha = str(response.body or "").strip()
    if not _SHA.fullmatch(sha):
        return HeadResult("error")
    # Kept past the poll interval, so the next tick can ask with its ETag.
    cache.set(key, {"etag": response.etag, "sha": sha}, _DAY)
    return HeadResult("ok", sha)


def _observed(environment: HostedHarnessJob, watched: WatchedSource, head: str) -> bool:
    """Whether the environment already asked for ``head`` from where it stands now,
    or set it aside."""
    from simulate.services.harness_versioning.read import _activation_entry

    seen = _seen(environment)
    # A recorded first sight holds only while the environment stands where it did.
    if watched.commit_sha == head or (
        seen.get("commit_sha") == head and seen.get("from") == watched.commit_sha
    ):
        return True
    environment_id = str(environment.id)
    now_on = str(environment.agent_version_id)
    # When the environment asked for its default: a head asked for before that is
    # asked for again (a branch pushed back to it).
    default_asked = parse_datetime(
        str(_requested_at(environment.agent_version_id).get(environment_id) or "")
    )
    rows = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=watched.definition_id,
            source__repository__iexact=watched.repository,
            source__commit_sha=head,
        )
        # A legacy row is shared: its stored source may be another environment's.
        .exclude(preflight_status=Status.LEGACY)
        .values(
            "preflight_status",
            "agent_payload__requested_by_environments",
            "agent_payload__created_for_environment",
            "agent_payload__requested_defaults",
            "agent_payload__requested_at",
            "agent_payload__discarded_by",
            "preflight_report",
        )
    )
    for row in rows:
        if not requested_here(
            row["agent_payload__requested_by_environments"],
            row["agent_payload__created_for_environment"],
            environment_id,
        ):
            continue
        status = row["preflight_status"]
        asked_from = (row["agent_payload__requested_defaults"] or {}).get(
            environment_id
        )
        asked_at = (row["agent_payload__requested_at"] or {}).get(environment_id)
        asked = parse_datetime(str(asked_at or ""))
        entry = _activation_entry(row["preflight_report"], environment_id) or {}
        # Asked from where it stands now, its default not asked for since, and final.
        settled_here = (
            asked_from == now_on
            and not (
                default_asked is not None
                and asked is not None
                and default_asked > asked
            )
            and _settled(entry)
        )
        if status == Status.PENDING:
            return True
        if status == Status.DISCARDED:
            # Set aside here: only a newer head is asked for. Another environment's
            # discard leaves this one asking, for a version of its own.
            discarded_by = row["agent_payload__discarded_by"] or []
            if (
                not discarded_by
                or environment_id in discarded_by
                or _moved_by_hand_since(environment, asked_at)
            ):
                return True
            # Unless this one's own ask on it had already settled.
            if settled_here and entry.get("outcome") not in (None, "discarded"):
                return True
            continue
        if status == Status.FAILED and asked_from == now_on:
            return True
        if status != Status.PASSED:
            continue
        if _moved_by_hand_since(environment, asked_at) or settled_here:
            return True
    return False


def _seen(environment: HostedHarnessJob) -> Mapping[str, Any]:
    metadata = (environment.payload or {}).get("metadata") or {}
    return metadata.get(_SEEN_KEY) or {}


def _record_metadata(
    environment: HostedHarnessJob,
    key: str,
    value: Any,
    *,
    unless: Callable[[HostedHarnessJob], Any] | None = None,
) -> bool | None:
    """Write ``value`` under ``key`` in a pre-versioning environment's metadata, under
    its row lock. None when the row is gone, False when ``unless`` holds for it."""
    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(id=environment.id, environment__isnull=True, deleted=False)
            .first()
        )
        if locked is None:
            return None
        if unless is not None and unless(locked):
            return False
        payload = dict(locked.payload or {})
        payload["metadata"] = {**(payload.get("metadata") or {}), key: value}
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    return True


def _seed(environment: HostedHarnessJob, watched: WatchedSource, head: str) -> bool:
    """Record the head a pre-versioning environment first sees, moving nothing: its
    repository may have moved long before versioning watched it."""
    if _seen(environment):
        return False
    # A row a build recorded is none unless this is the build made from it.
    default = lent_side_row(environment, _side_row(environment.agent_version_id))
    if (
        default is not None
        and default.preflight_status != Status.LEGACY
        and default.parent_id is None
    ):
        # A first version made with versioning on: nothing before it to skip.
        return False
    lineage = _default_lineage(environment)
    statuses = [
        one.preflight_status
        for one in HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id__in=lineage
        ).only("id", "preflight_status", "agent_payload")
        if lent_side_row(environment, one) is not None
    ]
    if len(statuses) == len(lineage) and Status.LEGACY not in statuses:
        return False
    recorded = _record_metadata(
        environment,
        _SEEN_KEY,
        {
            "repository": watched.repository,
            "ref": watched.ref,
            "commit_sha": head,
            "from": watched.commit_sha,
            "at": timezone.now().isoformat(),
        },
        unless=_seen,
    )
    if recorded is None:
        return False
    if recorded:
        logger.info(
            "harness_agent_head_seeded environment=%s head=%s",
            environment.id,
            head[:12],
        )
    # Not recorded: seen first by a call running alongside; the next look decides.
    return True


def github_repository(
    repository: str, *, credential: ReadCredential, purpose: str
) -> GitHubResponse:
    """GitHub's record of a public repository, by its checked name."""
    return github_get(
        f"/repos/{repository}",
        accept="application/vnd.github+json",
        credential=credential,
        purpose=purpose,
    )


def _repository_id(found: GitHubResponse) -> int | None:
    value = found.body.get("id") if isinstance(found.body, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _identified(
    environment: HostedHarnessJob, watched: WatchedSource, purpose: str
) -> bool:
    """Whether GitHub's id for the watched repository is known. Without it, it is
    looked up and recorded once (the seed tick of a pre-versioning environment), and
    nothing is made until a look that reads the head by that id."""
    if watched.repository_id is not None:
        return True
    key = f"harness:gh-repo-id:{watched.repository.lower()}"
    found = cache.get(key)
    if found is None:
        with read_credential(
            watched.organization_id,
            watched.workspace_id,
            allow_public=watched.installation_id is None,
        ) as held:
            if purpose in _BACKGROUND and not background_read_allowed(held):
                # The rest of the shared anonymous limit is kept for interactive
                # reads: a later look identifies it.
                return False
            found = _repository_id(
                github_repository(watched.repository, credential=held, purpose=purpose)
            )
        if found is None:
            return False
        # Environments on the same repository this tick share the one lookup.
        cache.set(key, found, _PUSH_COOLDOWN * 10)
    if _record_metadata(
        environment,
        _REPOSITORY_ID_KEY,
        {"repository": watched.repository, "id": found},
    ):
        logger.info(
            "harness_agent_repository_identified environment=%s", environment.id
        )
    return False


def _settled(entry: Mapping[str, Any]) -> bool:
    """Whether an activation outcome is final: asking again would not move it."""
    outcome = entry.get("outcome")
    return outcome not in _ASK_AGAIN or (
        outcome in _CAPPED_ASKS and int(entry.get("attempts") or 1) >= _ROLLBACK_ASKS
    )


def _observe_one(
    watched: WatchedSource, head: str, purpose: str
) -> tuple[str, AgentVersion | None]:
    from simulate.services.harness_versioning.assembly import certify_enabled

    environment = (
        HostedHarnessJob.no_workspace_objects.select_related(
            "agent_version__agent_definition"
        )
        .filter(id=watched.environment_id, environment__isnull=True, deleted=False)
        .first()
        if watched.environment_id is not None
        else None
    )
    if environment is None or environment.agent_version_id != (
        watched.parent_version_id
    ):
        # Moved or deleted since it was read: the next look starts from there.
        return "default_moved", None
    # First sight of a pre-versioning environment records its head, moved or not:
    # only a later push makes a version.
    seeded = _seed(environment, watched, head)
    if not _identified(environment, watched, purpose):
        return ("seeded" if seeded else "skipped_unidentified"), None
    if _observed(environment, watched, head):
        return "unchanged", None
    if seeded:
        return "seeded", None
    if not certify_enabled():
        logger.info(
            "harness_agent_head_skipped environment=%s reason=certify_off",
            environment.id,
        )
        return "skipped_not_runnable", None
    # Built on a change still on its way to the default: neither undoes the other.
    parent = (
        _outstanding_request(environment, environment.agent_version)
        or environment.agent_version
    )
    first_new = next_version_number(parent.agent_definition_id)
    # The GitHub App installation the repository was connected through: a private
    # source is read through it, and without it a fix on the new version cannot open
    # a pull request.
    access = _parent_source_access(environment, parent)
    installation_id = access.get("installation_id")
    # Only the revision moves with a push: everything else the parent's source names
    # (the folder of a repository holding several agents, say) is kept.
    inherited = _parent_github_source(environment, parent, watched.repository)
    # No transaction or lock around it: its activation takes the environment's lock
    # after releasing the definition's.
    version = create_agent_version(
        parent.agent_definition,
        parent=parent,
        env=environment,
        source={
            **inherited,
            "kind": "github",
            "repository": watched.repository,
            "ref": watched.ref,
            "commit_sha": head,
            "visibility": "private"
            if access.get("visibility") == "private"
            else "public",
            "repository_id": watched.repository_id,
            **({"installation_id": installation_id} if installation_id else {}),
        },
        trigger=Trigger.PUSH,
        user=None,
        explicit_reuse=False,
    )
    return ("created" if version.version_number >= first_new else "reused"), version


def _parent_facts(environment: HostedHarnessJob, parent: AgentVersion | None) -> Any:
    """The facts ``parent`` stands for in ``environment``'s runs, or None. A shared
    legacy row records the first environment's facts: this reads the environment's
    own. A row a build recorded is none unless this is the build made from it."""
    from simulate.services.harness_versioning.backfill import effective_runtime

    if parent is None:
        return None
    return effective_runtime(
        environment, lent_side_row(environment, _side_row(parent.id)), version=parent
    )


def _parent_source_access(
    environment: HostedHarnessJob, parent: AgentVersion | None
) -> dict[str, Any]:
    """How ``parent``'s source is reached in ``environment``'s runs (visibility and
    the app installation), read from the same facts as its source; empty when they
    record none, so another environment's access is never taken."""
    facts = _parent_facts(environment, parent)
    if facts is None:
        return {}
    return dict((facts.agent_payload or {}).get("source_access") or {})


def _parent_github_source(
    environment: HostedHarnessJob, parent: AgentVersion | None, repository: str
) -> dict[str, Any]:
    """The source facts ``parent`` stands for in ``environment``'s runs, when it is
    a GitHub source on ``repository``; empty otherwise, so nothing of another
    repository's source is carried over."""
    facts = _parent_facts(environment, parent)
    if facts is None or facts.source_kind != SourceKind.GITHUB:
        return {}
    source = dict(facts.source or {})
    if str(source.get("repository") or "").lower() != repository.lower():
        return {}
    return source


def _observe_connected(
    watched: WatchedSource, head: str
) -> tuple[str, AgentVersion | None]:
    """A connected agent's version at ``head``, made once for the agent however many
    environments test it; none when Sync or an earlier look already made it."""
    from simulate.services.agent_versions import version_at_head

    definition = AgentDefinition.no_workspace_objects.filter(
        id=watched.definition_id
    ).first()
    if definition is None:
        return "skipped_missing", None
    version, created = version_at_head(definition, head, trigger=Trigger.PUSH)
    return ("created" if created else "unchanged"), version


def observe_repository_head(
    definition: AgentDefinition | Any,
    *,
    repository: str | None = None,
    heads: dict[Read, HeadResult] | None = None,
    purpose: str = "poll",
) -> dict[str, str]:
    """Make the next agent version for each environment watching this definition's
    GitHub source whose head it has not observed; returns {environment_id: outcome},
    keyed by the definition id for a connected agent watched with no environment.

    With ``heads`` only the (repository, ref) pairs it holds are looked at, each
    for the sources read through the same installation; without, each pair's head
    is read once per installation.
    """
    from simulate.services.harness_versioning.versions import versioning_enabled

    if not versioning_enabled():
        return {}
    definition_id = getattr(definition, "id", definition)
    only_given = heads is not None
    heads = {} if heads is None else heads
    outcomes: dict[str, str] = {}
    connected_outcomes: dict[Any, str] = {}
    known: dict[tuple[Any, Any, str | None], Scope] = {}
    checked: set[Any] = set()
    for watched in watched_sources(repository=repository, definition_id=definition_id):
        read = (_pair(watched), _scope(watched, known))
        head = heads.get(read)
        if head is None:
            if only_given:
                continue
            head = heads[read] = read_head(watched, purpose=purpose)
        if head.status not in ("ok", "not_modified") or not head.sha:
            outcomes[_outcome_key(watched)] = "head_unavailable"
            continue
        checked.add(watched.definition_id)
        if watched.connected and watched.definition_id in connected_outcomes:
            outcomes[_outcome_key(watched)] = connected_outcomes[watched.definition_id]
            continue
        try:
            if watched.connected:
                outcome, version = _observe_connected(watched, head.sha)
            else:
                outcome, version = _observe_one(watched, head.sha, purpose)
        except HostedHarnessError as exc:
            outcome, version = f"error:{exc.code}", None
        except Exception as exc:  # noqa: BLE001 - one environment never stops another
            logger.warning(
                "harness_agent_head_failed environment=%s error=%s",
                watched.environment_id,
                type(exc).__name__,
            )
            outcome, version = "error", None
        if watched.connected:
            connected_outcomes[watched.definition_id] = outcome
        outcomes[_outcome_key(watched)] = outcome
        logger.info(
            "harness_agent_head_observed definition=%s environment=%s outcome=%s"
            " head=%s purpose=%s version=%s",
            definition_id,
            watched.environment_id,
            outcome,
            head.sha[:12],
            purpose,
            getattr(version, "id", None),
        )
    mark_source_checked(checked)
    return outcomes


def mark_source_checked(definition_ids: Any) -> None:
    """Record that GitHub answered for these agents' branches just now."""
    ids = [one for one in definition_ids if one is not None]
    if ids:
        AgentDefinition.no_workspace_objects.filter(id__in=ids).update(
            source_checked_at=timezone.now()
        )


def poll_interval_seconds() -> int:
    """How often the poller reads the branches it watches."""
    from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

    for schedule in SIMULATE_SCHEDULES:
        if schedule.schedule_id == "harness-github-poll":
            return int(schedule.interval_seconds)
    return 0


def _checked_key(pair: tuple[str, str | None], scope: Scope) -> str:
    return f"harness:gh-checked:{_read_name(pair, scope)}"


def _poll_first(pair: tuple[str, str | None], scope: Scope) -> None:
    """Have the poller read a pair first, through this installation."""
    cache.set(_checked_key(pair, scope), -1, _DAY)


def poll_repository_heads(*, budget: int | None = None) -> dict[str, int]:
    """One poller tick: the oldest-checked (repo, ref) pairs first, each read once
    per installation its sources are read through; returns counts by outcome."""
    from django.conf import settings

    from simulate.services.harness_versioning.versions import versioning_enabled

    if not versioning_enabled():
        return {}
    groups: dict[Read, list[WatchedSource]] = {}
    known: dict[tuple[Any, Any, str | None], Scope] = {}
    for watched in watched_sources():
        groups.setdefault((_pair(watched), _scope(watched, known)), []).append(watched)
    limit = (
        budget
        if budget is not None
        else int(getattr(settings, "HARNESS_GITHUB_POLL_BUDGET", 200))
    )
    checked = {read: float(cache.get(_checked_key(*read)) or 0) for read in groups}
    order = sorted(groups, key=checked.__getitem__)
    # Organizations take turns, each with the pairs a push asked for first, then the
    # oldest-checked: one organization's pushes can't hold every read.
    taken: Counter[Any] = Counter()
    turn: dict[Read, int] = {}
    for read in order:
        turn[read] = taken[groups[read][0].organization_id]
        taken[groups[read][0].organization_id] += 1
    order.sort(key=lambda read: (turn[read], checked[read] >= 0))
    counts: Counter[str] = Counter()
    with ExitStack() as held:
        credentials: dict[tuple[Any, Any], ReadCredential] = {}
        for read in order[:limit]:
            sources = groups[read]
            head = _poll_group_head(held, credentials, sources, purpose="poll")
            if head.status in ("rate_limited", "org_rate_limited"):
                counts["rate_limited"] += 1
                continue
            cache.set(_checked_key(*read), time.time(), _DAY)
            for definition_id in dict.fromkeys(one.definition_id for one in sources):
                for outcome in observe_repository_head(
                    definition_id,
                    repository=sources[0].repository,
                    heads={read: head},
                    purpose="poll",
                ).values():
                    counts[outcome] += 1
    return dict(counts)


def _poll_group_head(
    held: ExitStack,
    credentials: dict[tuple[Any, Any], ReadCredential],
    sources: list[WatchedSource],
    *,
    purpose: str = "poll",
) -> HeadResult:
    """Read a shared (repo, ref) group across candidate organizations so one
    organization hitting its shared cap does not starve co-watching organizations."""
    seen_scopes: set[tuple[Any, Any]] = set()
    candidates: list[WatchedSource] = []
    for source in sources:
        scope_key = (source.organization_id, source.workspace_id)
        if scope_key in seen_scopes:
            continue
        seen_scopes.add(scope_key)
        candidates.append(source)
    last_limited = HeadResult("rate_limited")
    for candidate in candidates:
        credential = _held_credential(held, credentials, candidate)
        if credential is not None and not background_read_allowed(credential):
            # Keep interactive headroom; try another co-watching organization if any.
            last_limited = HeadResult("org_rate_limited")
            continue
        head = read_head(candidate, purpose=purpose, credential=credential)
        if head.status == "org_rate_limited":
            last_limited = head
            continue
        return head
    return last_limited


def _held_credential(
    held: ExitStack,
    credentials: dict[tuple[Any, Any], ReadCredential],
    watched: WatchedSource,
) -> ReadCredential | None:
    if watched.installation_id is not None:
        return None
    scope = (watched.organization_id, watched.workspace_id)
    if scope not in credentials:
        credentials[scope] = held.enter_context(
            read_credential(*scope, allow_public=True)
        )
    return credentials[scope]


def receive_push(
    repository: str,
    ref: str,
    default_branch: str | None,
    repository_id: int | None = None,
) -> dict[str, int]:
    """A signed push: observe the definitions watching this repository and ref now.
    The pushed commit is a hint only; the head is read again. A push from another
    repository by the same name (GitHub's id differs) is ignored."""
    from simulate.services.harness_versioning.versions import versioning_enabled

    if not versioning_enabled():
        return {}
    pushed = short_ref(ref)
    if not safe_repository(repository) or pushed is None or not safe_ref(pushed):
        logger.info("harness_webhook_push_refused reason=unsafe_name")
        return {}
    on_default = bool(default_branch) and ref == f"refs/heads/{default_branch}"
    matched = [
        watched
        for watched in watched_sources(repository=repository)
        if (watched.ref == pushed or (watched.ref is None and on_default))
        and (repository_id is None or watched.repository_id in (None, repository_id))
    ]
    heads: dict[Read, HeadResult] = {}
    seen: set[Read] = set()
    known: dict[tuple[Any, Any, str | None], Scope] = {}
    with ExitStack() as held:
        credentials: dict[tuple[Any, Any], ReadCredential] = {}
        for watched in matched:
            read = (_pair(watched), _scope(watched, known))
            if read in seen:
                continue
            seen.add(read)
            if not cache.add(
                f"harness:gh-push-seen:{_read_name(*read)}", 1, _PUSH_COOLDOWN
            ):
                # Read for a push just now: the poller reads it first.
                _poll_first(*read)
                continue
            cache.delete(
                _head_key(watched.repository, watched.ref, watched.repository_id)
            )
            credential = _held_credential(held, credentials, watched)
            if credential is None or background_read_allowed(credential):
                heads[read] = read_head(
                    watched, purpose="webhook", credential=credential
                )
            else:
                # As for the poller: the reserve is kept for interactive reads, and
                # the poller reads this pair first once it may.
                heads[read] = HeadResult("rate_limited")
            if heads[read].status in ("rate_limited", "org_rate_limited"):
                _poll_first(*read)
    counts: Counter[str] = Counter()
    for definition_id in dict.fromkeys(one.definition_id for one in matched):
        for outcome in observe_repository_head(
            definition_id, repository=repository, heads=heads, purpose="webhook"
        ).values():
            counts[outcome] += 1
    return dict(counts)


def validate_github_source(
    payload: Mapping[str, Any],
    *,
    organization_id: Any = None,
    workspace_id: Any = None,
    lookup: bool = True,
    required: bool = False,
    charge_workspace_read: bool = False,
) -> int | None:
    """Refuse a new environment on a GitHub repository the watcher could not read:
    a private one needs its installation, and a public one must exist. A public
    repository can be read anonymously, a private one through its installation. GitHub not answering never blocks a public creation, unless
    ``required``: then an unchecked repository is refused, saying why. Without
    ``lookup`` only what the payload says is checked. Returns GitHub's id for the
    repository when it was looked up."""
    source = payload.get("source") or {}
    if source.get("kind") != "github":
        return None
    repository = str(source.get("repository") or "")
    if source.get("visibility") == "private":
        installation_id = str(source.get("installation_id") or "")
        if not installation_id:
            raise HostedHarnessError(
                "github_installation_not_connected",
                "Connect GitHub in Settings > Integrations before building from a"
                " private repository",
                status_code=422,
            )
        if not lookup:
            return None
        from simulate.services.agent_connect import installation_repository_id

        return installation_repository_id(installation_id, repository)
    private = HostedHarnessError(
        "github_private_unsupported",
        "That repository is private; choose Private and connect GitHub in"
        " Settings > Integrations",
        status_code=422,
    )
    if not lookup:
        return None
    found = None
    if safe_repository(repository):
        if charge_workspace_read:
            reset_at = waiting_until_for_read(
                organization_id, workspace_id, allow_public=True
            )
            if reset_at is not None:
                refused = read_refused("rate_limited", reset_at)
                if required and refused is not None:
                    raise refused
                logger.info("harness_github_check_skipped reason=rate_limited")
                return None
            take_workspace_read(workspace_id, organization_id=organization_id)
        with read_credential(
            organization_id, workspace_id, allow_public=True
        ) as credential:
            found = github_repository(
                repository, credential=credential, purpose="create"
            )
    if found is None or found.status == "not_found":
        raise HostedHarnessError(
            "github_repository_not_found",
            "That GitHub repository wasn't found. Check the name, and for private"
            " repositories confirm the Future AGI GitHub App has access to it.",
            status_code=422,
        )
    if found.status != "ok":
        refused = read_refused(found.status, found.reset_at)
        if required and refused is not None:
            raise refused
        logger.info("harness_github_check_skipped reason=%s", found.status)
        return None
    if isinstance(found.body, Mapping) and found.body.get("private"):
        raise private
    return _repository_id(found)


# --- changes made in the environment --------------------------------------------------


def _unsupported(field: str) -> HostedHarnessError:
    return HostedHarnessError(
        "agent_change_unsupported",
        "This agent's source doesn't take that change",
        status_code=422,
        details={"piece": "agent", "field": field},
    )


def _unchanged() -> HostedHarnessError:
    return HostedHarnessError(
        "agent_unchanged",
        "Nothing changed",
        status_code=422,
        details={"piece": "agent"},
    )


@dataclass(frozen=True)
class AgentEdit:
    config: dict[str, Any] | None
    prompt: str | None

    @property
    def changed(self) -> bool:
        return self.config is not None or self.prompt is not None

    @property
    def trigger(self) -> str:
        return Trigger.PROMPT if self.prompt is not None else Trigger.AGENT_PAYLOAD


def edit_agent_config(
    kind: str,
    agent_payload: Mapping[str, Any],
    *,
    description: str,
    prompt: str | None = None,
    settings: Mapping[str, Any] | None = None,
    settings_field: str = "agent_payload.config",
) -> AgentEdit:
    """A prompt and settings edit applied to a version's agent payload: the config
    when it moved, and the prompt when it moved. A phone or LiveKit agent's prompt
    is in its config, where the build reads it; a provider agent's is its
    description. Only the settings its connector takes are allowed."""
    config = dict(agent_payload.get("config") or {})
    before = copy.deepcopy(config)
    prompt_changed = False
    if prompt is not None:
        if kind not in _PROMPT_KINDS:
            # A code agent's prompt belongs to its source.
            raise _unsupported("prompt")
        in_config = kind in (SourceKind.PHONE, SourceKind.LIVEKIT) or (
            "target_system_prompt" in config
        )
        now = (
            str(config.get("target_system_prompt") or "") if in_config else description
        )
        prompt_changed = prompt != now
        if in_config:
            config["target_system_prompt"] = prompt
    connector = (
        str(kind)
        if kind != SourceKind.PROVIDER
        else str(agent_payload.get("connector"))
    )
    allowed = _SETTINGS.get(connector, ())
    for name, value in (settings or {}).items():
        if kind not in _PROMPT_KINDS or name not in allowed:
            raise _unsupported(f"{settings_field}.{name}")
        config[name] = value
    return AgentEdit(
        config=config if config != before else None,
        prompt=prompt if prompt_changed else None,
    )


def change_agent_source(
    environment: HostedHarnessJob,
    *,
    archive_artifact_id: UUID | None = None,
    prompt: str | None = None,
    agent_payload: Mapping[str, Any] | None = None,
    make_default: bool = True,
    user: Any = None,
) -> AgentVersion:
    """The environment's next agent version from a new upload, prompt or settings;
    checked next, then made this environment's default. Without ``make_default`` it
    is only checked: a run can pick it once it passes, and a move makes it the
    default."""
    from simulate.services.harness_versioning.archives import (
        archive_exists,
        get_archive,
        sha256_hex,
    )
    from simulate.services.harness_versioning.assembly import certify_enabled
    from simulate.services.harness_versioning.versions import versioning_enabled
    from simulate.services.hosted_harness_gateway import _source_object_key

    if (
        not versioning_enabled()
        or environment.environment_id is not None
        or not environment.agent_version_id
    ):
        raise _agent_versions_unavailable()
    if agent_definition_owner(environment) == "connected":
        raise HostedHarnessError(
            "agent_connected",
            "This agent is managed on the Agents page; its changes arrive from there",
            status_code=422,
        )
    if not certify_enabled():
        raise HostedHarnessError(
            "version_not_runnable",
            "A changed agent can't run until preparing new combinations is turned on",
            status_code=422,
            details={"piece": "agent"},
        )
    parent = (
        AgentVersion.no_workspace_objects.select_related("agent_definition")
        .filter(
            id=environment.agent_version_id,
            organization_id=environment.organization_id,
        )
        .first()
    )
    if parent is None:
        raise _agent_versions_unavailable()
    environment.agent_version = parent
    parent = _outstanding_request(environment, parent) or parent
    from simulate.services.harness_versioning.backfill import effective_runtime

    facts = effective_runtime(environment, _side_row(parent.id), version=parent)
    kind = facts.source_kind
    current = copy.deepcopy(facts.agent_payload or {})
    env_source = dict((environment.payload or {}).get("source") or {})
    access = current.get("source_access") or {}
    given = (
        "archive_artifact_id"
        if archive_artifact_id is not None
        else ("prompt" if prompt is not None else "agent_payload")
    )
    if (
        env_source.get("kind") == "remote"
        or access.get("kind") == "remote"
        or (facts.source or {}).get("provider") == "remote"
    ):
        # A remote target owns its source, prompt and settings.
        raise _unsupported(given)

    if archive_artifact_id is not None:
        from simulate.services.github_app_tenancy import platform_github_app_refused

        # A private GitHub source this deployment refuses to read, by the same check
        # the installation token mint makes, takes an upload in its place: the
        # environment keeps its id, runs and versions. The visibility is the one its
        # runs read. Any other GitHub source keeps its repository.
        replaces_repository = (
            kind == SourceKind.GITHUB
            and access.get("visibility") == "private"
            and platform_github_app_refused()
        )
        if kind != SourceKind.ARCHIVE and not replaces_repository:
            raise _unsupported("archive_artifact_id")
        if not archive_exists(
            _source_object_key(environment.organization_id, str(archive_artifact_id))
        ):
            raise HostedHarnessError(
                "archive_source_not_found",
                "The upload expired; upload the folder again",
                status_code=422,
                details={"piece": "agent"},
            )
        if make_default:
            # Imported here: the Epoch's services import this module.
            from simulate.services.agent_fix_runs import refuse_outside_the_epoch

            refuse_outside_the_epoch(
                organization_id=environment.organization_id,
                archive_artifact_id=archive_artifact_id,
                agent_definition_id=parent.agent_definition_id,
                environment_id=environment.id,
            )
        previous_id = (facts.source or {}).get("archive_artifact_id")
        previous_key = _source_object_key(environment.organization_id, str(previous_id))
        source = {"kind": "archive", "archive_artifact_id": str(archive_artifact_id)}
        fingerprint = uploaded_fingerprint(environment.organization_id, source)
        previous_fingerprint = facts.source_fingerprint or uploaded_fingerprint(
            environment.organization_id,
            {"kind": "archive", "archive_artifact_id": previous_id},
        )
        # Uploads inherit this parent's entire credential set. Matching archive
        # bytes therefore mean the source and credentials are both unchanged,
        # even when a fresh upload has a different artifact ID. Return before
        # _made so an outstanding check is neither restarted nor queued again.
        if str(archive_artifact_id) == str(previous_id) or (
            previous_id
            and (
                fingerprint == previous_fingerprint
                if fingerprint and previous_fingerprint
                else archive_exists(previous_key)
                and sha256_hex(get_archive(previous_key))
                == sha256_hex(
                    get_archive(
                        _source_object_key(
                            environment.organization_id, str(archive_artifact_id)
                        )
                    )
                )
            )
        ):
            return parent
        version = _made(
            parent,
            environment,
            user,
            make_default=make_default,
            source=source,
            trigger=Trigger.UPLOAD,
            source_fingerprint=fingerprint,
        )
        if replaces_repository:
            # When the agent's source moved from the repository to an upload, and in
            # which version; that version's parent is the repository's. How the
            # repository was reached is never kept here.
            _record_metadata(
                environment,
                "agent_source_replaced",
                {
                    "from": {
                        "kind": "github",
                        "repository": str((facts.source or {}).get("repository") or ""),
                    },
                    "to": {"kind": "archive", "agent_version_id": str(version.id)},
                    "requested_default": bool(make_default),
                    "at": timezone.now().isoformat(),
                },
            )
            logger.info(
                "harness_agent_source_replaced environment=%s version=%s",
                environment.id,
                version.id,
            )
        return version

    edit = edit_agent_config(
        kind,
        current,
        description=parent.description or "",
        prompt=prompt,
        settings=(agent_payload or {}).get("config"),
    )
    if not edit.changed:
        raise _unchanged()
    changes: dict[str, Any] = {}
    if edit.config is not None:
        # The environment's own source, so how it is reached stays as it was.
        changes["agent_payload"] = {**current, "config": edit.config}
        changes["source"] = env_source
    if edit.prompt is not None:
        changes["prompt"] = edit.prompt
    return _made(
        parent,
        environment,
        user,
        make_default=make_default,
        trigger=edit.trigger,
        **changes,
    )


def _made(
    parent: AgentVersion,
    environment: HostedHarnessJob,
    user: Any,
    *,
    make_default: bool,
    **changes: Any,
) -> AgentVersion:
    version = create_agent_version(
        parent.agent_definition,
        parent=parent,
        env=environment,
        user=user,
        activate=make_default,
        **changes,
    )
    if version.id == parent.id:
        # The same facts as the default: nothing to make.
        raise _unchanged()
    if not make_default:
        # Made without asking to be the default, so nothing queued its check.
        queue_check(version)
    return version


# --- versions saved elsewhere ---------------------------------------------------------


def on_agent_version_saved(
    version_id: Any, *, definition_id: Any, status: str, created: bool
) -> None:
    """An agent version was saved (run on commit): restore drafts an activation
    elsewhere archived, and freeze a version the agent layer made."""
    from simulate.services.harness_versioning.versions import versioning_enabled

    if not versioning_enabled():
        return
    try:
        bound = (
            environment_owned(definition_id)
            and HostedHarnessJob.no_workspace_objects.filter(
                environment__isnull=True,
                deleted=False,
                agent_version__agent_definition_id=definition_id,
            ).exists()
        )
        if not bound:
            return
        if status == AgentVersion.StatusChoices.ACTIVE:
            restored = AgentVersion._base_manager.filter(
                agent_definition_id=definition_id,
                status=AgentVersion.StatusChoices.ARCHIVED,
                harness_runtime__preflight_status__in=(Status.PENDING, Status.FAILED),
            ).update(status=AgentVersion.StatusChoices.DRAFT, updated_at=timezone.now())
            if restored:
                logger.info(
                    "harness_agent_drafts_restored definition=%s count=%d",
                    definition_id,
                    restored,
                )
        if not created or _side_row(version_id) is not None:
            return
        try:
            from simulate.services.agent_setup import stored_agent  # noqa: F401
        except ImportError:
            return
        # TODO: freeze the provider facts from stored_agent with every binding live
        # head asking (explicit_reuse=False), then check it (agent layer).
    except Exception:  # noqa: BLE001 - never raised into the save
        logger.exception(
            "harness_agent_version_saved_failed version=%s definition=%s",
            version_id,
            definition_id,
        )
