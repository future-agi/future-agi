import hashlib
from typing import TYPE_CHECKING, Any

import structlog
from django.core.cache import cache
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from agentcc.models import AgentccAPIKey
from agentcc.services.gateway_client import (
    GatewayClientError,
    _stringify_metadata,
    get_gateway_client,
)
from agentcc.services.key_metadata import (
    PLATFORM_ALLOWED_IPS,
    PLATFORM_SPEECH_RELAY,
    key_allowed_ips,
    platform_key_metadata,
    platform_speech_relay,
)
from agentcc.validators import RESERVED_KEY_METADATA

if TYPE_CHECKING:
    from accounts.models import Organization

logger = structlog.get_logger(__name__)

# Bounded retry count for compensating gateway disables in provision_key.
COMPENSATING_DISABLE_MAX_ATTEMPTS = 3

# Key-id-only tracking record for gateway keys whose compensating disable
# exhausted retries so no orphan key remains live unseen.
ORPHAN_GATEWAY_KEYS_CACHE_KEY = "agentcc:orphan_gateway_key_ids"
ORPHAN_GATEWAY_KEYS_CACHE_TIMEOUT = None


class GatewayKeyIdCollision(Exception):
    """The gateway returned a key ID that already belongs to another key."""


def pending_orphan_gateway_key_ids() -> list[str]:
    """Return tracked gateway key IDs whose compensating disable failed."""
    try:
        stored: object = cache.get(ORPHAN_GATEWAY_KEYS_CACHE_KEY)
    except Exception:  # noqa: BLE001 - cache backend failure
        logger.warning("orphan_gateway_key_tracking_read_failed")
        return []
    if not isinstance(stored, list):
        return []
    return [item for item in stored if isinstance(item, str) and item]


def _record_orphan_gateway_key(gateway_key_id: str) -> None:
    """Persist only the gateway key ID in orphan-key tracking."""
    if not gateway_key_id:
        return
    try:
        existing = pending_orphan_gateway_key_ids()
        if gateway_key_id not in existing:
            updated = sorted({*existing, gateway_key_id})
            cache.set(
                ORPHAN_GATEWAY_KEYS_CACHE_KEY,
                updated,
                timeout=ORPHAN_GATEWAY_KEYS_CACHE_TIMEOUT,
            )
    except Exception:  # noqa: BLE001 - cache backend failure
        logger.warning(
            "orphan_gateway_key_tracking_write_failed",
            key_id=gateway_key_id,
        )


def _clear_orphan_gateway_key(gateway_key_id: str) -> None:
    """Remove a gateway key ID from orphan-key tracking once revoked."""
    if not gateway_key_id:
        return
    try:
        existing = pending_orphan_gateway_key_ids()
        if gateway_key_id not in existing:
            return
        updated = [key_id for key_id in existing if key_id != gateway_key_id]
        if updated:
            cache.set(
                ORPHAN_GATEWAY_KEYS_CACHE_KEY,
                updated,
                timeout=ORPHAN_GATEWAY_KEYS_CACHE_TIMEOUT,
            )
        else:
            cache.delete(ORPHAN_GATEWAY_KEYS_CACHE_KEY)
    except Exception:  # noqa: BLE001 - cache backend failure
        logger.warning(
            "orphan_gateway_key_tracking_clear_failed",
            key_id=gateway_key_id,
        )


def _compensating_disable_gateway_key(
    client: Any,
    gateway_key_id: str,
    *,
    max_attempts: int = COMPENSATING_DISABLE_MAX_ATTEMPTS,
) -> bool:
    """Retry disabling a newly minted gateway key after a local save failure.

    Returns True when the gateway disables the key (or reports 404). When all
    bounded attempts fail, logs only the key ID and records it in orphan-key
    tracking so no orphan key remains live unseen.
    """
    if not gateway_key_id:
        return False
    attempts = max(1, max_attempts)
    disabled = False
    for _ in range(attempts):
        try:
            client.revoke_key(gateway_key_id)
            disabled = True
            break
        except GatewayClientError as exc:
            if exc.status_code == 404:
                disabled = True
                break
        except Exception:  # noqa: BLE001 - keep primary error
            disabled = False
    if disabled:
        _clear_orphan_gateway_key(gateway_key_id)
        return True
    _record_orphan_gateway_key(gateway_key_id)
    logger.error(
        "provision_key_compensating_disable_failed",
        key_id=gateway_key_id,
    )
    return False


