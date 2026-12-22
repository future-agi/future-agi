"""Connecting a code agent on its own, with no environment: find the agents in a
source, make the agent and its first version from the one picked, and confirm what
the first reading found before anything is built from it."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import F, Func, JSONField, Value
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentScan,
    AgentVersion,
    AgentVersionSetup,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.serializers.harness_job import SETTLED_PROVIDER_CONNECTORS
from simulate.services.harness_agent_versions import (
    CONNECTED_OWNER,
    _connector_agent_type,
    advisory_xact_lock,
    connector_provider,
    create_agent_version,
    uploaded_fingerprint,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.production_project import (
    ProductionProjectSelection,
    apply_production_project_selection,
)

if TYPE_CHECKING:
    from integrations.services.source_hosts import Repository

logger = structlog.get_logger(__name__)

Trigger = HarnessAgentVersionRuntime.Trigger
SourceKind = HarnessAgentVersionRuntime.SourceKind
SOURCE_KEYS = (
    "kind",
    "repository",
    "ref",
    "commit_sha",
    "subfolder",
    "entry",
    "visibility",
    "installation_id",
    "repository_id",
    "archive_artifact_id",
)
DEFAULT_BRANCH_CACHE_SECONDS = 300
UNKNOWN_BRANCH_CACHE_SECONDS = 60
_UNSET = object()


class _DefaultBranchUncached(Exception):
    """Raised inside the connect lock when a concurrent row needs a GitHub lookup."""


@dataclass(frozen=True)
class Connected:
    definition: AgentDefinition
    version: AgentVersion
    created: bool
    # The version whose entry row this connect claimed, held until the caller's
    # transaction ends; None where it claimed none.
    claimed: Any = None


def _clean_source(source: Mapping[str, Any]) -> dict[str, Any]:
    return {
        name: source[name] for name in SOURCE_KEYS if source.get(name) not in (None, "")
    }


def _check_source(
    organization_id: Any, workspace_id: Any, source: Mapping
) -> dict[str, Any]:
    if source.get("subfolder") and not getattr(
        settings, "HARNESS_SOURCE_SUBFOLDER_ENABLED", False
    ):
        raise HostedHarnessError(
            "subfolder_unsupported",
            "Choosing a folder isn't supported yet; connect the repository root",
            status_code=422,
        )
    checked = dict(source)
    if source.get("kind") == "github" and source.get("visibility") != "private":
        checked.pop("repository_id", None)
        repository_id = _require_public_repository(
            organization_id, workspace_id, source, charge_workspace_read=True
        )
        if repository_id is not None:
            checked["repository_id"] = repository_id
    if source.get("kind") == "github" and source.get("visibility") == "private":
        from simulate.services.harness_github import take_workspace_read

        take_workspace_read(workspace_id, organization_id=organization_id)
        from integrations.services.github_app import installation_connected

        if not installation_connected(
            organization_id=organization_id,
            workspace_id=workspace_id,
            installation_id=str(source.get("installation_id") or ""),
        ):
            raise HostedHarnessError(
                "github_installation_not_connected",
                "Connect GitHub in Settings > Integrations before connecting a"
                " private repository",
                status_code=422,
            )
        checked["repository_id"] = installation_repository_id(
            str(source.get("installation_id") or ""),
            str(source.get("repository") or ""),
        )
    if source.get("kind") == "archive":
        from simulate.services.harness_versioning.archives import archive_exists
        from simulate.services.hosted_harness_gateway import _source_object_key

        if not archive_exists(
            _source_object_key(organization_id, str(source.get("archive_artifact_id")))
        ):
            raise HostedHarnessError(
                "archive_source_not_found",
                "The upload expired; upload the folder again",
                status_code=422,
            )
    return checked


def _installation_repository(
    installation_id: str, repository: str
) -> Repository | None:
    from integrations.services.github_app import list_repositories

    wanted = repository.lower()
    page: int | None = 1
    while page is not None:
        listed = list_repositories(installation_id, query=repository, page=page)
        for candidate in listed.repositories:
            if candidate.full_name.lower() == wanted:
                return candidate
        page = listed.next_page
    return None


def installation_repository_id(installation_id: str, repository: str) -> int:
    from integrations.services.github_app import GitHubAppError

    try:
        found = _installation_repository(installation_id, repository)
    except GitHubAppError as exc:
        raise HostedHarnessError(
            "source_unreachable",
            "GitHub could not list the installation's repositories; try again",
            status_code=503,
            retryable=exc.retryable,
            details={"status": exc.code},
        ) from exc
    if found is not None:
        return found.id
    logger.info(
        "agent_connect_private_repository_not_found",
        installation_id=installation_id,
        repository=repository,
    )
    raise HostedHarnessError(
        "github_repository_not_found",
        "The GitHub App can't read that repository; add it to the installation on"
        " GitHub",
        status_code=422,
    )


def default_branch_key(workspace_id: Any, repository: str) -> str:
    return f"agent-connect:default-branch:{workspace_id}:{repository.lower()}"


def _default_branch(
    organization_id: Any, workspace_id: Any, source: Mapping[str, Any]
) -> str:
    from simulate.services.harness_github import safe_repository

    repository = str(source.get("repository") or "")
    installation_id = str(source.get("installation_id") or "")
    private = source.get("visibility") == "private"
    if (private and not installation_id) or not safe_repository(repository):
        return ""
    key = default_branch_key(workspace_id, repository)
    cached = cache.get(key)
    if cached is not None:
        return str(cached)
    if private:
        from integrations.services.github_app import installation_connected

        if not installation_connected(
            organization_id=organization_id,
            workspace_id=workspace_id,
            installation_id=installation_id,
        ):
            return ""
        branch = _private_default_branch(installation_id, repository)
    else:
        branch = _public_default_branch(organization_id, workspace_id, repository)
    cache.set(
        key,
        branch,
        DEFAULT_BRANCH_CACHE_SECONDS if branch else UNKNOWN_BRANCH_CACHE_SECONDS,
    )
    return branch


def _private_default_branch(installation_id: str, repository: str) -> str:
    from integrations.services.github_app import GitHubAppError

    try:
        found = _installation_repository(installation_id, repository)
    except GitHubAppError as exc:
        logger.info("agent_connect_default_branch_unknown", code=exc.code)
        return ""
    return found.default_branch if found is not None else ""


def _public_default_branch(
    organization_id: Any, workspace_id: Any, repository: str
) -> str:
    from simulate.services.harness_agent_changes import github_repository
    from simulate.services.harness_github import read_credential

    with read_credential(organization_id, workspace_id, allow_public=True) as held:
        response = github_repository(repository, credential=held, purpose="connect")
    body = response.body if response.status == "ok" else None
    if not isinstance(body, Mapping):
        logger.info("agent_connect_default_branch_unknown", code=response.status)
        return ""
    return str(body.get("default_branch") or "")


def _require_public_repository(
    organization_id: Any,
    workspace_id: Any,
    source: Mapping,
    *,
    charge_workspace_read: bool = False,
) -> int | None:
    from simulate.services.harness_agent_changes import validate_github_source

    try:
        return validate_github_source(
            {"source": {**source, "visibility": "public"}},
            organization_id=organization_id,
            workspace_id=workspace_id,
            required=True,
            charge_workspace_read=charge_workspace_read,
        )
    except HostedHarnessError as exc:
        if exc.code != "github_private_unsupported":
            raise
        raise HostedHarnessError(
            "github_repository_private",
            "That repository is private; connect GitHub in Settings > Integrations"
            " and choose it from your repositories",
            status_code=422,
        ) from exc


def _require_reading() -> None:
    from simulate.services.agent_version_steps import reading_enabled

    if not reading_enabled():
        raise HostedHarnessError(
            "reading_unavailable",
            "Agent reading is turned off on this installation",
            status_code=422,
        )


SCAN_CONTENT_KEY = "content_key"
SCAN_CACHE_VERSION = "v2"
SCAN_REUSE_DAYS = 7


def _scan_runtime_key() -> str | None:
    """Pinned sandbox runtime identity for scan cache isolation, or ``None`` if unpinned."""
    from simulate.services.hosted_sandbox.base import SandboxProviderConfigurationError
    from simulate.services.hosted_sandbox.factory import (
        sandbox_provider_name,
        sandbox_runtime_policy,
    )

    if str(getattr(settings, "ALK_HOSTED_SOURCE_OVERLAY", "") or "").strip():
        logger.info("agent_scan_content_key_unavailable", reason="source_overlay")
        return None
    try:
        provider = sandbox_provider_name().strip()
        policy = sandbox_runtime_policy()
    except SandboxProviderConfigurationError:
        logger.info("agent_scan_content_key_unavailable", reason="runtime_provider")
        return None
    name = str(policy.name or "").strip()
    build = str(policy.digest or "").strip()
    if (
        policy.permits_unpinned_parallelism
        or not name
        or (provider == "e2b" and not build)
    ):
        logger.info(
            "agent_scan_content_key_unavailable",
            reason="runtime_unpinned",
            provider=provider,
        )
        return None
    return f"{provider}|{name}|{build}"


def _scan_content_key(
    organization_id: Any, workspace_id: Any, source: Mapping[str, Any]
) -> str | None:
    """The same code gets the same key, whichever page or upload sent it: a GitHub
    commit and folder, or the file contents of an upload."""
    runtime = _scan_runtime_key()
    if runtime is None:
        return None
    folder = _subfolder(source)
    if source.get("kind") == "github":
        commit = str(source.get("commit_sha") or "")
        if not commit:
            from simulate.services.agent_versions import branch_head_of

            try:
                commit = str(
                    branch_head_of(organization_id, workspace_id, dict(source)) or ""
                )
            except Exception:  # noqa: BLE001 - an unknown head just scans afresh
                logger.info("agent_scan_content_key_unavailable", kind="github")
                return None
        if not commit:
            return None
        repository = str(source.get("repository") or "").lower()
        return f"{SCAN_CACHE_VERSION}:{runtime}:github:{repository}:{commit}:{folder}"
    if source.get("kind") != "archive":
        return None
    import hashlib

    from simulate.services.harness_versioning.archives import (
        get_archive,
        member_digests,
    )
    from simulate.services.hosted_harness_gateway import _source_object_key

    try:
        digests = member_digests(
            get_archive(
                _source_object_key(
                    organization_id, str(source.get("archive_artifact_id"))
                )
            )
        )
    except Exception:  # noqa: BLE001 - an unreadable upload just scans afresh
        logger.info("agent_scan_content_key_unavailable")
        return None
    body = "\n".join(f"{path}:{sha}" for path, (sha, _) in sorted(digests.items()))
    return f"{SCAN_CACHE_VERSION}:{runtime}:archive:{hashlib.sha256(body.encode()).hexdigest()}:{folder}"


def _earlier_scan(organization, workspace, content_key: str | None) -> AgentScan | None:
    if not content_key:
        return None
    return (
        AgentScan.no_workspace_objects.filter(
            organization=organization,
            workspace=workspace,
            status=AgentScan.Status.FOUND,
            report__isnull=False,
            finished_at__gte=timezone.now() - timedelta(days=SCAN_REUSE_DAYS),
            **{f"source__{SCAN_CONTENT_KEY}": content_key},
        )
        .order_by("-finished_at")
        .first()
    )


def _warm_scan_archive(
    organization_id: Any, workspace_id: Any, source: Mapping[str, Any]
) -> bytes | None:
    """Return an already-stored archive for ``source`` without triggering a cold git clone."""
    kind = source.get("kind")
    if kind == "archive":
        artifact_id = source.get("archive_artifact_id")
        if not artifact_id:
            return None
        from simulate.services.hosted_harness_gateway import load_source_archive

        return load_source_archive(organization_id, artifact_id)
    if kind == "github":
        pinned_commit = str(source.get("commit_sha") or "").strip().lower()
        repository = str(source.get("repository") or "").strip()
        if not pinned_commit or not repository:
            return None
        from simulate.services.code_archives import stored_commit_archive

        return stored_commit_archive(
            organization_id=organization_id,
            workspace_id=workspace_id,
            repository=repository,
            commit_sha=pinned_commit,
        )
    return None


def _inspect_scan_source(organization, workspace, source: Mapping[str, Any]) -> None:
    """When static source inspection is enabled and a warm/stored archive is
    available, refuse blocked sources (such as unsupported languages or
    committed secrets) before creating a scan or launching a scan sandbox.
    Cold uncached GitHub scans are inspected asynchronously in ``scan_source``
    right after acquisition so ``start_scan`` never blocks HTTP on a git clone."""
    if not getattr(settings, "HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED", False):
        return
    if source.get("kind") not in {"github", "archive"}:
        return
    archive = _warm_scan_archive(
        organization.id, getattr(workspace, "id", None), source
    )
    if archive is None:
        return
    from simulate.services.harness_source_inspection import (
        blocker_error,
        inspect_source,
    )

    inspection = inspect_source(archive, subfolder=source.get("subfolder"))
    blocker = inspection.first_blocker
    if blocker is not None:
        raise blocker_error(blocker)


def start_scan(
    *, organization, workspace, user, source: Mapping[str, Any]
) -> AgentScan:
    """Record a scan for the agents in a source and start it; the drawer polls it."""
    from simulate.tasks.agent_scans import schedule_agent_scan

    _require_reading()

    cleaned = _clean_source(source)
    cleaned = _check_source(organization.id, getattr(workspace, "id", None), cleaned)
    _inspect_scan_source(organization, workspace, cleaned)
    content_key = _scan_content_key(
        organization.id, getattr(workspace, "id", None), cleaned
    )
    earlier = _earlier_scan(organization, workspace, content_key)
    if earlier is not None:
        now = timezone.now()
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user if getattr(user, "pk", None) else None,
            source={**cleaned, SCAN_CONTENT_KEY: content_key},
            status=earlier.status,
            report=earlier.report,
            started_at=now,
            finished_at=now,
        )
        logger.info(
            "agent_scan_reused",
            scan_id=str(scan.id),
            reused_scan_id=str(earlier.id),
            kind=cleaned.get("kind"),
        )
        return scan
    scan = AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user if getattr(user, "pk", None) else None,
        source={**cleaned, SCAN_CONTENT_KEY: content_key} if content_key else cleaned,
    )
    transaction.on_commit(lambda: schedule_agent_scan(scan.id))
    logger.info(
        "agent_scan_started",
        scan_id=str(scan.id),
        kind=cleaned.get("kind"),
        repository=cleaned.get("repository"),
    )
    return scan


def connect_lock_name(
    organization_id: Any, workspace_id: Any, source: Mapping[str, Any]
) -> str:
    """One name per repository folder or upload, so connects that could stand for
    one agent queue whatever branch or entry file they name."""
    if source.get("kind") == "archive":
        identity = f"archive:{source.get('archive_artifact_id')}"
    else:
        identity = (
            f"github:{str(source.get('repository') or '').lower()}:{_subfolder(source)}"
        )
    return f"agent-connect:{organization_id}:{workspace_id}:{identity}"


def _subfolder(source: Mapping[str, Any]) -> str:
    folder = str(source.get("subfolder") or "").strip().removeprefix("./").strip("/")
    return "" if folder == "." else folder


def _picked(
    source: Mapping[str, Any], agent_payload: Mapping[str, Any]
) -> tuple[str, str, str]:
    return (
        _subfolder(source),
        str(agent_payload.get("entry") or ""),
        str(source.get("ref") or ""),
    )


def _lock_definition(definition_id: Any) -> None:
    """Lock an agent's row until the transaction ends."""
    list(
        AgentDefinition._base_manager.select_for_update()
        .filter(id=definition_id)
        .values_list("id", flat=True)
    )


