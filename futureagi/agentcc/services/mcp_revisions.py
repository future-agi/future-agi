"""Tool revisions and pin approval (M21): the Django side of tool pinning (M20).

The gateway pins each tool of an org's own MCP servers to the revision an
admin accepted, ``mcp.pinning.pins["<server_id>/<tool>"]`` in the org config:
a tool whose definition changed, or a tool a server added later, is held (not
listed, and a call is refused with ``tool_quarantined``) until an admin
accepts it. This module:

- pulls the held revisions from the gateway (``GET /-/mcp/revisions``) into
  ``AgentccMCPToolRevision`` rows, one per revision, with the definition and
  the field-level diff an admin reviews; a pending row the gateway no longer
  reports is superseded;
- accepts a revision: writes its pin through the org config writer (org lock
  first, then the push), so the gateway serves it at once; or rejects it,
  which keeps the tool held;
- pins the tools of a server with no pins yet as the gateway first listed
  them (its baseline), when ``auto_baseline`` is on. A server added from the
  connector catalog is pinned at add instead, to the listing taken then
  (``listing_pins``), in the same config version as the server.

The pins are written only here and by the catalog add; the org config editor
can also edit ``mcp.pinning`` as a whole, which is an admin write too.
"""

import copy
import random
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import timedelta
from typing import TypedDict

import httpx
import structlog
from django.db import IntegrityError, OperationalError, connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from psycopg.errors import LockNotAvailable

from accounts.models import Organization, User
from agentcc.models import AgentccOrgConfig
from agentcc.models.mcp_tool_revision import AgentccMCPToolRevision
from agentcc.services import config_push, org_config_writer
from agentcc.services.gateway_admin import mcp_revisions as gateway_revisions
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.guardrail_sync import lock_active_org_config, org_config_versions
from agentcc.services.managed_models_default import initial_managed_models


class ConfigWarning(TypedDict):
    code: str
    message: str


class PullResult(TypedDict):
    reported: int
    superseded: int
    baselined: list[str]
    gateway_synced: bool
    warnings: list[ConfigWarning]


class BaselineResult(TypedDict):
    server_id: str
    approved: list[dict[str, object]]
    version: int | None
    gateway_synced: bool | None


_ORG_CONFIG_COPY_FIELDS = (
    "workspace_id",
    "guardrails",
    "routing",
    "cache",
    "rate_limiting",
    "budgets",
    "cost_tracking",
    "ip_acl",
    "alerting",
    "privacy",
    "tool_policy",
    "mcp",
    "a2a",
    "audit",
    "model_database",
    "model_map",
    "managed_models",
    "tools",
    "identity",
)


# One tick of ``pull_all`` starts no org past this many seconds. The admin client
# gives up on a call after 10 s and a pull makes at most three, so a tick ends
# inside its activity's 120 s limit even with a slow gateway.
PULL_BUDGET_SECONDS = 60
# How long a tick waits for one lock of an org that a config save holds.
PULL_LOCK_WAIT = "1s"


def is_gateway_synced(warnings: list[ConfigWarning]) -> bool:
    return not any(w["code"] == "gateway_sync_failed" for w in warnings)


def _write_config_version_locked(
    org: Organization,
    updater: Callable[[AgentccOrgConfig], None],
    *,
    description: str,
    user: User | None = None,
) -> AgentccOrgConfig:
    """Create a new active ``AgentccOrgConfig`` version; the caller holds the org lock."""
    org_config_writer.lock_org(org.pk)
    active = lock_active_org_config(org)
    latest = org_config_versions(org).order_by("-version").first()
    next_version = (latest.version + 1) if latest is not None else 1
    kwargs: dict[str, object] = {}
    if active is not None:
        for field in _ORG_CONFIG_COPY_FIELDS:
            val = getattr(active, field)
            kwargs[field] = copy.deepcopy(val) if isinstance(val, (dict, list)) else val
    else:
        kwargs["managed_models"] = initial_managed_models(org)
    config = AgentccOrgConfig(
        organization=org,
        version=next_version,
        is_active=True,
        created_by=user,
        change_description=description,
        **kwargs,
    )
    updater(config)
    from agentcc.services.mcp_plan_limit import enforce_mcp_server_limit

    enforce_mcp_server_limit(active, config, org=org)
    config_push.validate_org_config(config)
    if active is not None:
        org_config_versions(org).filter(is_active=True).update(is_active=False)
    config.save()
    return config


