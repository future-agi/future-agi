import hashlib
from typing import TYPE_CHECKING

import structlog
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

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

if TYPE_CHECKING:
    from accounts.models import Organization

logger = structlog.get_logger(__name__)


class GatewayKeyIdCollision(Exception):
    """The gateway returned a key ID that already belongs to another key."""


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
    "expires_at",
    "organization_id",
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
    metadata=None,
    organization=None,
):
    """
    Create an API key on the Go gateway and store the reference locally.
    Returns (AgentccAPIKey, raw_key_string).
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
    )

    raw_key = result.get("key", "")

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
            },
        )
    except Exception:
        # Compensate: remove orphan key from Go gateway
        try:
            client.revoke_key(result["id"])
        except Exception:
            logger.error("failed_to_rollback_gateway_key", key_id=result["id"])
        raise

    return api_key, raw_key


def update_key(api_key, **kwargs):
    """
    Update an API key on the Go gateway and update the local record.
    Accepted kwargs: name, owner, models, providers, metadata.
    """
    if "metadata" in kwargs:
        # The gateway merges metadata into the key, so every update re-sends
        # the key's own org_id and never a reserved name. A platform speech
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
    client = get_gateway_client()
    gw_kwargs = {}
    field_map = {
        "name": "name",
        "owner": "owner",
        "allowed_models": "models",
        "allowed_providers": "providers",
        "metadata": "metadata",
    }
    for local_field, gw_field in field_map.items():
        if local_field in kwargs:
            gw_kwargs[gw_field] = kwargs[local_field]
    if "metadata" in kwargs:
        gw_kwargs["metadata"] = gw_metadata

    if gw_kwargs:
        client.update_key(api_key.gateway_key_id, **gw_kwargs)

    # Update local DB fields
    update_fields = ["updated_at"]
    for field in ("name", "owner", "allowed_models", "allowed_providers", "metadata"):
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

    api_key.status = AgentccAPIKey.REVOKED
    api_key.save(update_fields=["status", "updated_at"])
    return api_key, gateway_failed


DELETE_UNCONFIRMED_WARNING = "Key record deleted; gateway confirmation pending."
DELETE_CONFIG_MANAGED_REASON = (
    "The gateway loads this key from its own configuration; remove it there."
)


class GatewayRevokeOutcome:
    """What the gateway said about the revoke a delete asks for.

    Held in memory by the caller of ``delete_key`` only; nothing is stored.
    It stays pending until the delete commits and the gateway is asked, so a
    caller inside an outer transaction, or a delete that rolled back, reads
    it as unconfirmed.
    """

    PENDING = "pending"
    CONFIRMED = "confirmed"
    SKIPPED = "skipped"
    CONFIG_MANAGED = "config_managed"
    FAILED = "failed"

    def __init__(self):
        self.state = self.PENDING

    @property
    def confirmed(self):
        """Whether the gateway accepted the revoke."""
        return self.state == self.CONFIRMED

    @property
    def reason(self):
        """A fixed explanation for the caller, when one applies."""
        if self.state == self.CONFIG_MANAGED:
            return DELETE_CONFIG_MANAGED_REASON
        return None


def delete_key(api_key: AgentccAPIKey) -> tuple[AgentccAPIKey, GatewayRevokeOutcome]:
    """Revoke and soft-delete a key, then ask the gateway to drop it once
    that commits.

    The row is the authority: it stays revoked and deleted whether or not
    the gateway can be told. After the commit the gateway's key list is read
    first, and the revoke is sent only when it lists the key's ID as a key
    it took from the control plane for the key's own organization; a key
    from the gateway's own config file is never revoked by its bare ID.

    A revoke that is sent drops the key at the gateway replica that receives
    it and, where pub/sub is enabled, at the replicas that get the message.
    The key is no longer among the loadable keys that replicas pull on a
    schedule, where scheduled pulls are configured, and Sync asks the
    gateway again to revoke a control-plane key this organization withdrew.

    Returns the key and a ``GatewayRevokeOutcome``. It is confirmed only once
    the gateway has accepted the revoke; when this call runs inside an outer
    transaction the gateway is not asked until that commits, so on return the
    outcome is still pending.
    """
    outcome = GatewayRevokeOutcome()
    with transaction.atomic():
        api_key.status = AgentccAPIKey.REVOKED
        api_key.deleted = True
        api_key.deleted_at = timezone.now()
        api_key.save(update_fields=["status", "deleted", "deleted_at", "updated_at"])
        key_id = str(api_key.id)
        gateway_key_id = api_key.gateway_key_id
        org_id = str(api_key.organization_id)
        transaction.on_commit(
            lambda: _revoke_deleted_key_on_gateway(
                key_id, gateway_key_id, org_id, outcome
            )
        )
    return api_key, outcome


def _is_orgs_control_plane_entry(entry, gateway_key_id, org_id):
    """Whether a gateway list entry is the control-plane key ``gateway_key_id``
    of the organization ``org_id``."""
    if not isinstance(entry, dict) or not gateway_key_id:
        return False
    if entry.get("id") != gateway_key_id or entry.get("source") != "sync":
        return False
    metadata = entry.get("metadata")
    return isinstance(metadata, dict) and str(metadata.get("org_id", "")) == org_id


def _is_orgs_config_entry(entry, gateway_key_id, org_id):
    """Whether a gateway list entry is the key ``gateway_key_id`` that the
    gateway loads from its own config file for the organization ``org_id``."""
    if not isinstance(entry, dict) or not gateway_key_id:
        return False
    if entry.get("id") != gateway_key_id or entry.get("source") != "config":
        return False
    metadata = entry.get("metadata")
    return isinstance(metadata, dict) and str(metadata.get("org_id", "")) == org_id


def _revoke_deleted_key_on_gateway(key_id, gateway_key_id, org_id, outcome):
    """Best effort, after the delete has committed; the delete stands either
    way. ``outcome`` records whether the gateway accepted the revoke. Only
    fixed events with the key's IDs are logged: a gateway error carries the
    gateway's response body, so its text is never logged."""
    try:
        client = get_gateway_client()
        listed = client.list_keys().get("data") or []
        if not any(
            _is_orgs_control_plane_entry(entry, gateway_key_id, org_id)
            for entry in listed
        ):
            config_managed = any(
                _is_orgs_config_entry(entry, gateway_key_id, org_id) for entry in listed
            )
            outcome.state = (
                GatewayRevokeOutcome.CONFIG_MANAGED
                if config_managed
                else GatewayRevokeOutcome.SKIPPED
            )
            logger.warning(
                "api_key_delete_gateway_revoke_skipped",
                key_id=key_id,
                gateway_key_id=gateway_key_id,
            )
            return
        client.revoke_key(gateway_key_id)
        outcome.state = GatewayRevokeOutcome.CONFIRMED
    except Exception:  # noqa: BLE001 — best-effort external notification boundary
        outcome.state = GatewayRevokeOutcome.FAILED
        logger.warning(
            "api_key_delete_gateway_revoke_failed",
            key_id=key_id,
            gateway_key_id=gateway_key_id,
        )