def _claim_entry(row: HarnessAgentVersionRuntime, entry: str) -> bool:
    return bool(
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=row.id)
        .exclude(agent_payload__has_key="entry")
        .update(
            agent_payload=Func(
                F("agent_payload"),
                Value(["entry"]),
                Value(entry, output_field=JSONField()),
                function="jsonb_set",
                output_field=JSONField(),
            ),
            updated_at=timezone.now(),
        )
    )


def _cached_default_branch(workspace_id: Any, source: Mapping[str, Any]) -> str | None:
    from simulate.services.harness_github import safe_repository

    repository = str(source.get("repository") or "")
    installation_id = str(source.get("installation_id") or "")
    private = source.get("visibility") == "private"
    if (private and not installation_id) or not safe_repository(repository):
        return ""
    cached = cache.get(default_branch_key(workspace_id, repository))
    return None if cached is None else str(cached)


def _resolve_default_branch(
    organization_id: Any,
    workspace_id: Any,
    source: Mapping[str, Any],
    *,
    default_branch: Any = _UNSET,
    allow_network: bool = True,
    raise_on_uncached: bool = False,
) -> str:
    if default_branch is not _UNSET:
        return str(default_branch)
    if allow_network:
        return _default_branch(organization_id, workspace_id, source)
    cached = _cached_default_branch(workspace_id, source)
    if cached is not None:
        return cached
    if raise_on_uncached:
        raise _DefaultBranchUncached()
    return ""