def _push_config_version(
    org: Organization, config: AgentccOrgConfig
) -> list[ConfigWarning]:
    """Best-effort gateway push after the config transaction has committed."""
    warnings: list[ConfigWarning] = []
    try:
        synced = config_push.push_org_config(str(org.pk), config)
    except Exception as exc:  # noqa: BLE001 - gateway sync is best-effort after DB commit
        logger.warning(
            "mcp_revision_config_push_failed",
            org_id=str(org.pk),
            version=config.version,
            error=type(exc).__name__,
        )
        synced = False
    if not synced:
        warnings.append(
            {
                "code": "gateway_sync_failed",
                "message": config_push.GATEWAY_SYNC_WARNING,
            }
        )
    return warnings


def write_config_version_with(
    org: Organization,
    updater: Callable[[AgentccOrgConfig], None],
    *,
    description: str,
    user: User | None = None,
) -> tuple[AgentccOrgConfig, list[ConfigWarning]]:
    """Create a new active ``AgentccOrgConfig`` version via ``updater`` and push it."""
    with transaction.atomic():
        config = _write_config_version_locked(
            org, updater, description=description, user=user
        )
    return config, _push_config_version(org, config)


logger = structlog.get_logger(__name__)

Status = AgentccMCPToolRevision.Status

# The definition fields a revision covers, in diff order (M20's pin.Fields).
FIELDS = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")
# MCP's tool name rule (connector_tool_listing.TOOL_NAME).
TOOL_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
REVISION = re.compile(r"^[0-9a-f]{64}$")
# The most rows one list answers with, newest first.
LIST_LIMIT = 500
# How long after a server is added the schedule accepts its first tool list.
BASELINE_WINDOW = timedelta(days=1)

REVISION_NOT_FOUND = "mcp_revision_not_found"
REVISION_DECIDED = "mcp_revision_decided"
SERVER_NOT_FOUND = "mcp_server_not_found"


class RevisionError(Exception):
    """A refused decision, with a stable ``code`` and the HTTP ``status``."""

    status = 400

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class RevisionNotFound(RevisionError):
    status = 404


class RevisionConflict(RevisionError):
    status = 409


# --- Pins in an mcp section ---------------------------------------------------


def pinning_settings(mcp: Mapping[str, object] | None) -> dict[str, object]:
    """``mcp.pinning`` with the gateway's defaults (quarantine, quarantine,
    auto_baseline on)."""
    pinning = (mcp or {}).get("pinning")
    pinning = pinning if isinstance(pinning, Mapping) else {}
    auto = pinning.get("auto_baseline")
    return {
        "mode": pinning.get("mode") or "quarantine",
        "new_tools": pinning.get("new_tools") or "quarantine",
        "auto_baseline": True if auto is None else auto is True,
    }


def pins_of(mcp: Mapping[str, object] | None) -> dict[str, str]:
    """A copy of ``mcp.pinning.pins``."""
    pinning = (mcp or {}).get("pinning")
    pins = pinning.get("pins") if isinstance(pinning, Mapping) else None
    return dict(pins) if isinstance(pins, Mapping) else {}


def server_pinned(pins: Mapping[str, str], server_id: str) -> bool:
    prefix = f"{server_id}/"
    return any(key.startswith(prefix) for key in pins)


