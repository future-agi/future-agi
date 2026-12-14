import hashlib
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, F, Min, Q, QuerySet
from django.utils import timezone
from rest_framework.renderers import JSONRenderer

from agentcc.models import AgentccAPIKey
from agentcc.services.gateway_client import (
    GatewayClientError,
    _stringify_metadata,
    get_gateway_client,
)
from agentcc.services.key_metadata import (
    PLATFORM_SPEECH_RELAY,
    platform_key_metadata,
    platform_speech_relay,
)
from tfc.temporal.drop_in import temporal_activity

if TYPE_CHECKING:
    from accounts.models import Organization

logger = structlog.get_logger(__name__)

# The most one key may take in the gateway's key sync, rendered as the bulk
# endpoint renders it; the gateway leaves out a larger one. A key is a few
# short fields plus the models, providers and metadata set on it, and
# GATEWAY_KEY_PAGE_MAX keys of this size (8 MiB) fit in the 10 MiB the
# gateway reads of one page.
GATEWAY_KEY_MAX_BYTES = 32 << 10

# The most keys one page of the bulk endpoint carries.
GATEWAY_KEY_PAGE_MAX = 256

# The widest sync_version a key can reach (a BigIntegerField). A key is
# measured against GATEWAY_KEY_MAX_BYTES with it, so a version that counts up
# never takes a key that fit over the limit.
SYNC_VERSION_WIDEST = 2**63 - 1

# The version the gateway is told a new key is created at.
NEW_KEY_SYNC_VERSION = 1

# The version provision_key disables a key the gateway created at when its row
# cannot be stored: the change after the create, which the gateway applies
# over it.
ORPHAN_KEY_SYNC_VERSION = NEW_KEY_SYNC_VERSION + 1

# Seconds one key notice waits for the gateway.
GATEWAY_KEY_NOTICE_TIMEOUT = 3.0

# The disable of an orphan key (see _disable_orphan_gateway_key) that fails is
# retried in the background by the Temporal drop-in runner: up to
# KEY_NOTICE_MAX_RETRIES more times, the first KEY_NOTICE_RETRY_DELAY seconds
# after the failure and each one after twice as long after the one before.
# An orphan key has no row, so the notice sweeper cannot send it.
KEY_NOTICE_MAX_RETRIES = 6
KEY_NOTICE_RETRY_DELAY = 5

# The fields an update notice carries: the gateway's UpdateKeyRequest. Every
# gateway, old and new, refuses a body field outside these, so key_hash,
# key_prefix and expires_at reach a replica only with a key walk row.
UPDATE_NOTICE_FIELDS = ("name", "owner", "models", "providers", "metadata")

# What came of one key notice: NOTICE_ACKED for a 2xx, else the status it is
# logged with: the HTTP status code, KEY_NOT_FOUND, NO_ANSWER when no answer
# came at all, or NOTICE_ERROR when the notice could not be built or its
# answer read.
NOTICE_ACKED = "acked"
KEY_NOT_FOUND = "key_not_found"
NO_ANSWER = "transport"
NOTICE_ERROR = "error"

# The notice sweeper (sweep_gateway_key_notices). One run reads the keys the
# gateway has not confirmed in pages of NOTICE_SWEEP_PAGE_SIZE rows, sends
# for NOTICE_SWEEP_BUDGET_SECONDS at most, and ends early when the gateway
# gives no answer, answers a 404 that is not a key's, or answers
# NOTICE_SWEEP_MAX_SERVER_ERRORS 5xx in a row. After such a run, runs wait
# NOTICE_SWEEP_BACKOFF_SECONDS, doubling with each run that ends the same way,
# up to NOTICE_SWEEP_BACKOFF_MAX_SECONDS; a run that does not end that way
# clears the wait.
NOTICE_SWEEP_PAGE_SIZE = 200
NOTICE_SWEEP_BUDGET_SECONDS = 90
NOTICE_SWEEP_MAX_SERVER_ERRORS = 5
NOTICE_SWEEP_BACKOFF_SECONDS = 30
NOTICE_SWEEP_BACKOFF_MAX_SECONDS = 300
# Cache keys of the sweeper's state: the primary key the last run ended at,
# where the next run starts, and the runs that ended early in a row.
NOTICE_SWEEP_CURSOR_KEY = "agentcc:gateway-key-notices:cursor"
NOTICE_SWEEP_FAILED_RUNS_KEY = "agentcc:gateway-key-notices:failed-runs"
NOTICE_SWEEP_STATE_SECONDS = 24 * 60 * 60
# A key the gateway has not confirmed for longer than this is logged as a
# warning by every run.
NOTICE_PENDING_WARNING_SECONDS = 300
# The most unconfirmed keys one run's summary names.
NOTICE_FAILED_KEYS_LOGGED = 20