def _connected_rows(
    organization_id: Any,
    workspace_id: Any,
    source: Mapping[str, Any],
) -> list[tuple[HarnessAgentVersionRuntime, str, str, str]]:
    """Candidate connected-agent rows for this workspace and repository or archive,
    each paired with its normalised (subfolder, entry, ref), oldest first."""
    from accounts.models import Workspace
    from simulate.services.voice_binding import workspace_scope_q

    workspace = (
        Workspace.objects.filter(id=workspace_id).first() if workspace_id else None
    )
    if workspace_id and workspace is None:
        return []
    rows = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        workspace_scope_q(workspace, organization_id),
        organization_id=organization_id,
        trigger=Trigger.CONNECT,
        agent_payload__definition_owner=CONNECTED_OWNER,
        agent_definition__deleted=False,
    ).select_related("agent_definition", "agent_version")
    if source.get("kind") == "archive":
        rows = rows.filter(
            source_kind=SourceKind.ARCHIVE,
            source__archive_artifact_id=str(source.get("archive_artifact_id")),
        )
    else:
        rows = rows.filter(
            source_kind=SourceKind.GITHUB,
            source__repository__iexact=str(source.get("repository") or ""),
        )
    return [
        (row, *_picked(row.source or {}, row.agent_payload or {}))
        for row in rows.order_by("created_at", "id")
    ]