def set_pins(mcp: dict, pins: Mapping[str, str]) -> None:
    """Set ``mcp.pinning.pins`` (in place) to ``pins``, less the pins of a
    server the section no longer has."""
    servers = mcp.get("servers")
    servers = servers if isinstance(servers, Mapping) else {}
    kept = {key: rev for key, rev in pins.items() if key.split("/", 1)[0] in servers}
    pinning = mcp.get("pinning")
    pinning = dict(pinning) if isinstance(pinning, Mapping) else {}
    pinning["pins"] = kept
    mcp["pinning"] = pinning


def drop_stale_pins(mcp: dict, previous: Mapping[str, object] | None = None) -> None:
    """Drop (in place) the pins of servers the section no longer has, and those
    of ``previous`` for a server that answers at another URL since. A server
    under the same id would be held to the tools accepted for the one before."""
    servers, before = _servers(mcp), _servers(previous or {})
    moved = {
        server_id
        for server_id, entry in servers.items()
        if server_id in before and _url_of(entry) != _url_of(before[server_id])
    }
    pins, old = pins_of(mcp), pins_of(previous)
    kept = {
        key: revision
        for key, revision in pins.items()
        if (server_id := key.split("/", 1)[0]) in servers
        and not (server_id in moved and old.get(key) == revision)
    }
    if kept != pins:
        set_pins(mcp, kept)


def _url_of(entry: object) -> object:
    return entry.get("url") if isinstance(entry, Mapping) else None


def listing_pins(server_id: str, tools: Iterable[object]) -> dict[str, str] | None:
    """The pins of a catalog add's listing (CN-ADD): each listed tool at the
    revision the gateway listed it at. A tool whose name breaks MCP's rule is
    never exposed and is left out (were the gateway to list it, it would be
    held as new). None when a tool has no revision (a gateway built before
    revisions): then nothing is pinned at add, and the gateway pins the
    server's first listing instead (auto_baseline)."""
    pins = {}
    for tool in tools:
        name, revision = getattr(tool, "name", ""), getattr(tool, "revision", "")
        if not TOOL_NAME.fullmatch(name or ""):
            continue
        if not REVISION.fullmatch(revision or ""):
            return None
        pins[f"{server_id}/{name}"] = revision
    return pins


def pin_listing(mcp: dict, server_id: str, tools: Iterable[object]) -> bool:
    """Pin ``server_id``'s tools in ``mcp`` (in place) to the add's listing,
    replacing any pin a removed server of the same id left. Returns whether
    it pinned (``listing_pins``)."""
    pins = listing_pins(server_id, tools)
    if pins is None:
        return False
    current = {
        key: rev
        for key, rev in pins_of(mcp).items()
        if not key.startswith(f"{server_id}/")
    }
    current.update(pins)
    set_pins(mcp, current)
    return True


# --- Pull ---------------------------------------------------------------------


def _active_mcp(org: Organization) -> dict:
    config = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .only("mcp")
        .first()
    )
    mcp = config.mcp if config is not None else None
    return mcp if isinstance(mcp, dict) else {}


def _servers(mcp: Mapping[str, object]) -> dict:
    servers = mcp.get("servers")
    return servers if isinstance(servers, dict) else {}