def _withdrawn_rows(rows, org_id):
    """The rows of ``org_id`` among ``rows`` whose key was withdrawn: deleted,
    revoked, or both. A deleted row withdraws its key whatever its status."""
    return [
        row
        for row in rows
        if (row.deleted or row.status == AgentccAPIKey.REVOKED)
        and str(row.organization_id) == org_id
    ]


def _heal_withdrawn_key_on_gateway(gk, local_key, withdrawn):
    """Whether Sync asks the gateway to revoke a key this organization
    withdrew.

    Only when the gateway lists the key as active and took it from the
    control plane, never from its own config file or with no source given;
    only while no active row holds the ID; and only when the gateway key
    matches a withdrawn row.
    """
    key_prefix = gk.get("key_prefix", "")
    return (
        gk.get("status", "active") == "active"
        and gk.get("source") == "sync"
        and (local_key is None or local_key.status != AgentccAPIKey.ACTIVE)
        and any(_is_same_key(row, key_prefix=key_prefix) for row in withdrawn)
    )


def _revoke_during_sync(client, gateway_key_id):
    """Ask the gateway to revoke a key. A refusal, such as a replica that
    does not hold the ID, is logged with the ID only and Sync carries on
    with the other keys."""
    try:
        client.revoke_key(gateway_key_id)
    except GatewayClientError:
        logger.warning("sync_keys_revoke_failed", gateway_key_id=gateway_key_id)