def _subfolder_candidates(
    rows: Sequence[tuple[HarnessAgentVersionRuntime, str, str, str]],
    subfolder: str,
) -> list[tuple[HarnessAgentVersionRuntime, str, str]]:
    return [
        (row, row_entry, row_ref)
        for row, row_subfolder, row_entry, row_ref in rows
        if row_subfolder == subfolder
    ]


def _match_candidates(
    candidates: Sequence[tuple[HarnessAgentVersionRuntime, str, str]],
    *,
    kind: Any,
    entry: str,
    ref: str,
    default: str,
    claim: bool = False,
    claimed: list[Any] | None = None,
    refused: list[Any] | None = None,
) -> tuple[AgentDefinition, AgentVersion] | None:
    on_branch = [
        (row, row_entry)
        for row, row_entry, row_ref in candidates
        if (row_ref or default) == (ref or default)
    ]
    match = next((row for row, row_entry in on_branch if row_entry == entry), None)
    if match is None and kind != "archive":
        if entry:
            # Same test as _claim_entry, so a row it would refuse is never picked.
            blank = [
                row
                for row, row_entry in on_branch
                if not row_entry and "entry" not in (row.agent_payload or {})
            ]
            if not claim:
                match = next(iter(blank), None)
            else:
                for row in blank:
                    # The agent's row before its version's, the order a bind takes
                    # them in; held until the caller's transaction ends.
                    _lock_definition(row.agent_definition_id)
                    if _claim_entry(row, entry):
                        match = row
                        if claimed is not None:
                            claimed.append(row.agent_version_id)
                        break
                    if refused is not None:
                        refused.append(row.agent_version_id)
        elif len({row_entry for _, row_entry in on_branch}) == 1:
            match = on_branch[0][0]
    if match is None:
        return None
    return match.agent_definition, match.agent_version