def pull(
    org: Organization, *, baseline: bool = True, servers: set[str] | None = None
) -> PullResult:
    """Bring the org's rows in line with the gateway: one row per held
    revision the gateway reports (new rows ``pending``), each pending row it
    no longer reports ``superseded``, until it is reported again. With
    ``baseline``, a server with no pins yet (of ``servers`` only, when given)
    is pinned as the gateway first listed it (``auto_baseline``).

    Gateway reads happen before taking the org's config locks and any baseline
    push happens after commit, so slow gateway calls never block concurrent
    config saves. A failed inventory fetch or refused baseline rolls back the
    whole pull; an ordinary baseline push failure keeps both inventory and pins
    and returns the writer's warnings with ``gateway_synced=False``.
    """
    initial_mcp = _active_mcp(org)
    records = (
        gateway_revisions.list_revisions(str(org.pk)) if _servers(initial_mcp) else []
    )
    baseline_found = _fetch_baseline_pins(org, initial_mcp, servers) if baseline else {}

    baseline_config: AgentccOrgConfig | None = None
    baselined: list[str] = []
    with transaction.atomic():
        org_config_writer.lock_org(org.pk)
        mcp = _active_mcp(org)
        if not _servers(mcp):
            records = []
        pins = pins_of(mcp)
        reported = set()
        for record in records:
            reported.add((record["server_id"], record["tool"], record["revision"]))
            _upsert(org, record, pins.get(f"{record['server_id']}/{record['tool']}"))
        stale = AgentccMCPToolRevision.objects.filter(
            organization=org, status=Status.PENDING
        )
        superseded = [
            row.pk
            for row in stale
            if (row.server_id, row.tool, row.revision) not in reported
        ]
        if superseded:
            AgentccMCPToolRevision.objects.filter(pk__in=superseded).update(
                status=Status.SUPERSEDED
            )
        # Observations, remembered definitions, superseding and the baseline
        # describe one pull. A refused baseline must leave none of them behind.
        if baseline and baseline_found:
            baselined, baseline_config = _apply_baseline_locked(
                org, mcp, baseline_found
            )

    warnings = (
        _push_config_version(org, baseline_config)
        if baseline_config is not None
        else []
    )
    if baselined:
        logger.info("mcp_tools_baselined", org_id=str(org.pk), servers=baselined)
    return {
        "reported": len(records),
        "superseded": len(superseded),
        "baselined": baselined,
        "gateway_synced": is_gateway_synced(warnings),
        "warnings": warnings,
    }


def _upsert(
    org: Organization, record: Mapping[str, object], pinned: str | None
) -> AgentccMCPToolRevision:
    """One row per reported revision, created pending. A rejected row stays
    rejected. A superseded or accepted one that the gateway holds is pending
    again, unless it is the ``pinned`` one: then the gateway has not applied
    the pin yet. The accepted definition the gateway sends with it is kept on
    the accepted revision's row, so its diff outlives the gateway's memory."""
    previous = record.get("previous_revision") or ""
    previous_definition = record.get("previous_definition")
    if previous and isinstance(previous_definition, dict):
        _remember(
            org, record["server_id"], record["tool"], previous, previous_definition
        )
    diff = record.get("diff") or []
    if not diff and previous:
        accepted = _definition_of(org, record["server_id"], record["tool"], previous)
        raw_def = record.get("definition")
        if accepted and isinstance(raw_def, Mapping):
            diff = definition_diff(accepted, raw_def)
    raw_first_seen = record.get("first_seen_at")
    first_seen = (
        parse_datetime(raw_first_seen) if isinstance(raw_first_seen, str) else None
    ) or timezone.now()
    lookup = {
        "organization": org,
        "server_id": record["server_id"],
        "tool": record["tool"],
        "revision": record["revision"],
    }
    defaults = {
        "definition": record["definition"],
        "previous_revision": previous,
        "diff": diff,
        "first_seen_at": first_seen,
    }
    try:
        with transaction.atomic():
            row, created = AgentccMCPToolRevision.objects.get_or_create(
                **lookup, defaults=defaults
            )
    except IntegrityError:  # a concurrent pull created it first
        row, created = AgentccMCPToolRevision.objects.get(**lookup), False
    if not created and row.status == Status.PENDING:
        changed = {
            k: v
            for k, v in defaults.items()
            if k != "first_seen_at" and getattr(row, k) != v
        }
        if changed:
            for key, value in changed.items():
                setattr(row, key, value)
            row.save(update_fields=list(changed))
    reopened = (
        row.status in (Status.SUPERSEDED, Status.APPROVED) and row.revision != pinned
    )
    if reopened:
        changed = {
            **defaults,
            "status": Status.PENDING,
            "decided_by": None,
            "decided_at": None,
        }
        for key, value in changed.items():
            setattr(row, key, value)
        row.save(update_fields=list(changed))
    if created or reopened:
        logger.info(
            "mcp_tool_revision_held",
            org_id=str(org.pk),
            server_id=row.server_id,
            tool=row.tool,
            revision=row.revision,
            reason=reason_of(row),
        )
    return row


