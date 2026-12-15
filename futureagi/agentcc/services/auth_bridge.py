import hashlib
import re
from typing import TYPE_CHECKING

import structlog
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

if TYPE_CHECKING:
    from accounts.models import Organization

logger = structlog.get_logger(__name__)


class GatewayKeyIdCollision(Exception):
    """The gateway returned a key ID that already belongs to another key."""


class GatewayKeyWorkspaceDeleted(Exception):
    """The workspace a new key was stored in was deleted while it was created."""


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
                "metadata": (
                    {**gw_metadata, PLATFORM_ALLOWED_IPS: list(allowed_ips)}
                    if allowed_ips
                    else gw_metadata
                ),
                "metadata_enforcement": metadata_enforcement,
                "deleted": False,
            },
        )
        # A workspace delete revokes its keys, deactivates the workspace, then
        # revokes keys stored before that pass. This check runs after the row is
        # stored, so a key the last pass did not see finds the workspace
        # deactivated here: it is marked revoked and revoked on the gateway below.
        # This holds only while the row above is committed before the check, so
        # provision_key must not run inside a caller's transaction.atomic block.
        from accounts.models.workspace import Workspace

        if (
            api_key.workspace_id
            and not Workspace.no_workspace_objects.filter(
                id=api_key.workspace_id, is_active=True
            ).exists()
        ):
            api_key.status = AgentccAPIKey.REVOKED
            api_key.save(update_fields=["status", "updated_at"])
            raise GatewayKeyWorkspaceDeleted(
                "The workspace was deleted while the key was created, so the key "
                "was not created."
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

    api_key.status = AgentccAPIKey.REVOKED
    api_key.save(update_fields=["status", "updated_at"])
    return api_key, gateway_failed


def active_user_key_ids(user_id, organization_id):
    """Ids of the active gateway API keys owned by ``user_id`` in
    ``organization_id``. Read them before the user row is deleted: a deleted
    user's keys keep no link to the user."""
    return list(
        AgentccAPIKey.no_workspace_objects.filter(
            user_id=user_id,
            organization_id=organization_id,
            status=AgentccAPIKey.ACTIVE,
            deleted=False,
        ).values_list("id", flat=True)
    )


def mark_keys_revoked(key_ids):
    """Mark the keys revoked locally, in the caller's transaction, without the
    gateway. A user delete marks the user's keys with the delete itself, so no
    key outlives its user active; ``revoke_user_keys(..., key_ids=...)`` then
    sends the gateway revokes after the commit."""
    if key_ids:
        AgentccAPIKey.no_workspace_objects.filter(id__in=key_ids).update(
            status=AgentccAPIKey.REVOKED, updated_at=timezone.now()
        )


def revoke_user_keys(user_id, organization_id, *, key_ids=None):
    """Revoke all active gateway API keys owned by ``user_id`` in ``organization_id``.

    Marks keys locally as REVOKED immediately (security-first) and pushes each
    revocation to the Go gateway. Gateway errors are logged so member removal
    or deactivation never fails closed on a transient gateway outage.
    With ``key_ids`` (from ``active_user_key_ids``, read while the user existed)
    the keys are those ids instead, as for a user who has since been deleted,
    and are sent to the gateway even if ``mark_keys_revoked`` already marked them.
    Returns ``(revoked_count, gateway_failures)``.
    """
    if key_ids is None:
        owned = Q(user_id=user_id, status=AgentccAPIKey.ACTIVE)
    else:
        owned = Q(id__in=key_ids)
    active_keys = list(
        AgentccAPIKey.no_workspace_objects.filter(
            owned,
            organization_id=organization_id,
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
# The gateway revoked the key where it held it, or held nothing to revoke, but
# could not record the revocation for every replica (agentcc-gateway RevokeKey).
REVOCATION_NOT_BROADCAST = "revocation_not_broadcast"
# The key id form the gateway's admin API mints, which it can record by key id
# for every replica (agentcc-gateway newKeyID, TombstoneUnheldKeyID).
_MINTED_GATEWAY_KEY_ID = re.compile(r"key_[0-9a-f]{24}")


def _revoke_for_retirement(client, api_key, *, resend=False):
    """Revoke ``api_key`` on the gateway during retirement.

    A 2xx or 404 response succeeds, and a 503 ``key_not_held_tombstoned``
    response is audited and succeeds. When ``resend=True``, a 503
    ``revocation_not_broadcast`` response for a non-minted key id format is
    audited and allowed to continue, while minted key ids raise so the caller
    can retry. Any other gateway error raises ``GatewayClientError``."""
    try:
        client.revoke_key(api_key.gateway_key_id)
    except GatewayClientError as e:
        if e.status_code == 404:
            return
        if e.status_code == 503 and e.error_code == KEY_NOT_HELD_TOMBSTONED:
            _audit_unconfirmed_retirement(api_key, e, resend=resend)
            return
        if (
            resend
            and e.status_code == 503
            and e.error_code == REVOCATION_NOT_BROADCAST
            and not _MINTED_GATEWAY_KEY_ID.fullmatch(api_key.gateway_key_id or "")
        ):
            _audit_unconfirmed_retirement(api_key, e, resend=resend)
            return
        raise


def _audit_unconfirmed_retirement(api_key, error, *, resend=False):
    """Record that a key was retired while the gateway did not confirm it held
    and revoked it: the error class and code only, never the gateway's text. A
    key already marked revoked records no status change and is marked resent."""
    from accounts.models.audit_log import AuditAction, AuditScope
    from tfc.utils.audit import log_audit

    metadata = {
        "gateway_key_id": api_key.gateway_key_id,
        "gateway_unconfirmed": True,
        "gateway_error_class": type(error).__name__,
        "gateway_error_code": error.error_code,
    }
    if resend:
        metadata["resent"] = True
    log_audit(
        organization=api_key.organization,
        action=AuditAction.GATEWAY_KEY_REVOKED,
        scope=AuditScope.ORGANIZATION,
        target_id=api_key.id,
        changes={} if resend else {"status": AgentccAPIKey.REVOKED},
        metadata=metadata,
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


def retire_workspace_keys(
    workspace,
    *,
    resend_revoked=True,
    resend_revoked_since=None,
    skip_revoked_ids=None,
    confirmed_ids=None,
    continue_on_error=False,
):
    """
    Confirm gateway revocation for workspace-scoped keys and mark active keys
    revoked locally.

    All keys for ``workspace`` are loaded in a single query and partitioned so
    active keys are processed before previously revoked keys. Previously
    revoked keys are resent when ``resend_revoked=True`` or when updated or
    created at or after ``resend_revoked_since`` (excluding ``skip_revoked_ids``).
    When ``continue_on_error=True`` (used during post-deactivation cleanup), a
    ``GatewayClientError`` on one key is audited and logged while remaining
    keys continue to be attempted and marked revoked locally. Returns how many
    keys were newly marked revoked.
    """
    all_keys = list(
        AgentccAPIKey.no_workspace_objects.filter(
            workspace=workspace, deleted=False
        ).order_by("created_at", "id")
    )
    skip_ids = set(skip_revoked_ids) if skip_revoked_ids else set()
    live_keys = []
    already_revoked = []
    for api_key in all_keys:
        if api_key.status != AgentccAPIKey.REVOKED:
            live_keys.append(api_key)
        elif api_key.id not in skip_ids and (
            resend_revoked
            or (
                resend_revoked_since is not None
                and (
                    (api_key.updated_at and api_key.updated_at >= resend_revoked_since)
                    or (
                        api_key.created_at
                        and api_key.created_at >= resend_revoked_since
                    )
                )
            )
        ):
            already_revoked.append(api_key)

    client = None
    revoked = 0
    for api_key in live_keys:
        if api_key.gateway_key_id:
            try:
                client = client or get_gateway_client()
                _revoke_for_retirement(client, api_key)
            except GatewayClientError as e:
                if not continue_on_error:
                    raise
                _audit_unconfirmed_retirement(api_key, e, resend=False)
                logger.warning(
                    "workspace_delete_late_gateway_key_not_revoked",
                    workspace_id=str(workspace.id),
                    key_id=api_key.gateway_key_id,
                    status_code=e.status_code,
                )
        api_key.status = AgentccAPIKey.REVOKED
        api_key.save(update_fields=["status", "updated_at"])
        if confirmed_ids is not None:
            confirmed_ids.add(api_key.id)
        revoked += 1
    for api_key in already_revoked:
        if api_key.gateway_key_id:
            try:
                client = client or get_gateway_client()
                _revoke_for_retirement(client, api_key, resend=True)
            except GatewayClientError as e:
                if not continue_on_error:
                    raise
                _audit_unconfirmed_retirement(api_key, e, resend=True)
                logger.warning(
                    "workspace_delete_late_gateway_key_not_revoked",
                    workspace_id=str(workspace.id),
                    key_id=api_key.gateway_key_id,
                    status_code=e.status_code,
                )
        if confirmed_ids is not None:
            confirmed_ids.add(api_key.id)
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
        gateway_key_ids.add(gateway_key_id)
        org_key_count += 1

        local_key = existing_keys.get(gateway_key_id)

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