def _warm_default_branch(
    organization_id: Any, workspace_id: Any, source: Mapping[str, Any]
) -> Any:
    """Pre-resolve the repository's default branch outside the connect lock when an
    existing agent in the folder has a blank/named ref mismatch."""
    if source.get("kind") != "github":
        return _UNSET
    rows = _connected_rows(organization_id, workspace_id, source)
    subfolder, _entry, ref = _picked(source, source)
    candidates = _subfolder_candidates(rows, subfolder)
    if not any(bool(row_ref) != bool(ref) for _, _, row_ref in candidates):
        return _UNSET
    return _default_branch(organization_id, workspace_id, source)


def existing_connected_agent(
    organization_id: Any,
    workspace_id: Any,
    source: Mapping[str, Any],
    claim: bool = False,
    *,
    default_branch: Any = _UNSET,
    allow_network: bool = True,
    raise_on_uncached: bool = False,
    claimed: list[Any] | None = None,
    refused: list[Any] | None = None,
) -> tuple[AgentDefinition, AgentVersion] | None:
    """The agent already connected from this repository, folder and branch (or
    upload) and entry file in the workspace, with its first version. A blank branch
    is the repository's default one. From GitHub, a source naming no entry file is
    the one agent of its folder and branch, and an agent connected with no entry
    file stands for the first entry picked there; with ``claim`` that entry is
    recorded on it, so another entry gets its own agent, and the version whose row
    was claimed is appended to ``claimed`` when one is given; the version of each
    row whose claim was refused, to ``refused``."""
    rows = _connected_rows(organization_id, workspace_id, source)
    subfolder, entry, ref = _picked(source, source)
    candidates = _subfolder_candidates(rows, subfolder)
    default = ""
    if source.get("kind") != "archive" and any(
        bool(row_ref) != bool(ref) for _, _, row_ref in candidates
    ):
        default = _resolve_default_branch(
            organization_id,
            workspace_id,
            source,
            default_branch=default_branch,
            allow_network=allow_network,
            raise_on_uncached=raise_on_uncached,
        )
    return _match_candidates(
        candidates,
        kind=source.get("kind"),
        entry=entry,
        ref=ref,
        default=default,
        claim=claim,
        claimed=claimed,
        refused=refused,
    )