def _remember(org, server_id, tool, revision, definition) -> None:
    """Keep the definition of an accepted revision (a row decided ``approved``
    by the add or the baseline when no admin decided it)."""
    lookup = {
        "organization": org,
        "server_id": server_id,
        "tool": tool,
        "revision": revision,
    }
    try:
        with transaction.atomic():
            row, created = AgentccMCPToolRevision.objects.get_or_create(
                **lookup,
                defaults={"definition": definition, "status": Status.APPROVED},
            )
    except IntegrityError:
        row, created = AgentccMCPToolRevision.objects.get(**lookup), False
    if not created and not row.definition:
        row.definition = definition
        row.save(update_fields=["definition"])


def _definition_of(org, server_id, tool, revision) -> dict | None:
    row = (
        AgentccMCPToolRevision.objects.filter(
            organization=org, server_id=server_id, tool=tool, revision=revision
        )
        .only("definition")
        .first()
    )
    return row.definition if row is not None and row.definition else None


def definition_diff(
    before: Mapping[str, object], after: Mapping[str, object]
) -> list[dict]:
    """The fields that differ, in ``FIELDS`` order, as mcp-revision-v1 diff
    items; a side that lacks the field has no value."""
    out = []
    for field in FIELDS:
        if before.get(field) != after.get(field):
            item: dict[str, object] = {"field": field}
            if field in before:
                item["before"] = before[field]
            if field in after:
                item["after"] = after[field]
            out.append(item)
    return out


def _unpinned(mcp: Mapping[str, object]) -> set[str]:
    """The servers that wait for their first accepted tool list."""
    settings = pinning_settings(mcp)
    if settings["mode"] == "off" or not settings["auto_baseline"]:
        return set()
    pins = pins_of(mcp)
    return {sid for sid in _servers(mcp) if not server_pinned(pins, sid)}


def _fetch_baseline_pins(
    org: Organization, mcp: Mapping[str, object], only: set[str] | None = None
) -> dict[str, dict[str, str]]:
    """Fetch candidate baseline pins from the gateway outside any DB lock: for
    each server with no pins yet (of ``only``, when given), the tools the gateway
    lists for it now (GET /-/mcp/tools: each tool's revision, none held)."""
    targets = _unpinned(mcp)
    if only is not None:
        targets &= only
    if not targets:
        return {}
    found: dict[str, dict[str, str]] = {}
    for tool in gateway_revisions.list_tools(str(org.pk)):
        server_id, name, revision = (
            tool.get("server_id"),
            tool.get("upstream_name"),
            tool.get("revision"),
        )
        if (
            server_id in targets
            and isinstance(name, str)
            and TOOL_NAME.fullmatch(name)
            and isinstance(revision, str)
            and REVISION.fullmatch(revision)
            and tool.get("quarantined") is not True
        ):
            found.setdefault(server_id, {})[f"{server_id}/{name}"] = revision  # type: ignore[arg-type]
    return found


def _apply_baseline_locked(
    org: Organization,
    mcp: Mapping[str, object],
    found: Mapping[str, Mapping[str, str]],
) -> tuple[list[str], AgentccOrgConfig | None]:
    """Write a new config version with baseline pins under the org lock.

    Re-checks pinning settings, servers, and existing pins under the lock so
    concurrent config saves or pin approvals are never overwritten.
    """
    settings = pinning_settings(mcp)
    if settings["mode"] == "off" or not settings["auto_baseline"]:
        return [], None
    current_pins = pins_of(mcp)
    current_servers = _servers(mcp)
    eligible = {
        server_id: server_pins
        for server_id, server_pins in found.items()
        if server_id in current_servers and not server_pinned(current_pins, server_id)
    }
    if not eligible:
        return [], None
    pinned: list[str] = []

    def updater(config: AgentccOrgConfig) -> None:
        section = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        current = pins_of(section)
        for server_id, server_pins in sorted(eligible.items()):
            if server_id in _servers(section) and not server_pinned(current, server_id):
                current.update(server_pins)
                pinned.append(server_id)
        set_pins(section, current)
        config.mcp = section

    config = _write_config_version_locked(
        org,
        updater,
        description=(
            "Pin the tools of MCP servers "
            + ", ".join(sorted(eligible))
            + " as the gateway first listed them"
        ),
    )
    return pinned, config