class GatewayKeyIdCollision(Exception):
    """The gateway returned a key ID that already belongs to another key."""


class APIKeyRevoked(Exception):
    """The key was revoked or deleted before an update of it could be saved."""


class GatewayKeyNoticeFailed(Exception):
    """A retried orphan-key disable did not reach the gateway. Its text is
    fixed, so the runner's failure log carries neither the gateway's answer
    nor its address."""


def _live_keys(org: "Organization | None" = None) -> QuerySet[AgentccAPIKey]:
    """Active, not deleted and not expired; the org's only, when given."""
    qs = AgentccAPIKey.no_workspace_objects.filter(
        status=AgentccAPIKey.ACTIVE,
        deleted=False,
    ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
    if org:
        qs = qs.filter(organization=org)
    return qs


def gateway_loadable_keys(
    org: "Organization | None" = None,
) -> QuerySet[AgentccAPIKey]:
    """The keys the gateway should hold: live ones with a stored hash, since
    the gateway loads keys by hash. The gateway's startup pull and Sync's push
    both send exactly these, less any key over the per-key size limit
    (``gateway_key_payloads``), so a key Sync pushes is one the next pull
    keeps. Expired keys are left out even for gateways that predate expiry
    enforcement."""
    return _live_keys(org).exclude(key_hash="")


BULK_KEY_VALUE_FIELDS = (
    "id",
    "gateway_key_id",
    "name",
    "owner",
    "key_hash",
    "key_prefix",
    "allowed_models",
    "allowed_providers",
    "metadata",
    "expires_at",
    "organization_id",
    "sync_version",
)


class BulkKeyRow:
    """Lightweight attribute view over projected bulk-export values."""

    __slots__ = BULK_KEY_VALUE_FIELDS

    def __init__(self, **fields):
        for field_name in BULK_KEY_VALUE_FIELDS:
            setattr(self, field_name, fields[field_name])


def has_live_hashless_keys(org: "Organization | None" = None) -> bool:
    """Whether a live key has no stored hash. Such a key is left out of
    gateway_loadable_keys, so a list of those is not every key the control
    plane holds while one exists."""
    return _live_keys(org).filter(key_hash="").order_by().exists()


def gateway_key_payload(key):
    """A stored key as the gateway loads it by hash (its ``SyncedKey``), with
    its ``sync_version``.

    Startup sync pulls these from the bulk endpoint and Sync pushes them
    (without the version; see GatewayClient.import_keys); the raw key never
    leaves Django. An update notice sends five of these fields (see
    _send_key_notice).
    """
    # A stored org_id or reserved name never reaches the gateway: org_id is
    # always the key's own organization. The platform's speech marker is the
    # one reserved entry sent, and only when the stored value is the
    # platform's own for this key.
    metadata = _stringify_metadata(
        platform_key_metadata(
            key.metadata or {},
            key.organization_id,
            speech_relay=platform_speech_relay(key.metadata, key.gateway_key_id),
        )
    )
    return {
        "id": key.gateway_key_id,
        "name": key.name,
        "owner": key.owner,
        "key_hash": key.key_hash,
        "key_prefix": key.key_prefix,
        "models": key.allowed_models or [],
        "providers": key.allowed_providers or [],
        "metadata": metadata,
        "expires_at": key.expires_at.isoformat() if key.expires_at else None,
        "sync_version": key.sync_version,
    }


def _rendered_size(payload):
    """Bytes ``payload`` takes as the bulk endpoint's renderer writes it, or
    ``None`` when it cannot be written as JSON."""
    try:
        return len(JSONRenderer().render(payload))
    except (TypeError, ValueError):
        return None


def gateway_key_payload_size(key):
    """Bytes ``key``'s payload takes in the gateway's key sync at its widest,
    with the largest sync_version a key can reach, or ``None`` when it cannot
    be sent at all."""
    payload = gateway_key_payload(key)
    payload["sync_version"] = SYNC_VERSION_WIDEST
    return _rendered_size(payload)


def gateway_key_payloads(keys):
    """``gateway_key_payload`` of each of ``keys`` the gateway can load.

    A key over ``GATEWAY_KEY_MAX_BYTES``, or one that cannot be written as
    JSON, is left out and logged by its gateway ID only; the gateway would
    leave it out too. The bulk endpoint and Sync's push both send these, so
    a key one of them leaves out, the other leaves out as well.
    """
    payloads = []
    for key in keys:
        payload = gateway_key_payload(key)
        size = _rendered_size(payload)
        if size is None or size > GATEWAY_KEY_MAX_BYTES:
            logger.warning(
                "gateway_key_over_size_limit",
                gateway_key_id=key.gateway_key_id,
                size=size,
                limit=GATEWAY_KEY_MAX_BYTES,
            )
            continue
        payloads.append(payload)
    return payloads


def _is_same_key(local_key, key_hash="", key_prefix=""):
    """Whether a stored row is the key the gateway describes under its ID.

    Gateways before random key IDs reissued IDs after a restart, so a shared
    ID alone does not make two keys the same. The hash settles it when both
    sides have one; otherwise the display prefix, a weak but free signal.
    """
    if local_key.key_hash and key_hash:
        return local_key.key_hash == key_hash
    if local_key.key_prefix and key_prefix:
        return local_key.key_prefix == key_prefix
    return True


def provision_key(
    name,
    owner="",
    user=None,
    project=None,
    models=None,
    providers=None,
    metadata=None,
    organization=None,
):
    """
    Create an API key on the Go gateway and store the reference locally.
    Returns (AgentccAPIKey, raw_key_string).

    The gateway mints the key, its ID and its raw value, so the create comes
    first, at NEW_KEY_SYNC_VERSION. A new row is stored as confirmed at that
    version; the database sets the row's version (above any earlier row with
    the same gateway ID), and a row stored above it stays for the notice
    sweeper to send. A row that already existed (a Sync that raced this
    create stored it without a hash) is completed, which raises its version
    and leaves it for the sweeper. If no row can be stored, the gateway is
    told to disable the key (see _disable_orphan_gateway_key).
    """
    org = organization or (user.organization if user else None)

    gw_metadata = platform_key_metadata(metadata, org.id if org else None)

    client = get_gateway_client()
    result = client.create_key(
        name=name,
        owner=owner,
        models=models,
        providers=providers,
        metadata=gw_metadata,
        sync_version=NEW_KEY_SYNC_VERSION,
    )

    raw_key = result.get("key", "")

    try:
        computed_hash = hashlib.sha256(raw_key.encode()).hexdigest() if raw_key else ""

        # Never store a new key over another key's row. A row for this same key
        # can exist: a Sync that raced this create stores it without a hash.
        for existing in AgentccAPIKey.no_workspace_objects.using("default").filter(
            gateway_key_id=result["id"]
        ):
            if not _is_same_key(
                existing,
                key_hash=computed_hash,
                key_prefix=result.get("key_prefix", ""),
            ):
                raise GatewayKeyIdCollision(
                    f"The gateway issued key id {result['id']!r}, which already "
                    "belongs to another API key; the new key was discarded. "
                    "Upgrade the gateway so it issues unique key ids, then try again."
                )

        stored = {
            "project": project,
            "user": user,
            "organization": org,
            "workspace": None,
            "key_prefix": result.get("key_prefix", ""),
            "key_hash": computed_hash,
            "name": name,
            "owner": owner,
            "status": AgentccAPIKey.ACTIVE,
            "allowed_models": result.get("models") or [],
            "allowed_providers": result.get("providers") or [],
            "metadata": gw_metadata,
            "deleted": False,
        }
        live_rows = AgentccAPIKey.no_workspace_objects.using("default")
        api_key, created = live_rows.update_or_create(
            gateway_key_id=result["id"],
            defaults=stored,
            create_defaults={
                **stored,
                "gateway_notified_version": NEW_KEY_SYNC_VERSION,
            },
        )
    except Exception:
        # Compensate: disable the orphan key on the Go gateway. The store's
        # error is raised either way.
        _disable_orphan_gateway_key(client, result["id"])
        raise

    return api_key, raw_key


def _disable_orphan_gateway_key(client, gateway_key_id):
    """Disable ``gateway_key_id`` on the gateway, a key it created whose row
    could not be stored, at ORPHAN_KEY_SYNC_VERSION. A first attempt that
    fails is handed to retry_orphan_gateway_key_disable. Logged by key ID
    only; it never raises, as the caller raises the store's error."""
    try:
        client.revoke_key(
            gateway_key_id,
            sync_version=ORPHAN_KEY_SYNC_VERSION,
            timeout=GATEWAY_KEY_NOTICE_TIMEOUT,
        )
    except Exception:  # noqa: BLE001 - retried below; the store's error is raised
        logger.warning("gateway_orphan_key_disable_failed", key_id=gateway_key_id)
        try:
            retry_orphan_gateway_key_disable.apply_async(
                args=[gateway_key_id],
                dispatch_timeout_seconds=5,
            )
        except Exception:  # noqa: BLE001 - no retry can start; logged by key ID
            logger.error("gateway_orphan_key_disable_abandoned", key_id=gateway_key_id)


@temporal_activity(
    max_retries=KEY_NOTICE_MAX_RETRIES,
    retry_delay=KEY_NOTICE_RETRY_DELAY,
    time_limit=60,
    queue="default",
)
def retry_orphan_gateway_key_disable(gateway_key_id):
    """Disable ``gateway_key_id`` on the gateway again, at
    ORPHAN_KEY_SYNC_VERSION: a key the gateway created whose row could not be
    stored (see _disable_orphan_gateway_key).

    Returns "delivered" once the gateway took it. A failure is raised as
    GatewayKeyNoticeFailed, so the runner retries it on its bounded backoff;
    the last attempt's failure is logged by key ID only.
    """
    try:
        get_gateway_client().revoke_key(
            gateway_key_id,
            sync_version=ORPHAN_KEY_SYNC_VERSION,
            timeout=GATEWAY_KEY_NOTICE_TIMEOUT,
        )
    except Exception:  # noqa: BLE001 - raised again as fixed text for the retry
        if _last_attempt():
            logger.error("gateway_orphan_key_disable_abandoned", key_id=gateway_key_id)
        raise GatewayKeyNoticeFailed("gateway key notice not delivered") from None
    logger.info("gateway_orphan_key_disabled", key_id=gateway_key_id)
    return "delivered"


def _last_attempt():
    """Whether this run of the orphan disable is its last: the runner makes
    KEY_NOTICE_MAX_RETRIES + 1 attempts in all. True outside an activity,
    where nothing retries the call."""
    from temporalio import activity

    if not activity.in_activity():
        return True
    return activity.info().attempt > KEY_NOTICE_MAX_RETRIES


def update_key(api_key, **kwargs):
    """
    Save a change to an API key, then tell the gateway once it has committed.
    Accepted kwargs: name, owner, allowed_models, allowed_providers, metadata.

    One transaction on the writer re-reads the key's row locked and refuses
    the change (APIKeyRevoked) once the key is revoked or deleted, so an
    update never lands after a revoke. The database raises the key's
    sync_version with the change, and the new version is read back in the
    same transaction.

    Once the change has committed, the gateway is sent the key as saved at
    that version (see _notify_after_commit). A notice the gateway does not
    confirm leaves the change saved and the key for the notice sweeper.

    Returns (api_key, gateway_pending): ``api_key`` with the saved values, and
    whether the gateway has yet to confirm the change.
    """
    client = get_gateway_client()
    update_fields = ["updated_at"]
    with transaction.atomic(using="default"):
        # Named: a key read from a replica can be older than its row. The
        # base manager sees a deleted row, so a delete is refused, not missed.
        locked = (
            AgentccAPIKey._base_manager.using("default")
            .select_for_update()
            .get(pk=api_key.pk)
        )
        if locked.deleted or locked.status == AgentccAPIKey.REVOKED:
            raise APIKeyRevoked("Cannot update a revoked key")
        if "metadata" in kwargs:
            # A stored org_id or reserved name is never kept: the row keeps
            # the key's own org_id. A platform speech marker already on the
            # key stays; the caller cannot add or drop it.
            marked = platform_speech_relay(locked.metadata, locked.gateway_key_id)
            kwargs["metadata"] = platform_key_metadata(
                kwargs["metadata"], locked.organization_id
            )
            if marked:
                kwargs["metadata"][PLATFORM_SPEECH_RELAY] = locked.metadata[
                    PLATFORM_SPEECH_RELAY
                ]
        for name in (
            "name",
            "owner",
            "allowed_models",
            "allowed_providers",
            "metadata",
        ):
            if name in kwargs:
                setattr(locked, name, kwargs[name])
                update_fields.append(name)
        locked.save(update_fields=update_fields)
        locked.refresh_from_db(
            using="default", fields=["sync_version", "gateway_notified_version"]
        )
        outcome = _notify_after_commit(client, locked)

    for name in [*update_fields, "sync_version", "gateway_notified_version"]:
        setattr(api_key, name, getattr(locked, name))
    return api_key, outcome["sent"] is not True


def revoke_key(api_key):
    """
    Mark an API key revoked, then tell the gateway once that has committed.

    The key is always marked REVOKED here, whatever the gateway answers, and
    the database raises its sync_version in the same UPDATE, so the gateway
    keeps the key disabled against any key row read before it. If the gateway
    does not confirm the notice (it is unreachable, say), the notice sweeper
    sends it until it does, and ``gateway_failed`` is True so the caller can
    surface a warning.

    Returns (AgentccAPIKey, gateway_failed: bool).
    """
    client = get_gateway_client()
    with transaction.atomic(using="default"):
        live_rows = AgentccAPIKey.no_workspace_objects.using("default")
        rows = live_rows.filter(pk=api_key.pk)
        rows.update(status=AgentccAPIKey.REVOKED, updated_at=timezone.now())
        saved = rows.get()
        outcome = _notify_after_commit(client, saved)

    for name in ("status", "sync_version", "gateway_notified_version", "updated_at"):
        setattr(api_key, name, getattr(saved, name))
    return api_key, outcome["sent"] is not True


def _send_key_notice(client, key):
    """Tell the gateway of ``key`` as read, at its sync_version: a disable
    when the key is revoked, expired or deleted, else an update carrying
    exactly UPDATE_NOTICE_FIELDS, which replace the gateway's copy of them.
    Raises on failure."""
    if key.deleted or key.status != AgentccAPIKey.ACTIVE:
        client.revoke_key(
            key.gateway_key_id,
            sync_version=key.sync_version,
            timeout=GATEWAY_KEY_NOTICE_TIMEOUT,
        )
        return
    served = gateway_key_payload(key)
    client.update_key(
        key.gateway_key_id,
        timeout=GATEWAY_KEY_NOTICE_TIMEOUT,
        sync_version=key.sync_version,
        **{name: served[name] for name in UPDATE_NOTICE_FIELDS},
    )


def _notice_outcome(client, key):
    """Send ``key``'s notice (_send_key_notice) and return what came of it:
    NOTICE_ACKED for a 2xx, else the HTTP status code, KEY_NOT_FOUND for a
    404 the answering replica gives for a key it does not have, NO_ANSWER
    when no answer came, or NOTICE_ERROR when the notice could not be built
    or its answer read. Never raises, and never reads the error's text,
    which carries the gateway's answer and address."""
    try:
        _send_key_notice(client, key)
    except GatewayClientError as error:
        if error.status_code is None:
            return NO_ANSWER
        if error.status_code == 404 and error.error_code == KEY_NOT_FOUND:
            return KEY_NOT_FOUND
        return error.status_code
    except httpx.HTTPError:
        return NO_ANSWER
    except Exception:  # noqa: BLE001 - this key's notice only; the run goes on
        return NOTICE_ERROR
    return NOTICE_ACKED


def _ack(pk, version):
    """Record that the gateway confirmed row ``pk`` at ``version``. Only ever
    raises the confirmed version, and the database keeps it at or below the
    row's sync_version, so a late or repeated confirmation changes nothing."""
    rows = AgentccAPIKey._base_manager.using("default")
    rows.filter(pk=pk, gateway_notified_version__lt=version).update(
        gateway_notified_version=version
    )


def _notify_after_commit(client, key):
    """Send ``key``'s notice once the transaction on "default" that saved it
    commits, and record the gateway's confirmation of it. Returns the
    outcome: a dict whose "sent" is True once the gateway answered 2xx,
    False once it did not, and None while the commit is still to come.

    Any other answer, a 404 included, or none at all, is logged by the key's
    gateway ID, version and status only, and leaves the key for the notice
    sweeper. It never raises: the change has committed by then.
    """
    outcome: dict[str, bool | None] = {"sent": None}
    pk, gateway_key_id, version = key.pk, key.gateway_key_id, key.sync_version

    def send():
        status = _notice_outcome(client, key)
        if status != NOTICE_ACKED:
            outcome["sent"] = False
            logger.warning(
                "gateway_key_notice_failed",
                key_id=gateway_key_id,
                sync_version=version,
                status=status,
            )
            return
        outcome["sent"] = True
        try:
            _ack(pk, version)
        except Exception:  # noqa: BLE001 - the sweeper sends it again and records it
            logger.warning(
                "gateway_key_notice_ack_failed",
                key_id=gateway_key_id,
                sync_version=version,
            )

    transaction.on_commit(send, using="default")
    return outcome


def _unconfirmed_keys():
    """Rows the gateway has yet to confirm, on the writer, with no manager
    filter: deleted rows and every workspace included."""
    return AgentccAPIKey._base_manager.using("default").filter(
        sync_version__gt=F("gateway_notified_version")
    )


def _unconfirmed_from(after):
    """(pk, gateway_key_id) of each unconfirmed row in primary-key order,
    starting after ``after`` and then from the start up to it, read a page of
    NOTICE_SWEEP_PAGE_SIZE rows at a time."""
    legs: list[tuple[Any, Any]] = (
        [(None, None)] if after is None else [(after, None), (None, after)]
    )
    for low, high in legs:
        while True:
            rows = _unconfirmed_keys()
            if low is not None:
                rows = rows.filter(pk__gt=low)
            if high is not None:
                rows = rows.filter(pk__lte=high)
            rows = rows.order_by("pk").values_list("pk", "gateway_key_id")
            page = list(rows[:NOTICE_SWEEP_PAGE_SIZE])
            yield from page
            if len(page) < NOTICE_SWEEP_PAGE_SIZE:
                break
            low = page[-1][0]


def _authoritative_row(rows):
    """The row a gateway key ID's notice is built from: its live (not
    deleted) row when it has one, else its row with the highest version. A
    deleted row never speaks for a key that has a live row."""
    live = [row for row in rows if not row.deleted]
    return max(live or rows, key=lambda row: row.sync_version)


@dataclass
class _SweepRun:
    """What one sweeper run did, for its summary log."""

    sent: int = 0
    acked: int = 0
    failed: int = 0
    not_found: int = 0
    failed_keys: list = field(default_factory=list)
    server_errors_in_a_row: int = 0
    ended_early: bool = False

    def note(self, key, status):
        """Note ``key``'s notice as unconfirmed with ``status``; the run's
        first such key is logged on its own."""
        if not self.failed_keys:
            logger.warning(
                "gateway_key_notice_failed",
                key_id=key.gateway_key_id,
                sync_version=key.sync_version,
                status=status,
            )
        if len(self.failed_keys) < NOTICE_FAILED_KEYS_LOGGED:
            self.failed_keys.append([key.gateway_key_id, key.sync_version, status])


def _sweep_key(client, gateway_key_id, run):
    """Send the notice of one gateway key ID, built from its authoritative
    row as read now, and on a 2xx confirm every row of that ID at the
    version read. Returns False when the run is to end here."""
    every_row = AgentccAPIKey._base_manager.using("default")
    rows = list(every_row.filter(gateway_key_id=gateway_key_id))
    if not rows:
        return True
    key = _authoritative_row(rows)
    status = _notice_outcome(client, key)
    run.sent += 1
    if status == NOTICE_ACKED:
        for row in rows:
            if row.sync_version > row.gateway_notified_version:
                _ack(row.pk, row.sync_version)
        run.acked += 1
        run.server_errors_in_a_row = 0
        return True
    run.note(key, status)
    if status == KEY_NOT_FOUND:
        # The replica that answered lacks the key; one that has it may still
        # lack the change. Sent again next run, and the gateway did answer,
        # so the run goes on.
        run.not_found += 1
        run.server_errors_in_a_row = 0
        return True
    run.failed += 1
    if status == NO_ANSWER:
        run.ended_early = True
        return False
    if status == NOTICE_ERROR:
        # This key's notice alone: the next key is tried.
        return True
    if status >= 500:
        run.server_errors_in_a_row += 1
        if run.server_errors_in_a_row >= NOTICE_SWEEP_MAX_SERVER_ERRORS:
            run.ended_early = True
            return False
        return True
    run.server_errors_in_a_row = 0
    if status == 404 or status < 400:
        # Not the gateway's key route: every notice would fail the same way.
        run.ended_early = True
        return False
    return True


def _read_state(cache_key):
    """The sweeper state under ``cache_key``, or None when there is none or
    the cache cannot be read: delivery goes on without it."""
    try:
        return cache.get(cache_key)
    except Exception:  # noqa: BLE001 - an unreadable cache never delays a run
        logger.warning("gateway_key_notice_state_unreadable", state=cache_key)
        return None


def _read_cursor():
    """The primary key the last run ended at, or None to start from the
    first unconfirmed row."""
    cursor = _read_state(NOTICE_SWEEP_CURSOR_KEY)
    if cursor is None:
        return None
    try:
        return uuid.UUID(str(cursor))
    except ValueError:
        return None


def _write_state(cache_key, value):
    """Store (or, for None, drop) the sweeper state under ``cache_key``."""
    try:
        if value is None:
            cache.delete(cache_key)
        else:
            cache.set(cache_key, value, NOTICE_SWEEP_STATE_SECONDS)
    except Exception:  # noqa: BLE001 - the state only paces runs; a run still sends
        logger.warning("gateway_key_notice_state_unwritable", state=cache_key)


def _failed_run_count(failed_runs):
    """The runs in a row that ended early, from ``failed_runs``
    ({"count", "at"}); 0 when there is no such state or it is unreadable."""
    try:
        return max(0, int(failed_runs["count"]))
    except (KeyError, TypeError, ValueError):
        return 0


def _backoff_seconds_left(failed_runs, now):
    """Seconds runs still wait after ``failed_runs`` ({"count", "at"}): 30 s
    after the last such run, doubling per run, at most 300 s. 0 when runs
    may send now, or when the state is unreadable."""
    count = _failed_run_count(failed_runs)
    if count < 1:
        return 0
    try:
        at = float(failed_runs["at"])
    except (KeyError, TypeError, ValueError):
        return 0
    wait = min(
        NOTICE_SWEEP_BACKOFF_SECONDS * 2 ** min(count - 1, 16),
        NOTICE_SWEEP_BACKOFF_MAX_SECONDS,
    )
    return max(0.0, at + wait - now)


def _log_unconfirmed():
    """Log how many rows the gateway has yet to confirm and how long the
    oldest has waited, as a warning past NOTICE_PENDING_WARNING_SECONDS."""
    pending = _unconfirmed_keys().aggregate(count=Count("pk"), oldest=Min("updated_at"))
    oldest = pending["oldest"]
    age = int((timezone.now() - oldest).total_seconds()) if oldest else 0
    log = logger.warning if age > NOTICE_PENDING_WARNING_SECONDS else logger.info
    log(
        "gateway_key_notices_pending",
        count=pending["count"],
        oldest_age_seconds=age,
    )


def _sweep(client):
    """One sweeper run; see sweep_gateway_key_notices."""
    failed_runs = _read_state(NOTICE_SWEEP_FAILED_RUNS_KEY)
    wait = _backoff_seconds_left(failed_runs, time.time())
    if wait > 0:
        logger.info("gateway_key_notice_sweep_deferred", retry_in_seconds=int(wait) + 1)
        _log_unconfirmed()
        return {"deferred": True}

    run = _SweepRun()
    deadline = time.monotonic() + NOTICE_SWEEP_BUDGET_SECONDS
    left_off = None
    sent_ids = set()
    for pk, gateway_key_id in _unconfirmed_from(_read_cursor()):
        if gateway_key_id in sent_ids:
            continue
        if time.monotonic() >= deadline:
            break
        sent_ids.add(gateway_key_id)
        left_off = pk
        if not _sweep_key(client, gateway_key_id, run):
            break

    if left_off is not None:
        # The next run starts after the last key tried, so a key that always
        # fails is tried last, not first.
        _write_state(NOTICE_SWEEP_CURSOR_KEY, str(left_off))
    if run.ended_early:
        _write_state(
            NOTICE_SWEEP_FAILED_RUNS_KEY,
            {"count": _failed_run_count(failed_runs) + 1, "at": time.time()},
        )
    elif failed_runs is not None:
        _write_state(NOTICE_SWEEP_FAILED_RUNS_KEY, None)

    summary = {
        "sent": run.sent,
        "acked": run.acked,
        "failed": run.failed,
        "not_found": run.not_found,
        "failed_keys": run.failed_keys,
    }
    logger.info("gateway_key_notice_sweep_result", **summary)
    _log_unconfirmed()
    return summary


@temporal_activity(max_retries=0, time_limit=120, queue="default")
def sweep_gateway_key_notices():
    """Send the gateway every key change it has not confirmed, and record
    each confirmation. Runs on a Temporal schedule
    (tfc/temporal/schedules/agentcc.py), one run at a time.

    A row is unconfirmed while its sync_version is above its
    gateway_notified_version; deleted rows are included. Each gateway key ID
    with an unconfirmed row gets one notice per run, built from its
    authoritative row as read now (see _authoritative_row): its current
    state at its current version, never an older one. Only a 2xx confirms
    it, and then every row of that ID read is confirmed at its version. A
    404 for a key the answering replica lacks confirms nothing; the notice
    goes again next run. No key is ever given up on: a row leaves the
    unconfirmed set only when it is confirmed.

    Runs start where the last one left off, so no key is always tried first.
    See NOTICE_SWEEP_* for when a run ends early and how later runs wait.
    Everything is logged by key ID, version and status only.
    """
    return _sweep(get_gateway_client())


def sync_keys(org=None):
    """
    Bidirectional sync between Go gateway and Django DB.
    - Keys on gateway but not in Django → create local record
    - Keys in Django but not on gateway → push them to the gateway (by hash)
    - Keys disabled in Django but active on gateway → leave the disable to
      the notice sweeper, at a version above any the gateway has
    Django is the source of truth; the gateway is ephemeral.

    Every row of each gateway key ID is read, deleted ones included, and a
    key whose rows in Django are all revoked or deleted is never created
    again or made active. Sync sends the gateway no notices of its own.

    Only syncs keys belonging to the given org (matched via metadata.org_id).
    Returns how many of the org's keys the gateway holds afterwards.
    """
    client = get_gateway_client()
    result = client.list_keys()
    gateway_keys = result.get("data", [])

    org_id_str = str(org.id) if org else None
    gateway_key_ids = set()
    org_key_count = 0

    # Pre-filter to org keys and collect their IDs
    org_gateway_keys = []
    for gk in gateway_keys:
        gateway_key_id = gk.get("id", "")
        if not gateway_key_id:
            continue
        gw_metadata = gk.get("metadata") or {}
        gw_org_id = gw_metadata.get("org_id", "")
        if org_id_str and gw_org_id != org_id_str:
            continue
        org_gateway_keys.append(gk)

    # Every row of each ID in one query, deleted ones included: the base
    # manager on the writer, with no workspace or delete filter.
    all_gw_ids = [gk["id"] for gk in org_gateway_keys if gk.get("id")]
    rows_by_id: dict[str, list[AgentccAPIKey]] = {}
    for row in AgentccAPIKey._base_manager.using("default").filter(
        gateway_key_id__in=all_gw_ids,
    ):
        rows_by_id.setdefault(row.gateway_key_id, []).append(row)

    for gk in org_gateway_keys:
        gateway_key_id = gk.get("id", "")
        gateway_key_ids.add(gateway_key_id)
        org_key_count += 1

        rows = rows_by_id.get(gateway_key_id, [])
        gw_status = gk.get("status", "active")
        live = [row for row in rows if not row.deleted]
        local_key = next(
            (row for row in live if row.status == AgentccAPIKey.ACTIVE), None
        )

        if rows and local_key is None:
            # Every row Django has of this key is revoked or deleted: that
            # wins.
            if gw_status != "revoked":
                _keep_gateway_key_disabled(rows)
            continue

        if local_key and not _is_same_key(
            local_key, key_prefix=gk.get("key_prefix", "")
        ):
            # An ID reissued by an older gateway: the gateway key is a different
            # key, and the stored one is lost from the gateway under this ID.
            logger.warning(
                "sync_keys_id_collision",
                gateway_key_id=gateway_key_id,
                hint="revoke the stored key and create a new one",
            )
            continue

        if local_key:
            update_fields = []
            # Django is source of truth. Only sync Go→Django if the
            # gateway revoked a key that Django still considers active
            # (gateway-initiated revoke).
            if gw_status == "revoked":
                local_key.status = AgentccAPIKey.REVOKED
                update_fields.append("status")
            if org and local_key.organization_id != org.id:
                local_key.organization = org
                update_fields.append("organization")
            if update_fields:
                # The database raises the key's version with the change, and
                # the notice sweeper sends it.
                update_fields.append("updated_at")
                local_key.save(update_fields=update_fields)
        else:
            gw_org = org
            gk_org_id = (gk.get("metadata") or {}).get("org_id", "")
            if not gw_org and gk_org_id:
                from accounts.models import Organization

                gw_org = Organization.objects.filter(id=gk_org_id).first()

            if not gw_org:
                logger.warning(
                    "sync_keys_skip_no_org",
                    gateway_key_id=gateway_key_id,
                )
                continue  # Skip — can't create without org

            # No row of any kind has this ID. The database sets the new
            # row's version, and the row stays unconfirmed, so the notice
            # sweeper sends it once.
            AgentccAPIKey.no_workspace_objects.using("default").update_or_create(
                gateway_key_id=gateway_key_id,
                defaults={
                    "organization": gw_org,
                    "key_prefix": gk.get("key_prefix", ""),
                    "name": gk.get("name", ""),
                    "owner": gk.get("owner", ""),
                    "status": (
                        AgentccAPIKey.ACTIVE
                        if gk.get("status") != "revoked"
                        else AgentccAPIKey.REVOKED
                    ),
                    "allowed_models": gk.get("models") or [],
                    "allowed_providers": gk.get("providers") or [],
                    "metadata": gk.get("metadata") or {},
                    "deleted": False,
                },
            )

    return org_key_count + _restore_missing_keys(client, org, gateway_key_ids)


def _keep_gateway_key_disabled(rows):
    """The gateway reports active a key whose rows are all revoked or
    deleted. No row is created, restored or changed; instead the key's
    authoritative row (see _authoritative_row), once the gateway has
    confirmed it, is raised to a new version, above every version of the
    key, so the notice sweeper sends its disable above any version the
    gateway has. A row still unconfirmed is left alone: the sweeper already
    sends its disable."""
    row = _authoritative_row(rows)
    if row.deleted:
        logger.info("sync_keys_skip_deleted", key_id=row.gateway_key_id)
    confirmed = AgentccAPIKey._base_manager.using("default").filter(
        pk=row.pk, gateway_notified_version__gte=F("sync_version")
    )
    confirmed.update(sync_version=F("sync_version") + 1, updated_at=timezone.now())


def _restore_missing_keys(client, org, gateway_key_ids):
    """Push the keys the gateway should hold but lacks (e.g. after a restart
    without startup sync) and return how many it loaded."""
    payload = gateway_key_payloads(
        gateway_loadable_keys(org).exclude(gateway_key_id__in=gateway_key_ids)
    )
    unrecoverable = (
        _live_keys(org)
        .filter(key_hash="")
        .exclude(gateway_key_id__in=gateway_key_ids)
        .count()
    )

    if unrecoverable:
        logger.warning(
            "sync_keys_unrecoverable",
            count=unrecoverable,
            hint="no key hash is stored for these keys; revoke them and create new ones",
        )
    if not payload:
        return 0

    try:
        loaded = client.import_keys(payload).get("loaded", 0)
    except GatewayClientError as e:
        # A gateway older than POST /-/keys/sync cannot take keys back. Sync
        # still did the rest, so report what it could not restore.
        if e.status_code not in (404, 405):
            raise
        logger.warning(
            "sync_keys_missing_from_gateway",
            missing=len(payload),
            hint="this gateway cannot import keys: upgrade it, or restart it to trigger startup sync",
        )
        return 0
    logger.info("sync_keys_restored", pushed=len(payload), loaded=loaded)
    return loaded