def existing_connected_agents(
    organization_id: Any,
    workspace_id: Any,
    source: Mapping[str, Any],
    entries: Iterable[Mapping[str, Any]],
) -> list[tuple[AgentDefinition, AgentVersion] | None]:
    """Batch lookup matching ``existing_connected_agent`` across entries of one
    source: loads the workspace and repository rows once and resolves the default
    branch at most once."""
    found_entries = list(entries)
    if not found_entries:
        return []
    rows = _connected_rows(organization_id, workspace_id, source)
    if not rows:
        return [None] * len(found_entries)
    kind = source.get("kind")
    by_subfolder: dict[str, list[tuple[HarnessAgentVersionRuntime, str, str]]] = {}
    for row, row_subfolder, row_entry, row_ref in rows:
        by_subfolder.setdefault(row_subfolder, []).append((row, row_entry, row_ref))
    default: Any = _UNSET
    matches: list[tuple[AgentDefinition, AgentVersion] | None] = []
    for found in found_entries:
        item_source = {
            **source,
            "subfolder": found.get("subfolder") or "",
            "entry": found.get("entry") or "",
        }
        subfolder, entry, item_ref = _picked(item_source, item_source)
        candidates = by_subfolder.get(subfolder, ())
        resolved_default = ""
        if kind != "archive" and any(
            bool(row_ref) != bool(item_ref) for _, _, row_ref in candidates
        ):
            if default is _UNSET:
                default = _default_branch(organization_id, workspace_id, source)
            resolved_default = default
        matches.append(
            _match_candidates(
                candidates,
                kind=kind,
                entry=entry,
                ref=item_ref,
                default=resolved_default,
                claim=False,
            )
        )
    return matches


def build_connect_source(
    payload: Mapping[str, Any], repository_id: int | None = None
) -> dict[str, Any] | None:
    """The connect source an environment build from a GitHub repository stands for:
    its repository, folder, branch and the entry file it names. None for any other
    source."""
    source = payload.get("source") or {}
    if source.get("kind") != "github":
        return None
    metadata = payload.get("metadata") or {}
    return _clean_source(
        {
            **source,
            "entry": metadata.get("agent_entry"),
            "repository_id": repository_id or source.get("repository_id"),
        }
    )