def _now() -> float:
    return time.monotonic()


def _same_for_every_org(error: GatewayClientError) -> bool:
    """Whether the next org would get the same answer: the gateway is out of
    reach, refuses the admin token or serves no MCP."""
    if isinstance(error.__cause__, httpx.HTTPError):
        return True
    if error.status_code == 404:
        return error.error_code != "org_not_found"
    return error.status_code in (401, 403)


def _pull_unless_locked(org: Organization, servers: set[str]) -> PullResult | None:
    """``pull`` with a first listing accepted for ``servers`` only, or None when
    a config save holds the org's locks."""
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('lock_timeout', %s, true)", [PULL_LOCK_WAIT]
                )
            return pull(org, servers=servers)
    except OperationalError as error:
        if isinstance(error.__cause__, LockNotAvailable):
            return None
        raise


def _recently_added(org: Organization, mcp: Mapping[str, object]) -> set[str]:
    """The servers added within ``BASELINE_WINDOW`` that have no pins yet."""
    waiting = _unpinned(mcp)
    if not waiting:
        return waiting
    earlier = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, created_at__lt=timezone.now() - BASELINE_WINDOW
        )
        .order_by("-version")
        .values_list("mcp", flat=True)
        .first()
    )
    return waiting - set(_servers(earlier if isinstance(earlier, dict) else {}))


def _nothing_to_write(org: Organization, added: set[str]) -> bool:
    """Whether a tick has nothing to write for the org, which is decided before
    its config lock is taken: no server was added, the gateway holds no revision
    and no row is pending."""
    if added or gateway_revisions.list_revisions(str(org.pk)):
        return False
    return not AgentccMCPToolRevision.objects.filter(
        organization=org, status=Status.PENDING
    ).exists()


def pull_all() -> dict[str, int]:
    """One tick of the schedule: ``pull`` for the orgs that run MCP servers.

    Only a server added within ``BASELINE_WINDOW`` gets its first tool list
    accepted here. One that was there before is served as it was, until an
    Owner or Admin opens Tool revisions: accepting it unasked would start to
    hold back tools its vendor changes, with nobody told.

    In random order and within ``PULL_BUDGET_SECONDS``, so a slow org cannot
    starve the rest; an org not reached (``deferred``) or in the middle of a
    config save (``skipped_locked``) waits for a later tick, and so does one the
    gateway has not loaded yet. An org whose gateway call fails is skipped and
    logged. A failure that every org would get ends the tick with one log line."""
    deadline = _now() + PULL_BUDGET_SECONDS
    ids = list(
        AgentccOrgConfig.no_workspace_objects.filter(
            is_active=True, deleted=False, mcp__enabled=True
        ).values_list("pk", flat=True)
    )
    random.shuffle(ids)
    result = {
        "pulled": 0,
        "failed": 0,
        "unsynced": 0,
        "skipped_locked": 0,
        "deferred": 0,
    }
    for done, pk in enumerate(ids):
        if _now() >= deadline:
            result["deferred"] = len(ids) - done
            break
        config = (
            AgentccOrgConfig.no_workspace_objects.filter(pk=pk, is_active=True)
            .select_related("organization")
            .first()
        )
        mcp = config.mcp if config is not None else None
        if config is None or not isinstance(mcp, dict) or not _servers(mcp):
            continue
        org, org_id = config.organization, str(config.organization_id)
        try:
            added = _recently_added(org, mcp)
            if _nothing_to_write(org, added):
                result["pulled"] += 1
                continue
            pulled = _pull_unless_locked(org, added)
        except GatewayClientError as exc:
            if exc.status_code == 404 and exc.error_code == "org_not_found":
                continue  # not loaded by the gateway yet
            result["failed"] += 1
            if _same_for_every_org(exc):
                result["deferred"] = len(ids) - done - 1
                logger.warning(
                    "mcp_tool_revision_pull_stopped",
                    status_code=exc.status_code,
                    error=str(exc),
                )
                break
            logger.warning(
                "mcp_tool_revision_pull_failed",
                org_id=org_id,
                status_code=exc.status_code,
                error_code=exc.error_code,
                error=str(exc),
            )
            continue
        except Exception:
            result["failed"] += 1
            logger.exception("mcp_tool_revision_pull_failed", org_id=org_id)
            continue
        if pulled is None:
            result["skipped_locked"] += 1
            continue
        result["pulled"] += 1
        if not pulled["gateway_synced"]:
            result["unsynced"] += 1
            logger.warning(
                "mcp_tool_revision_pull_unsynced",
                org_id=org_id,
                warnings=pulled["warnings"],
            )
    return result