def sync_keys(org=None):
    """
    Bidirectional sync between Go gateway and Django DB.
    - Keys on gateway but not in Django → create local record
    - Keys in Django but not on gateway → push them to the gateway (by hash)
    - Keys revoked or deleted in Django but active on gateway → revoke on
      the gateway, only for keys it took from the control plane
    - Keys this org deleted or revoked are never stored or reactivated; a
      live row that is the gateway's key still records a gateway revoke
    - Keys stored for another org are left alone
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

    # Bulk-fetch every stored row for these IDs in one query instead of N+1.
    # The base manager is unfiltered: deleted rows and rows of any org or
    # workspace are seen, so neither can be mistaken for an unknown key.
    all_gw_ids = [gk["id"] for gk in org_gateway_keys if gk.get("id")]
    rows_by_id = {}
    for row in AgentccAPIKey._base_manager.filter(gateway_key_id__in=all_gw_ids):
        rows_by_id.setdefault(row.gateway_key_id, []).append(row)

    for gk in org_gateway_keys:
        gateway_key_id = gk.get("id", "")
        gateway_key_ids.add(gateway_key_id)
        org_key_count += 1

        rows = rows_by_id.get(gateway_key_id, [])
        local_key = next((row for row in rows if not row.deleted), None)

        if org and local_key and local_key.organization_id != org.id:
            # The ID is another org's key. Sync never moves it to this org,
            # changes it, or revokes it on the gateway.
            logger.warning(
                "sync_keys_skip_other_org_key",
                gateway_key_id=gateway_key_id,
            )
            continue

        gk_org_id = (gk.get("metadata") or {}).get("org_id", "")
        sync_org_id = str(org.id) if org else gk_org_id
        withdrawn = _withdrawn_rows(rows, sync_org_id)
        live_match = (
            local_key is not None
            and str(local_key.organization_id) == sync_org_id
            and _is_same_key(local_key, key_prefix=gk.get("key_prefix", ""))
        )
        if withdrawn and not live_match:
            # This org deleted or revoked a key under this ID, and no live row
            # of this org is the gateway's key. Sync never stores the key
            # again or changes any row under the ID. A live row that is the
            # gateway's key is handled below like any other live key, so a
            # revoke made on the gateway is still recorded on it.
            if _heal_withdrawn_key_on_gateway(gk, local_key, withdrawn):
                _revoke_during_sync(client, gateway_key_id)
            logger.info(
                "sync_keys_skip_withdrawn_key",
                gateway_key_id=gateway_key_id,
            )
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
                local_key.status == AgentccAPIKey.REVOKED
                and gw_status == "active"
                and gk.get("source") == "sync"
            ):
                # A revoke the gateway missed (it was unreachable at the time),
                # for a key it took from the control plane.
                _revoke_during_sync(client, gateway_key_id)
            if update_fields:
                update_fields.append("updated_at")
                local_key.save(update_fields=update_fields)
        else:
            gw_org = org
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
                    "deleted": False,
                },
            )

    return org_key_count + _restore_missing_keys(client, org, gateway_key_ids)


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