def connect_checked_source(
    *,
    organization,
    workspace,
    user,
    source: Mapping[str, Any],
    name: str,
    secret_values: Mapping[str, str] | None = None,
    secret_files: list | None = None,
    queue_check: bool = True,
    source_fingerprint: str | None = None,
    project_selection: ProductionProjectSelection | None = None,
    required_names: Iterable[str] | None = None,
    found_checked: bool = False,
    required_choices: Iterable[Iterable[str]] | None = None,
    connector: str = "auto",
) -> Connected:
    """Make the agent and its first version from a source already checked, under the
    lock every connect of it takes; the agent that already stands for it is answered
    instead. Without ``queue_check`` the version's check is left to the caller. With
    ``found_checked`` a newly created agent is marked confirmed right away (used when
    made by an environment build rather than connected on its own). A found agent's
    project selection runs after the lock block, in a transaction of its own, never
    while the agent's row is held."""
    workspace_id = getattr(workspace, "id", None)
    user_id = str(getattr(user, "pk", "") or "") or None
    normalized = str(connector or "auto").strip().lower()
    stored_connector = (
        normalized if normalized in SETTLED_PROVIDER_CONNECTORS else "auto"
    )
    default_branch = _warm_default_branch(organization.id, workspace_id, source)
    can_retry_outside_lock = not connection.in_atomic_block
    found = None
    claimed: list[Any] = []
    refused: list[Any] = []
    select_after = False
    while True:
        # A retried attempt's claim was rolled back with it.
        claimed.clear()
        refused.clear()
        try:
            with transaction.atomic():
                advisory_xact_lock(
                    connect_lock_name(organization.id, workspace_id, source)
                )
                found = existing_connected_agent(
                    organization.id,
                    workspace_id,
                    source,
                    claim=True,
                    default_branch=default_branch,
                    allow_network=not can_retry_outside_lock,
                    raise_on_uncached=can_retry_outside_lock,
                    claimed=claimed,
                    refused=refused,
                )
                if found is not None:
                    break
                definition = AgentDefinition.no_workspace_objects.create(
                    organization=organization,
                    workspace=workspace,
                    agent_name=str(name).strip()[:255],
                    agent_type=_connector_agent_type(stored_connector),
                    provider=(
                        None
                        if stored_connector == "auto"
                        else connector_provider(stored_connector)
                    ),
                    inbound=True,
                    description="",
                    found_checked_at=timezone.now() if found_checked else None,
                )
                version = create_agent_version(
                    definition,
                    parent=None,
                    env=None,
                    source=source,
                    agent_payload={
                        "connector": stored_connector,
                        "config": {},
                        "definition_owner": CONNECTED_OWNER,
                        **({"entry": source["entry"]} if source.get("entry") else {}),
                    },
                    secret_values=dict(secret_values or {}) or None,
                    secret_files=secret_files,
                    trigger=Trigger.CONNECT,
                    user=user if getattr(user, "pk", None) else None,
                    activate=queue_check,
                    source_fingerprint=source_fingerprint,
                    required_names=required_names,
                    required_choices=required_choices,
                )
                if project_selection is not None and project_selection.has_any:
                    # A refused claim left other agents' rows held in this
                    # transaction; a project lock must not follow them.
                    select_after = bool(refused)
                    if not select_after:
                        apply_production_project_selection(
                            agent_definition=definition,
                            selection=project_selection,
                            workspace=workspace,
                            user_id=user_id,
                            existing_agent=False,
                        )
                break
        except _DefaultBranchUncached:
            default_branch = _default_branch(organization.id, workspace_id, source)
            can_retry_outside_lock = False
    if found is not None:
        definition, version = found
        if project_selection is not None and project_selection.has_any:
            with transaction.atomic():
                apply_production_project_selection(
                    agent_definition=definition,
                    selection=project_selection,
                    workspace=workspace,
                    user_id=user_id,
                    existing_agent=True,
                )
        return Connected(
            definition,
            version,
            created=False,
            claimed=claimed[0] if claimed else None,
        )
    if select_after and project_selection is not None:
        with transaction.atomic():
            apply_production_project_selection(
                agent_definition=definition,
                selection=project_selection,
                workspace=workspace,
                user_id=user_id,
                existing_agent=False,
            )
    logger.info(
        "agent_connect_created",
        agent_definition_id=str(definition.id),
        version_id=str(version.id),
        kind=source.get("kind"),
        subfolder=source.get("subfolder") or "",
        entry=source.get("entry") or "",
    )
    return Connected(definition, version, created=True)


def _claimed_lookup(
    organization_id: Any, workspace_id: Any, source: Mapping[str, Any]
) -> tuple[AgentDefinition, AgentVersion] | None:
    """The agent already connected from this source, with the entry it names
    recorded on an agent connected with none, in a transaction of its own under the
    lock a build's claim of the source takes. GitHub is asked only outside it."""
    default_branch = _warm_default_branch(organization_id, workspace_id, source)
    can_retry_outside_lock = not connection.in_atomic_block
    while True:
        try:
            with transaction.atomic():
                advisory_xact_lock(
                    connect_lock_name(organization_id, workspace_id, source)
                )
                return existing_connected_agent(
                    organization_id,
                    workspace_id,
                    source,
                    claim=True,
                    default_branch=default_branch,
                    allow_network=not can_retry_outside_lock,
                    raise_on_uncached=can_retry_outside_lock,
                )
        except _DefaultBranchUncached:
            default_branch = _default_branch(organization_id, workspace_id, source)
            can_retry_outside_lock = False


def claim_admitted_entry(
    organization_id: Any,
    workspace_id: Any,
    source: Mapping[str, Any],
    definition_id: Any,
    *,
    default_branch: Any = _UNSET,
) -> Any:
    """Record the entry a build names on the connected agent its admission matched,
    under the connect lock and the agent's row the caller holds; GitHub is never
    asked. The version whose row was claimed, or None when the build names no entry
    or the row records it already. Refused when the source no longer stands for
    this agent, or when the claim did not land."""
    from simulate.services.harness_agent_versions import _side_row

    def removed() -> HostedHarnessError:
        return HostedHarnessError(
            "agent_not_found",
            "The agent this build reuses was removed; build again",
            status_code=409,
        )

    found = existing_connected_agent(
        organization_id,
        workspace_id,
        source,
        claim=False,
        default_branch=default_branch,
        allow_network=False,
    )
    if found is None or found[0].id != definition_id:
        raise removed()
    entry = str(source.get("entry") or "")
    if not entry:
        return None
    row = _side_row(found[1].id)
    if row is None:
        raise removed()
    if _picked(row.source or {}, row.agent_payload or {})[1]:
        return None
    if not _claim_entry(row, entry):
        raise removed()
    return row.agent_version_id