# --- Reads --------------------------------------------------------------------


def reason_of(row: AgentccMCPToolRevision) -> str:
    """changed (it replaces an accepted revision) or new."""
    return "changed" if row.previous_revision else "new"


def rows_for(org: Organization, status: str | None) -> list[AgentccMCPToolRevision]:
    rows = AgentccMCPToolRevision.objects.filter(organization=org).select_related(
        "decided_by"
    )
    if status:
        rows = rows.filter(status=status)
    return list(rows.order_by("-first_seen_at", "-pk")[:LIST_LIMIT])


def describe(row: AgentccMCPToolRevision) -> dict[str, object]:
    """A row as the API answers it: the definition an admin reviews, the
    accepted one it would replace (when known) and what changed."""
    previous = (
        _definition_of(
            row.organization_id, row.server_id, row.tool, row.previous_revision
        )
        if row.previous_revision
        else None
    )
    return {
        "id": row.pk,
        "server_id": row.server_id,
        "tool": row.tool,
        "revision": row.revision,
        "previous_revision": row.previous_revision or None,
        "reason": reason_of(row),
        "status": row.status,
        "definition": row.definition,
        "previous_definition": previous,
        "diff": row.diff,
        "first_seen_at": row.first_seen_at,
        "decided_by": row.decided_by.email if row.decided_by else None,
        "decided_at": row.decided_at,
    }


# --- Decisions ----------------------------------------------------------------


def _locked_row(org: Organization, revision_id: int) -> AgentccMCPToolRevision:
    row = (
        AgentccMCPToolRevision.objects.select_for_update()
        .filter(organization=org, pk=revision_id)
        .first()
    )
    if row is None:
        raise RevisionNotFound(REVISION_NOT_FOUND, "MCP tool revision not found.")
    return row


def _write_pins(
    org: Organization, pins: Mapping[str, str], *, actor: User, description: str
):
    """Write ``pins`` into the active version through the org config writer
    (which pushes it). Raises ``RevisionConflict`` for a server the config no
    longer has."""

    def updater(config: AgentccOrgConfig) -> None:
        section = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        servers = _servers(section)
        current = pins_of(section)
        for key, revision in pins.items():
            server_id = key.split("/", 1)[0]
            if server_id not in servers:
                raise RevisionConflict(
                    SERVER_NOT_FOUND,
                    f"The org has no MCP server {server_id} any more, so its tool "
                    "cannot be accepted.",
                )
            current[key] = revision
        set_pins(section, current)
        config.mcp = section

    return write_config_version_with(org, updater, description=description, user=actor)


def _decide(rows, status: str, actor: User) -> None:
    now = timezone.now()
    for row in rows:
        row.status, row.decided_by, row.decided_at = status, actor, now
        row.save(update_fields=["status", "decided_by", "decided_at"])