def notify_gateway_key_change(*, key_pk: Any, gateway_key_id: str) -> bool:
    """Notify the gateway of the committed state of an ``AgentccAPIKey`` row.

    Intended for ``transaction.on_commit`` callbacks (such as Django admin
    saves and deletes) so the gateway only observes committed changes.
    """
    if not gateway_key_id:
        return False

    key = AgentccAPIKey._base_manager.filter(pk=key_pk).first()
    client = get_gateway_client()

    if (
        key is None
        or key.deleted
        or key.status != AgentccAPIKey.ACTIVE
        or key.gateway_key_id != gateway_key_id
        or (key.expires_at is not None and key.expires_at <= timezone.now())
    ):
        try:
            client.revoke_key(gateway_key_id)
        except GatewayClientError as exc:
            if exc.status_code == 404:
                _clear_orphan_gateway_key(gateway_key_id)
                return True
            logger.warning("gateway_key_notify_failed", key_id=gateway_key_id)
            return False
        _clear_orphan_gateway_key(gateway_key_id)
        return True

    marked = platform_speech_relay(key.metadata, key.gateway_key_id)
    gw_metadata = platform_key_metadata(
        key.metadata or {},
        key.organization_id,
        speech_relay=marked,
    )
    try:
        client.update_key(
            key.gateway_key_id,
            name=key.name,
            owner=key.owner,
            models=key.allowed_models or [],
            providers=key.allowed_providers or [],
            metadata=gw_metadata,
        )
        return True
    except GatewayClientError as exc:
        if exc.status_code == 404 and key.key_hash:
            try:
                client.import_keys([gateway_key_payload(key)])
                return True
            except GatewayClientError:
                logger.warning("gateway_key_notify_failed", key_id=gateway_key_id)
                return False
        logger.warning("gateway_key_notify_failed", key_id=gateway_key_id)
        return False