def connect_agent(
    *,
    organization,
    workspace,
    user,
    source: Mapping[str, Any],
    name: str,
    env_values: Mapping[str, str] | None = None,
    secret_files: list | None = None,
    project_selection: ProductionProjectSelection | None = None,
    required_names: Iterable[str] | None = None,
    required_choices: Iterable[Iterable[str]] | None = None,
) -> Connected:
    """Make the agent and its first version from a source, and start the version's
    reading. The same repository, folder and branch connected again answers the
    agent that already stands for it."""
    from simulate.services.agent_versions import branch_head_of

    _require_reading()
    workspace_id = getattr(workspace, "id", None)
    user_id = str(getattr(user, "pk", "") or "") or None
    cleaned = _clean_source(source)
    cleaned = _check_source(organization.id, workspace_id, cleaned)
    found = _claimed_lookup(organization.id, workspace_id, cleaned)
    if found is not None:
        definition, version = found
        if project_selection is not None and project_selection.has_any:
            with transaction.atomic():
                apply_production_project_selection(
                    agent_definition=definition,
                    selection=project_selection,
                    workspace=workspace,
                    user_id=user_id,
                    existing_agent=True,
                )
        logger.info(
            "agent_connect_exists",
            agent_definition_id=str(definition.id),
            version_id=str(version.id),
        )
        return Connected(definition, version, created=False)
    if cleaned.get("kind") == "github" and not cleaned.get("commit_sha"):
        cleaned["commit_sha"] = branch_head_of(organization.id, workspace_id, cleaned)
    return connect_checked_source(
        organization=organization,
        workspace=workspace,
        user=user,
        source=cleaned,
        name=name,
        secret_values=env_values,
        secret_files=secret_files,
        source_fingerprint=uploaded_fingerprint(organization.id, cleaned),
        project_selection=project_selection,
        required_names=required_names,
        required_choices=required_choices,
    )


def has_bound_environment(definition_id: Any) -> bool:
    """Whether an environment build has already been bound to any version of this
    agent (including cancelled, failed or soft-deleted builds)."""
    return HostedHarnessJob._base_manager.filter(
        environment__isnull=True,
        agent_version__agent_definition_id=definition_id,
    ).exists()


def found_check_required(definition: AgentDefinition) -> bool:
    """A code agent connected on its own is built or run only once someone confirmed
    what its first reading found. A Vapi, Retell, LiveKit or phone agent's
    definition is read from its platform or entered by hand, so nothing waits. An
    agent created by (or already bound to) an environment build also does not wait."""
    if definition.found_checked_at is not None:
        return False
    has_code_connect = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition.id,
        trigger=Trigger.CONNECT,
        source_kind__in=(SourceKind.GITHUB, SourceKind.ARCHIVE),
    ).exists()
    if not has_code_connect:
        return False
    return not has_bound_environment(definition.id)


def require_found_check(definition: AgentDefinition) -> None:
    if found_check_required(definition):
        raise HostedHarnessError(
            "found_check_required",
            "Check what we found about this agent before building from it",
            status_code=409,
        )


def found_check(definition: AgentDefinition, user=None) -> AgentDefinition:
    """Record that what the first reading found was confirmed; a second confirmation
    changes nothing. Refused while no version of the agent has a stored reading."""
    if (
        found_check_required(definition)
        and not AgentVersionSetup.no_workspace_objects.filter(
            agent_version__agent_definition_id=definition.id,
            agent_version__deleted=False,
            status=AgentVersionSetup.Status.STORED,
        ).exists()
    ):
        raise HostedHarnessError(
            "reading_not_finished",
            "Nothing was found about this agent yet; wait for its check to finish",
            status_code=409,
        )
    now = timezone.now()
    AgentDefinition.no_workspace_objects.filter(
        id=definition.id, found_checked_at__isnull=True
    ).update(found_checked_at=now, updated_at=now)
    definition.refresh_from_db(fields=["found_checked_at"])
    logger.info(
        "agent_found_checked",
        agent_definition_id=str(definition.id),
        user_id=str(getattr(user, "pk", "") or ""),
    )
    return definition