def _supersede_others(org, accepted: list[AgentccMCPToolRevision]) -> None:
    """Every other pending or accepted revision of an accepted tool."""
    for row in accepted:
        AgentccMCPToolRevision.objects.filter(
            organization=org,
            server_id=row.server_id,
            tool=row.tool,
            status__in=[Status.PENDING, Status.APPROVED],
        ).exclude(pk=row.pk).update(status=Status.SUPERSEDED)


def approve(org: Organization, revision_id: int, actor: User) -> dict[str, object]:
    """Accept one held revision: its pin is written and pushed, so the
    gateway serves the tool as it is now. A pending or rejected revision can
    be accepted; an accepted or superseded one is ``mcp_revision_decided``,
    until the gateway holds it again and a pull makes it pending."""
    with transaction.atomic():
        org_config_writer.lock_org(org.pk)
        row = _locked_row(org, revision_id)
        if row.status not in (Status.PENDING, Status.REJECTED):
            raise RevisionConflict(
                REVISION_DECIDED, f"This revision is already {row.status}."
            )
        config, warnings = _write_pins(
            org,
            {f"{row.server_id}/{row.tool}": row.revision},
            actor=actor,
            description=(
                f"Accept MCP tool {row.server_id}/{row.tool} at revision "
                f"{row.revision[:12]}"
            ),
        )
        _decide([row], Status.APPROVED, actor)
        _supersede_others(org, [row])
    logger.info(
        "mcp_tool_revision_approved",
        org_id=str(org.pk),
        server_id=row.server_id,
        tool=row.tool,
        revision=row.revision,
        actor_id=str(actor.pk),
        version=config.version,
    )
    return {
        **describe(row),
        "version": config.version,
        "gateway_synced": is_gateway_synced(warnings),
    }


def reject(org: Organization, revision_id: int, actor: User) -> dict[str, object]:
    """Reject one pending revision: the pin stays as it is, so the tool stays
    held (and a revert to the accepted definition is served again)."""
    with transaction.atomic():
        org_config_writer.lock_org(org.pk)
        row = _locked_row(org, revision_id)
        if row.status != Status.PENDING:
            raise RevisionConflict(
                REVISION_DECIDED, f"This revision is already {row.status}."
            )
        _decide([row], Status.REJECTED, actor)
    logger.info(
        "mcp_tool_revision_rejected",
        org_id=str(org.pk),
        server_id=row.server_id,
        tool=row.tool,
        revision=row.revision,
        actor_id=str(actor.pk),
    )
    return describe(row)


def approve_baseline(org: Organization, server_id: str, actor: User) -> BaselineResult:
    """Accept every pending revision of one server at once (a server whose
    tools are all new, such as one added while auto_baseline is off), in one
    config version. Nothing pending writes nothing."""
    with transaction.atomic():
        org_config_writer.lock_org(org.pk)
        rows = list(
            AgentccMCPToolRevision.objects.select_for_update()
            .filter(organization=org, server_id=server_id, status=Status.PENDING)
            .order_by("tool", "-first_seen_at")
        )
        latest: dict[str, AgentccMCPToolRevision] = {}
        for row in rows:
            latest.setdefault(row.tool, row)
        if not latest:
            return {
                "server_id": server_id,
                "approved": [],
                "version": None,
                "gateway_synced": None,
            }
        config, warnings = _write_pins(
            org,
            {f"{server_id}/{tool}": row.revision for tool, row in latest.items()},
            actor=actor,
            description=f"Accept the {len(latest)} held tools of MCP server {server_id}",
        )
        accepted = list(latest.values())
        _decide(accepted, Status.APPROVED, actor)
        _supersede_others(org, accepted)
    logger.info(
        "mcp_tool_revisions_baseline_approved",
        org_id=str(org.pk),
        server_id=server_id,
        tools=sorted(latest),
        actor_id=str(actor.pk),
        version=config.version,
    )
    return {
        "server_id": server_id,
        "approved": [describe(row) for row in accepted],
        "version": config.version,
        "gateway_synced": is_gateway_synced(warnings),
    }