def _live_keys(org: "Organization | None" = None) -> QuerySet[AgentccAPIKey]:
    """Active, not deleted, not expired and not in a deleted workspace; the
    org's only, when given."""
    qs = (
        AgentccAPIKey.no_workspace_objects.filter(
            status=AgentccAPIKey.ACTIVE,
            deleted=False,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .exclude(workspace__is_active=False)
    )
    if org:
        qs = qs.filter(organization=org)
    return qs


def gateway_loadable_keys(
    org: "Organization | None" = None,
) -> QuerySet[AgentccAPIKey]:
    """The keys the gateway should hold: live ones with a stored hash, since
    the gateway loads keys by hash. The gateway's startup pull and Sync's push
    both send exactly these, so a key Sync pushes is one the next pull keeps.
    Expired keys are left out even for gateways that predate expiry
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
    "metadata_enforcement",
    "expires_at",
    "organization_id",
    "user_id",
)


class BulkKeyRow:
    """Lightweight attribute view over projected bulk-export values."""

    __slots__ = BULK_KEY_VALUE_FIELDS

    def __init__(self, **fields):
        for field in BULK_KEY_VALUE_FIELDS:
            setattr(self, field, fields[field])


def has_live_hashless_keys(org: "Organization | None" = None) -> bool:
    """Whether a live key has no stored hash. Such a key is left out of
    gateway_loadable_keys, so a list of those is not every key the control
    plane holds while one exists."""
    return _live_keys(org).filter(key_hash="").order_by().exists()


def gateway_key_payload(key):
    """A stored key as the gateway loads it by hash (its ``SyncedKey``).

    Startup sync pulls these from the bulk endpoint and Sync pushes them; the
    raw key never leaves Django.
    """
    # A stored org_id, user_id or reserved name never reaches the gateway:
    # org_id is always the key's own organization and user_id the key's own
    # user, so a sync rebuilds the key with the person it was created for.
    # The platform's speech marker is the one reserved entry sent, and only
    # when the stored value is the platform's own for this key.
    metadata = _stringify_metadata(
        platform_key_metadata(
            key.metadata or {},
            key.organization_id,
            user_id=key.user_id,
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
        "allowed_ips": key_allowed_ips(key.metadata),
        "metadata": metadata,
        "metadata_enforcement": key.metadata_enforcement,
        "expires_at": key.expires_at.isoformat() if key.expires_at else None,
    }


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
    allowed_ips=None,
    metadata=None,
    organization=None,
    workspace=None,
    metadata_enforcement="off",
):
    """
    Create an API key on the Go gateway and store the reference locally.
    Returns (AgentccAPIKey, raw_key_string).
    """
    org = organization or (user.organization if user else None)

    if metadata_enforcement != "off" and org is not None:
        from agentcc.services.org_config_service import get_or_create_org_config

        get_or_create_org_config(org)
    gw_metadata = platform_key_metadata(metadata, org.id if org else None)

    # The gateway binds a key to the person it acts for when the key is
    # created, from user_id in its metadata. That is the user this key is
    # provisioned for, set here by the server; a user_id in the caller's
    # metadata is dropped with the other reserved names. The row keeps the
    # person in its user field, not in its metadata.
    client = get_gateway_client()
    result = client.create_key(
        name=name,
        owner=owner,
        models=models,
        providers=providers,
        allowed_ips=allowed_ips,
        metadata=platform_key_metadata(
            metadata, org.id if org else None, user_id=user.pk if user else None
        ),
        metadata_enforcement=metadata_enforcement,
    )

    raw_key = result.get("key", "")
    gateway_key_id = str(result.get("id") or "")

    try:
        computed_hash = hashlib.sha256(raw_key.encode()).hexdigest() if raw_key else ""

        # Never store a new key over another key's row. A row for this same key
        # can exist: a Sync that raced this create stores it without a hash.
        for existing in AgentccAPIKey.no_workspace_objects.filter(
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

        api_key, created = AgentccAPIKey.no_workspace_objects.update_or_create(
            gateway_key_id=result["id"],
            defaults={
                "project": project,
                "user": user,
                "organization": org,
                "workspace": workspace,
                "key_prefix": result.get("key_prefix", ""),
                "key_hash": computed_hash,
                "name": name,
                "owner": owner,
                "status": AgentccAPIKey.ACTIVE,
                "allowed_models": result.get("models") or [],
                "allowed_providers": result.get("providers") or [],
                "metadata": (
                    {**gw_metadata, PLATFORM_ALLOWED_IPS: list(allowed_ips)}
                    if allowed_ips
                    else gw_metadata
                ),
                "metadata_enforcement": metadata_enforcement,
                "deleted": False,
            },
        )
    except Exception:
        # Compensate: remove orphan key from Go gateway with bounded retries.
        _compensating_disable_gateway_key(client, gateway_key_id)
        raise

    return api_key, raw_key


def update_key(api_key, **kwargs):
    """
    Update an API key on the Go gateway and update the local record.
    Accepted kwargs: name, owner, models, providers, metadata.
    """
    existing_allowed_ips = key_allowed_ips(api_key.metadata)
    if "metadata" in kwargs:
        # The gateway merges metadata into the key, so every update re-sends
        # the key's own org_id and never a reserved name: the person a key
        # acts for is set once, at create, and an update never sends user_id,
        # so the gateway keeps the one it holds. A platform speech
        # marker already on the key stays; the caller cannot add or drop it.
        # The gateway is sent "true"; the row keeps the platform's own value.
        marked = platform_speech_relay(api_key.metadata, api_key.gateway_key_id)
        gw_metadata = platform_key_metadata(
            kwargs["metadata"], api_key.organization_id, speech_relay=marked
        )
        kwargs["metadata"] = platform_key_metadata(
            kwargs["metadata"], api_key.organization_id
        )
        if marked:
            kwargs["metadata"][PLATFORM_SPEECH_RELAY] = api_key.metadata[
                PLATFORM_SPEECH_RELAY
            ]
        if existing_allowed_ips and "allowed_ips" not in kwargs:
            kwargs["metadata"][PLATFORM_ALLOWED_IPS] = existing_allowed_ips
    if "allowed_ips" in kwargs:
        target_meta = dict(kwargs.get("metadata") or api_key.metadata or {})
        if kwargs["allowed_ips"]:
            target_meta[PLATFORM_ALLOWED_IPS] = list(kwargs["allowed_ips"])
        else:
            target_meta.pop(PLATFORM_ALLOWED_IPS, None)
        kwargs["metadata"] = target_meta
    client = get_gateway_client()
    gw_kwargs = {}
    field_map = {
        "name": "name",
        "owner": "owner",
        "allowed_models": "models",
        "allowed_providers": "providers",
        "allowed_ips": "allowed_ips",
        "metadata": "metadata",
        "metadata_enforcement": "metadata_enforcement",
    }
    for local_field, gw_field in field_map.items():
        if local_field in kwargs:
            gw_kwargs[gw_field] = kwargs[local_field]
    if "metadata" in kwargs:
        if "gw_metadata" in locals():
            gw_kwargs["metadata"] = gw_metadata
        else:
            gw_kwargs.pop("metadata", None)

    if kwargs.get("metadata_enforcement", "off") != "off" and api_key.organization_id:
        from agentcc.services.org_config_service import get_or_create_org_config

        get_or_create_org_config(api_key.organization)

    if gw_kwargs:
        client.update_key(api_key.gateway_key_id, **gw_kwargs)

    # Update local DB fields
    update_fields = ["updated_at"]
    for field in (
        "name",
        "owner",
        "allowed_models",
        "allowed_providers",
        "metadata",
        "metadata_enforcement",
    ):
        if field in kwargs:
            setattr(api_key, field, kwargs[field])
            update_fields.append(field)

    api_key.save(update_fields=update_fields)
    return api_key


def revoke_key(api_key):
    """
    Revoke an API key on the Go gateway and mark it locally as revoked.

    Django is always marked REVOKED (security-first). If the gateway is
    unreachable, ``gateway_failed`` is returned as True so the caller
    can surface a warning to the user.

    Returns (AgentccAPIKey, gateway_failed: bool).
    """
    gateway_failed = False
    try:
        client = get_gateway_client()
        client.revoke_key(api_key.gateway_key_id)
    except GatewayClientError:
        logger.warning(
            "gateway_unreachable_on_revoke",
            key_id=api_key.gateway_key_id,
        )
        gateway_failed = True
    else:
        _clear_orphan_gateway_key(api_key.gateway_key_id)

    api_key.status = AgentccAPIKey.REVOKED
    api_key.save(update_fields=["status", "updated_at"])
    return api_key, gateway_failed


def revoke_user_keys(user_id, organization_id):
    """Revoke all active gateway API keys owned by ``user_id`` in ``organization_id``.

    Marks keys locally as REVOKED immediately (security-first) and pushes each
    revocation to the Go gateway. Gateway errors are logged so member removal
    or deactivation never fails closed on a transient gateway outage.
    Returns ``(revoked_count, gateway_failures)``.
    """
    active_keys = list(
        AgentccAPIKey.no_workspace_objects.filter(
            user_id=user_id,
            organization_id=organization_id,
            status=AgentccAPIKey.ACTIVE,
            deleted=False,
        )
    )
    if not active_keys:
        return 0, 0

    from accounts.models.audit_log import AuditAction, AuditScope
    from tfc.utils.audit import log_audit

    revoked_count = 0
    gateway_failures = 0
    for api_key in active_keys:
        _, gateway_failed = revoke_key(api_key)
        revoked_count += 1
        if gateway_failed:
            gateway_failures += 1
        try:
            log_audit(
                organization=api_key.organization,
                action=AuditAction.GATEWAY_KEY_REVOKED,
                scope=AuditScope.ORGANIZATION,
                target_id=api_key.id,
                changes={"status": AgentccAPIKey.REVOKED},
                metadata={
                    "key_prefix": api_key.key_prefix,
                    "gateway_key_id": api_key.gateway_key_id,
                    "gateway_failed": gateway_failed,
                    "reason": "member_deactivated_or_removed",
                },
            )
        except Exception:  # noqa: BLE001 - audit failure must not undo revocation
            logger.warning(
                "gateway_key_revoke_audit_failed",
                key_id=api_key.gateway_key_id,
            )
    return revoked_count, gateway_failures


# The gateway replica that answered did not hold the key, and wrote a durable
# revocation by key id that every replica reads when it checks a credential
# (agentcc-gateway RevokeKey, TombstoneUnheldKeyID).
KEY_NOT_HELD_TOMBSTONED = "key_not_held_tombstoned"


def _revoke_for_retirement(client, api_key):
    """Revoke ``api_key`` on the gateway for a delete, and return whether the
    delete may go on. A 2xx and a 404 (the gateway does not hold the key) do, as
    always. A 503 whose code says the receiving replica did not hold the key and
    recorded its revocation for every replica does too, and is audited as not
    confirmed at the gateway. Any other gateway error is raised and the key is
    left as it was."""
    try:
        client.revoke_key(api_key.gateway_key_id)
    except GatewayClientError as e:
        if e.status_code == 404:
            return
        if e.status_code == 503 and e.error_code == KEY_NOT_HELD_TOMBSTONED:
            _audit_unconfirmed_retirement(api_key, e)
            return
        raise


def _audit_unconfirmed_retirement(api_key, error):
    """Record that a key was retired while the gateway did not confirm it held
    and revoked it: the error class and code only, never the gateway's text."""
    from accounts.models.audit_log import AuditAction, AuditScope
    from tfc.utils.audit import log_audit

    log_audit(
        organization=api_key.organization,
        action=AuditAction.GATEWAY_KEY_REVOKED,
        scope=AuditScope.ORGANIZATION,
        target_id=api_key.id,
        changes={"status": AgentccAPIKey.REVOKED},
        metadata={
            "gateway_key_id": api_key.gateway_key_id,
            "gateway_unconfirmed": True,
            "gateway_error_class": type(error).__name__,
            "gateway_error_code": error.error_code,
        },
    )
    logger.warning(
        "gateway_key_retired_unconfirmed",
        key_id=api_key.gateway_key_id,
        error_class=type(error).__name__,
        error_code=error.error_code,
    )


def retire_key(api_key):
    """
    Revoke an API key on the Go gateway, then delete it locally.

    The gateway answers first, so a deleted key stops authenticating at once.
    A gateway that does not hold the key (404, or a replica that did not hold it
    and recorded its revocation for every replica) counts as revoked; any other
    gateway error raises ``GatewayClientError`` and leaves the key as it was.
    """
    if api_key.gateway_key_id:
        _revoke_for_retirement(get_gateway_client(), api_key)
    api_key.status = AgentccAPIKey.REVOKED
    api_key.save(update_fields=["status", "updated_at"])
    api_key.delete()
    return api_key


def retire_workspace_keys(workspace):
    """
    Revoke on the Go gateway every key scoped to ``workspace`` that is not
    revoked yet, marking each one revoked as soon as the gateway confirms it.

    A gateway that does not hold a key (404, or a replica that did not hold it
    and recorded its revocation for every replica) counts as revoked. Any other
    gateway error raises ``GatewayClientError`` at that key: the keys revoked
    before it stay revoked, and it and the ones after it are left as they were.
    Returns how many keys were revoked.
    """
    keys = AgentccAPIKey.no_workspace_objects.filter(
        workspace=workspace, deleted=False
    ).exclude(status=AgentccAPIKey.REVOKED)
    client = None
    revoked = 0
    for api_key in keys.order_by("created_at", "id"):
        if api_key.gateway_key_id:
            client = client or get_gateway_client()
            _revoke_for_retirement(client, api_key)
        api_key.status = AgentccAPIKey.REVOKED
        api_key.save(update_fields=["status", "updated_at"])
        revoked += 1
    return revoked


def sync_keys(org=None):
    """
    Bidirectional sync between Go gateway and Django DB.
    - Keys on gateway but not in Django → create local record
    - Keys in Django but not on gateway → push them to the gateway (by hash)
    - Keys revoked in Django but active on gateway → revoke on the gateway
    Django is the source of truth; the gateway is ephemeral.

    Only syncs keys belonging to the given org (matched via metadata.org_id).
    Returns how many of the org's keys the gateway holds afterwards.
    """
    client = get_gateway_client()
    result = client.list_keys()
    gateway_keys = result.get("data", [])

    org_id_str = str(org.id) if org else None
    gateway_key_ids = set()
    org_key_count = 0

    # Reconcile tracked orphan gateway keys whose compensating disable failed
    # so sync_keys disables them instead of adopting them as active local rows.
    orphan_ids = set(pending_orphan_gateway_key_ids())
    reconciled_orphan_ids: set[str] = set()
    if orphan_ids:
        gateway_by_id = {gk.get("id", ""): gk for gk in gateway_keys if gk.get("id")}
        for orphan_id in sorted(orphan_ids):
            gw_entry = gateway_by_id.get(orphan_id)
            if gw_entry is None or gw_entry.get("status") == "revoked":
                _clear_orphan_gateway_key(orphan_id)
                reconciled_orphan_ids.add(orphan_id)
                continue
            local_row = AgentccAPIKey.no_workspace_objects.filter(
                gateway_key_id=orphan_id
            ).first()
            if local_row is not None and _is_same_key(
                local_row, key_prefix=gw_entry.get("key_prefix", "")
            ):
                continue
            try:
                client.revoke_key(orphan_id)
            except GatewayClientError as exc:
                if exc.status_code == 404:
                    _clear_orphan_gateway_key(orphan_id)
                    reconciled_orphan_ids.add(orphan_id)
                else:
                    logger.warning("sync_keys_orphan_revoke_failed", key_id=orphan_id)
            else:
                _clear_orphan_gateway_key(orphan_id)
                reconciled_orphan_ids.add(orphan_id)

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

    # Bulk-fetch all local keys in one query instead of N+1
    all_gw_ids = [gk["id"] for gk in org_gateway_keys if gk.get("id")]
    existing_keys = {
        k.gateway_key_id: k
        for k in AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id__in=all_gw_ids,
        ).select_related("workspace")
    }
    # Gateway key ids whose revoke the gateway did not confirm; the sync goes on
    # with the other keys and reports these at the end.
    unconfirmed: list[str] = []
    # Keys deleted in Django stay deleted: Sync never stores them again.
    deleted_keys = {
        k.gateway_key_id: k
        for k in AgentccAPIKey._base_manager.filter(
            gateway_key_id__in=all_gw_ids, deleted=True
        )
    }

    for gk in org_gateway_keys:
        gateway_key_id = gk.get("id", "")
        if gateway_key_id in reconciled_orphan_ids:
            continue
        local_key = existing_keys.get(gateway_key_id)
        if local_key is None and gateway_key_id in orphan_ids:
            continue

        gateway_key_ids.add(gateway_key_id)
        org_key_count += 1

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
            gw_status = gk.get("status", "active")
            update_fields = []
            # Django is source of truth. Only sync Go→Django if the
            # gateway revoked a key that Django still considers active
            # (gateway-initiated revoke). Never un-revoke: if Django
            # says REVOKED, keep it REVOKED regardless of Go state.
            if local_key.status == AgentccAPIKey.ACTIVE and gw_status == "revoked":
                local_key.status = AgentccAPIKey.REVOKED
                update_fields.append("status")
            elif (
                local_key.status == AgentccAPIKey.ACTIVE
                and local_key.workspace is not None
                and not local_key.workspace.is_active
            ):
                # A key of a deleted workspace: it is revoked on the gateway and
                # recorded revoked once the gateway confirms it.
                if gw_status == "revoked" or _revoke_on_gateway(
                    client, gateway_key_id, unconfirmed
                ):
                    local_key.status = AgentccAPIKey.REVOKED
                    update_fields.append("status")
            elif local_key.status == AgentccAPIKey.REVOKED and gw_status == "active":
                # A revoke the gateway missed (it was unreachable at the time).
                _revoke_on_gateway(client, gateway_key_id, unconfirmed)
            if org and local_key.organization_id != org.id:
                local_key.organization = org
                update_fields.append("organization")
            if update_fields:
                update_fields.append("updated_at")
                local_key.save(update_fields=update_fields)
        elif gateway_key_id in deleted_keys and _is_same_key(
            deleted_keys[gateway_key_id], key_prefix=gk.get("key_prefix", "")
        ):
            # Deleted in Django: revoke it on the gateway if still active.
            if gk.get("status", "active") != "revoked":
                _revoke_on_gateway(client, gateway_key_id, unconfirmed)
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

            AgentccAPIKey.no_workspace_objects.update_or_create(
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
                    "metadata_enforcement": gk.get("metadata_enforcement") or "off",
                    # The row records the key's expiry as the gateway holds it.
                    "expires_at": _gateway_expires_at(gk),
                    "deleted": False,
                },
            )

    if unconfirmed:
        logger.warning(
            "sync_keys_revokes_unconfirmed",
            gateway_key_ids=unconfirmed,
            hint="the next sync revokes them again",
        )
    return org_key_count + _restore_missing_keys(client, org, gateway_key_ids)


def _revoke_on_gateway(client, gateway_key_id, unconfirmed):
    """Revoke ``gateway_key_id`` on the gateway and return whether it is gone
    there. A gateway that does not hold it (404) counts as revoked; any other
    gateway error is added to ``unconfirmed`` instead of stopping the sync."""
    try:
        client.revoke_key(gateway_key_id)
    except GatewayClientError as e:
        if e.status_code != 404:
            unconfirmed.append(gateway_key_id)
            return False
    return True


def _gateway_expires_at(gateway_key):
    """The expiry a gateway key list entry carries, as a datetime, or None
    when it has none."""
    value = gateway_key.get("expires_at")
    if not value:
        return None
    try:
        parsed = parse_datetime(value)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None:
        logger.warning(
            "sync_keys_unreadable_expiry",
            gateway_key_id=gateway_key.get("id", ""),
        )
    return parsed


def _restore_missing_keys(client, org, gateway_key_ids):
    """Push the keys the gateway should hold but lacks (e.g. after a restart
    without startup sync) and return how many it loaded."""
    payload = [
        gateway_key_payload(key)
        for key in gateway_loadable_keys(org).exclude(
            gateway_key_id__in=gateway_key_ids
        )
    ]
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
    if payload:
        # Read again right before the push: a key deleted or revoked while the
        # payload was built is not restored to the gateway.
        still_loadable = set(
            gateway_loadable_keys(org)
            .filter(gateway_key_id__in=[entry["id"] for entry in payload])
            .values_list("gateway_key_id", flat=True)
        )
        payload = [entry for entry in payload if entry["id"] in still_loadable]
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


# --- Gateway V2 additive helpers ---


def bound_key_metadata(metadata, organization_id):
    """Key metadata as the gateway may hold it, bound to ``organization_id``.

    org_id is always the key's own organization, never a stored or supplied
    value, and the other reserved entries are dropped: the gateway reads them
    as authority (see ``RESERVED_KEY_METADATA``), so none may come from a
    tenant, including metadata stored before they were rejected.
    """
    bound = {
        key: value
        for key, value in (metadata if isinstance(metadata, dict) else {}).items()
        if key not in RESERVED_KEY_METADATA
    }
    if organization_id:
        bound["org_id"] = str(organization_id)
    return bound


def revoke_keys_with_readback(keys):
    """Revoke locally even on a failed push; never report confirmation without GET.

    An absent key in a successful complete GET /-/keys list is also confirmed:
    a negative sync may have removed it before readback. Unknown/unreadable state
    is pending, not success. No raw key or hash is returned in the report.
    """
    ids = []
    for key in keys:
        revoke_key(key)
        ids.append(key.gateway_key_id)
    if not ids:
        return {"revoked": [], "pending": [], "message": ""}
    try:
        body = get_gateway_client().list_keys()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or any(
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not row["id"]
            or row.get("status") not in ("active", "revoked", "expired")
            for row in data
        ):
            raise ValueError("Incomplete gateway key readback")
        states = {row["id"]: row["status"] for row in data}
        if len(states) != len(data):
            raise ValueError("Ambiguous gateway key readback")
        pending = [
            key_id for key_id in ids if states.get(key_id, "revoked") != "revoked"
        ]
    except (GatewayClientError, ValueError, TypeError):
        pending = ids
    return {
        "revoked": [key_id for key_id in ids if key_id not in pending],
        "pending": pending,
        "message": "gateway revocation pending" if pending else "",
    }
