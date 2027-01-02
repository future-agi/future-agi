import hashlib
import re
import secrets
from datetime import UTC, timedelta
from typing import TYPE_CHECKING, Any

import structlog
from django.core.cache import cache
from django.db import IntegrityError, transaction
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
    KEY_LIMITS_ENFORCED,
    PLATFORM_ALLOWED_IPS,
    PLATFORM_BYOK_RELAY,
    PLATFORM_SPEECH_RELAY,
    edited_limits,
    held_limits,
    is_bundle_enrolled_key_metadata,
    key_allowed_ips,
    platform_byok_marker,
    platform_byok_relay,
    platform_key_metadata,
    platform_speech_relay,
    validate_allowed_ips,
    with_held_limits,
)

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


class GatewayKeyWorkspaceDeleted(Exception):
    """The workspace a new key was stored in was deleted while it was created."""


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


def discard_new_key(api_key: AgentccAPIKey) -> bool:
    """End a key that was just made and whose secret nobody was given.

    The row is revoked first, whatever the gateway answers: a revoked key is in
    no list that gateways load, so each of them drops it at its next key sync,
    after the short grace for new keys. Returns whether the gateway confirmed
    the revoke. If not, the ID stays in orphan-key tracking.
    """
    try:
        _mark_revoked(api_key)
    finally:
        # Also when the row could not be written: one of the two must end it.
        confirmed = _compensating_disable_gateway_key(
            get_gateway_client(), api_key.gateway_key_id
        )
    return confirmed


def _is_platform_byok_key(key) -> bool:
    """Whether ``key`` is an org-bound platform BYOK relay key."""
    return bool(getattr(key, "is_platform_key", False)) and platform_byok_relay(
        key.metadata, key.gateway_key_id
    )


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
    byok_marked = _is_platform_byok_key(key)
    # PUT /-/keys/{id} rejects changes to reserved bundle_* / billing_mode keys
    # with 409 reserved_metadata; authoritative seat bundle metadata flows via
    # control-plane key sync (GET /agentcc/api-keys/bulk/ & POST /-/keys/sync).
    gw_metadata = platform_key_metadata(
        key.metadata or {},
        key.organization_id,
        speech_relay=marked,
        byok_relay=byok_marked,
        include_cloud_bundle=False,
    )
    try:
        client.update_key(
            key.gateway_key_id,
            name=key.name,
            owner=key.owner,
            models=key.allowed_models or [],
            providers=key.allowed_providers or [],
            allowed_ips=key_allowed_ips(key.metadata),
            metadata=gw_metadata,
            expires_at=key.expires_at,
        )
        return True
    except GatewayClientError as exc:
        if exc.status_code == 404 and key.key_hash:
            try:
                server_meta = server_metadata_for_keys([key]).get(key.pk)
                client.import_keys(
                    [gateway_key_payload(key, server_metadata=server_meta)]
                )
                return True
            except GatewayClientError:
                logger.warning("gateway_key_notify_failed", key_id=gateway_key_id)
                return False
        logger.warning("gateway_key_notify_failed", key_id=gateway_key_id)
        return False


# An agent key and a deployment grant's key are made for one workspace and end
# with it. Any other key serves the organization's applications: it goes on
# working after its workspace was deleted or switched off, until it is revoked.
_ENDS_WITH_ITS_WORKSPACE = Q(ee_agent_key__isnull=False) | Q(
    deployment_grant__isnull=False
)


def _live_keys(org: "Organization | None" = None) -> QuerySet[AgentccAPIKey]:
    """Active, not deleted, not expired and not ended with their workspace
    (``_ENDS_WITH_ITS_WORKSPACE``); the org's only, when given."""
    qs = (
        AgentccAPIKey.no_workspace_objects.filter(
            status=AgentccAPIKey.ACTIVE,
            deleted=False,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .exclude(_ENDS_WITH_ITS_WORKSPACE, workspace__is_active=False)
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
    "created_at",
    "expires_at",
    "organization_id",
    "workspace_id",
    "user_id",
    "previous_key_hash",
    "previous_key_expires_at",
    "is_platform_key",
)


class BulkKeyRow:
    """Lightweight attribute view over projected bulk-export values."""

    __slots__ = BULK_KEY_VALUE_FIELDS
    id: Any

    def __init__(self, **fields):
        for field in BULK_KEY_VALUE_FIELDS:
            setattr(self, field, fields[field])

    @property
    def pk(self) -> Any:
        return self.id


def server_metadata_for_keys(keys) -> dict[Any, dict[str, Any]]:
    """Merged server-owned reserved metadata ``{key.pk: entries}`` for EE
    agent keys and deployment-grant keys among ``keys``."""
    key_list = list(keys)
    if not key_list:
        return {}
    from agentcc.services import deployment_grants, ee_agent_key_policy

    merged = ee_agent_key_policy.payload_metadata(key_list)
    for pk, entries in deployment_grants.payload_metadata(key_list).items():
        merged[pk] = {**merged.get(pk, {}), **entries}
    return merged


def _server_entries(server_metadata) -> dict:
    """The entries of ``server_metadata`` a key may carry: every one but
    org_id and user_id, which come only from the key's own organization and
    user."""
    return {
        name: value
        for name, value in (server_metadata or {}).items()
        if name not in ("org_id", "user_id")
    }


def gateway_key_payload(key, *, server_metadata=None):
    """A stored key as the gateway loads it by hash (its ``SyncedKey``).

    Startup sync pulls these from the bulk endpoint and Sync pushes them; the
    raw key never leaves Django. ``server_metadata`` is reserved entries the
    platform sets on the key from records no tenant can write; they are added
    to the stored metadata after it is cleaned and never set org_id or
    user_id.
    """
    # A stored org_id, user_id or reserved name never reaches the gateway:
    # org_id is always the key's own organization and user_id the key's own
    # user, so a sync rebuilds the key with the person it was created for.
    # The platform's speech marker is the one reserved entry sent from the
    # stored metadata, and only when the stored value is the platform's own
    # for this key; other reserved entries come only from server_metadata.
    # Authoritative per-seat bundle metadata (bundle_*, billing_mode) from
    # ee.cloud is attached exclusively on this control-plane sync payload.
    metadata = _stringify_metadata(
        {
            **_server_entries(server_metadata),
            **platform_key_metadata(
                key.metadata or {},
                key.organization_id,
                user_id=key.user_id,
                workspace_id=getattr(key, "workspace_id", None),
                speech_relay=platform_speech_relay(key.metadata, key.gateway_key_id),
                byok_relay=_is_platform_byok_key(key),
                include_cloud_bundle=True,
            ),
        }
    )
    if isinstance(server_metadata, dict) and server_metadata:
        for k, v in _stringify_metadata(server_metadata).items():
            if k not in ("org_id", "user_id"):
                metadata[k] = v
    created_at = getattr(key, "created_at", None)
    return {
        "id": key.gateway_key_id,
        # Omit key_type on customer keys: new gateways default missing key_type
        # to "byok" and older gateways reject unknown fields on /-/keys/sync.
        # Only registered internal key sources send "key_type": "internal".
        "name": key.name,
        "owner": key.owner,
        "key_hash": key.key_hash,
        "key_prefix": key.key_prefix,
        "models": key.allowed_models or [],
        "providers": key.allowed_providers or [],
        "allowed_ips": key_allowed_ips(key.metadata),
        "metadata": metadata,
        "metadata_enforcement": key.metadata_enforcement,
        "created_at": created_at.isoformat() if created_at else None,
        "expires_at": key.expires_at.isoformat() if key.expires_at else None,
        **_previous_secret_payload(key),
    }


def _previous_secret_payload(key):
    """The rotation fields of a key's gateway payload (TH-14033).

    ``previous_key_expires_at`` is sent once the key has been rotated: it tells
    the gateway the key's hash was replaced in place, so an additive push
    swaps the hash under the same key ID instead of refusing the ID as taken.
    ``previous_key_hash`` is sent only while a previous secret is held; the
    gateway accepts that hash until the expiry, and rejects it after the
    expiry on its own clock even when no later sync reaches it.
    """
    expires_at = getattr(key, "previous_key_expires_at", None)
    if expires_at is None:
        return {}
    payload = {"previous_key_expires_at": expires_at.isoformat()}
    previous_hash = getattr(key, "previous_key_hash", "") or ""
    if previous_hash:
        payload["previous_key_hash"] = previous_hash
    return payload


def _is_same_key(local_key, key_hash="", key_prefix=""):
    """Whether a stored row is the key the gateway describes under its ID.

    Gateways before random key IDs reissued IDs after a restart, so a shared
    ID alone does not make two keys the same. The hash settles it when both
    sides have one; otherwise the display prefix, a weak but free signal.
    """
    # A rotated key is still the same key under the secret it replaced: a
    # gateway the rotation has not reached yet describes it by that secret.
    if local_key.key_hash and key_hash:
        previous_hash = getattr(local_key, "previous_key_hash", "") or ""
        return key_hash in {local_key.key_hash, previous_hash} - {""}
    if local_key.key_prefix and key_prefix:
        previous_prefix = getattr(local_key, "previous_key_prefix", "") or ""
        return key_prefix in {local_key.key_prefix, previous_prefix} - {""}
    return True


def _schedule_bundle_key_sync_if_enrolled(
    metadata: Any, org_id: Any, user_id: Any = ""
) -> None:
    """Trigger best-effort seat bundle key sync after commit for opted-in keys."""
    if not org_id or not is_bundle_enrolled_key_metadata(metadata):
        return
    oid = str(org_id).strip()
    uid = str(user_id).strip() if user_id is not None else ""
    if not oid:
        return

    def _trigger() -> None:
        try:
            from ee.cloud.billing.gateway_bundle_sync import (
                schedule_seat_bundle_key_sync,
            )
        except (ImportError, ModuleNotFoundError):
            return
        try:
            schedule_seat_bundle_key_sync(oid, uid)
        except Exception:  # noqa: BLE001 - best-effort sync trigger
            logger.warning(
                "bundle_key_sync_schedule_failed",
                org_id=oid,
                user_id=uid,
            )

    transaction.on_commit(_trigger)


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
    *,
    server_metadata=None,
    expires_at=None,
    byok_relay=False,
    is_platform_key=False,
    encrypt_raw_key=False,
):
    """
    Create an API key on the Go gateway and store the reference locally.
    Returns (AgentccAPIKey, raw_key_string).
    """
    org = organization or (user.organization if user else None)
    cleaned_allowed_ips = validate_allowed_ips(allowed_ips) if allowed_ips else []

    if metadata_enforcement != "off" and org is not None:
        from agentcc.services.org_config_service import get_or_create_org_config

        get_or_create_org_config(org)
    gw_metadata = platform_key_metadata(
        metadata, org.id if org else None, include_cloud_bundle=False
    )

    from tfc.middleware.workspace_context import get_current_workspace

    current_workspace = get_current_workspace()
    key_workspace_id = (
        current_workspace.pk
        if current_workspace is not None
        and (org is None or current_workspace.organization_id == org.id)
        else None
    )

    # The gateway binds a key to the person and workspace it acts for when the
    # key is created, from user_id and workspace_id in its metadata. Those are
    # set here by the server; caller-supplied values in metadata are dropped
    # with the other reserved names. The row keeps them in its FK fields.
    # POST /-/keys strictly rejects bundle_* and billing_mode via
    # NotCreateSettableMetadata (400 reserved_metadata); seat bundle metadata
    # flows exclusively via control-plane key sync (gateway_key_payload).
    client = get_gateway_client()
    create_kwargs = {
        "name": name,
        "owner": owner,
        "models": models,
        "providers": providers,
        "metadata": {
            **_server_entries(server_metadata),
            **platform_key_metadata(
                metadata,
                org.id if org else None,
                user_id=user.pk if user else None,
                workspace_id=key_workspace_id,
                byok_relay=byok_relay,
                include_cloud_bundle=False,
            ),
        },
        "metadata_enforcement": metadata_enforcement,
        "expires_at": expires_at,
    }
    if cleaned_allowed_ips:
        create_kwargs["allowed_ips"] = cleaned_allowed_ips
    result = client.create_key(**create_kwargs)

    raw_key = result.get("key", "")
    gateway_key_id = str(result.get("id") or "")

    try:
        computed_hash = hashlib.sha256(raw_key.encode()).hexdigest() if raw_key else ""

        with transaction.atomic():
            if user is not None:
                from accounts.models.user import User

                if not (
                    User.objects.select_for_update(no_key=True)
                    .filter(pk=user.pk, is_active=True)
                    .exists()
                ):
                    raise ValueError(
                        "Cannot provision API key for an inactive or deleted user."
                    )

            # Never store a new key over another key's row. A row for this same key
            # can exist: a Sync that raced this create stores it without a hash.
            raced_without_hash = False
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
                if not existing.key_hash:
                    raced_without_hash = True

            stored_metadata = dict(gw_metadata)
            if cleaned_allowed_ips:
                stored_metadata[PLATFORM_ALLOWED_IPS] = cleaned_allowed_ips
            if byok_relay and gateway_key_id:
                stored_metadata[PLATFORM_BYOK_RELAY] = platform_byok_marker(
                    gateway_key_id
                )
            encrypted_raw = None
            if encrypt_raw_key and raw_key:
                from integrations.services.credentials import CredentialManager

                encrypted_raw = CredentialManager.encrypt({"api_key": raw_key})

            non_ownership_fields: dict[str, Any] = {
                "project": project,
                "key_prefix": (
                    display_key_prefix(raw_key)
                    if raw_key
                    else result.get("key_prefix", "")
                ),
                "key_hash": computed_hash,
                "name": name,
                "owner": owner,
                "status": AgentccAPIKey.ACTIVE,
                "allowed_models": result.get("models") or [],
                "allowed_providers": result.get("providers") or [],
                "metadata": stored_metadata,
                "metadata_enforcement": metadata_enforcement,
                "is_platform_key": bool(is_platform_key),
                "encrypted_raw_key": encrypted_raw,
                "deleted": False,
                # Key metadata can set an expiry too: store the gateway's.
                "expires_at": expires_at or _gateway_expires_at(result),
            }
            create_fields: dict[str, Any] = {
                "user": user,
                "organization": org,
                "workspace": None,
                **non_ownership_fields,
            }
            api_key, created = AgentccAPIKey.no_workspace_objects.update_or_create(
                gateway_key_id=result["id"],
                defaults=non_ownership_fields,
                create_defaults=create_fields,
            )
            if (
                not created
                and raced_without_hash
                and api_key.user_id is None
                and user is not None
            ):
                # Complete a row that a racing sync stored without key_hash/user,
                # preserving its established organization and workspace scope.
                AgentccAPIKey.no_workspace_objects.filter(
                    pk=api_key.pk, user__isnull=True
                ).update(user=user)
                api_key.user = user
        # No key is made in a workspace that is being deleted. This check runs
        # after the row is stored, so a key stored while the delete ran finds the
        # workspace deactivated here: it is marked revoked and revoked on the
        # gateway below. This holds only while the row above is committed before
        # the check, so provision_key must not run inside a caller's
        # transaction.atomic block.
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
        # Compensate: remove orphan key from Go gateway with bounded retries.
        _compensating_disable_gateway_key(client, gateway_key_id)
        raise

    _schedule_bundle_key_sync_if_enrolled(
        gw_metadata,
        org.id if org else None,
        user.pk if user else "",
    )
    return api_key, raw_key


def _metadata_after_edit(stored, edited, *, metadata_edited, addresses_edited, limits):
    """The metadata to store when only one part of ``edited`` was changed.

    The address list and the limits that hold are entries of the metadata, and
    each can be edited alone: ``limits`` are the changed ones. ``edited`` was
    made before the gateway was asked. ``stored`` is the row now: it can hold
    an edit of another part that was saved meanwhile.
    """
    metadata = dict(edited if metadata_edited else stored)
    addresses = (edited if addresses_edited else stored).get(PLATFORM_ALLOWED_IPS)
    if addresses:
        metadata[PLATFORM_ALLOWED_IPS] = addresses
    else:
        metadata.pop(PLATFORM_ALLOWED_IPS, None)
    return with_held_limits(metadata, stored, limits) if metadata_edited else metadata


def update_key(api_key, **kwargs):
    """
    Update an API key on the Go gateway and update the local record.
    Accepted kwargs: name, owner, allowed_models, allowed_providers, metadata,
    metadata_enforcement, expires_at.

    The gateway that takes the call has a changed ``expires_at`` at once; every
    other one reads it from the key list on its next successful key sync,
    normally within about a minute. An edit of the expiry alone does not fail
    when the gateway cannot be told: the list brings it.
    """
    metadata_passed = "metadata" in kwargs
    limits = {}
    if "allowed_ips" in kwargs:
        kwargs["allowed_ips"] = validate_allowed_ips(kwargs["allowed_ips"])
    if metadata_passed:
        # The gateway merges metadata into the key, so every update re-sends
        # the key's own org_id and never a reserved name: the person a key
        # acts for is set once, at create, and an update never sends user_id,
        # so the gateway keeps the one it holds. A platform speech
        # marker already on the key stays; the caller cannot add or drop it.
        # The gateway is sent "true"; the row keeps the platform's own value.
        # PUT /-/keys/{id} rejects any change to reserved bundle_* /
        # billing_mode keys (409 reserved_metadata), so updates omit them and
        # let control-plane key sync own bundle seat metadata.
        marked = platform_speech_relay(api_key.metadata, api_key.gateway_key_id)
        byok_marked = _is_platform_byok_key(api_key)
        existing_allowed_ips = key_allowed_ips(api_key.metadata)
        limits = edited_limits(kwargs["metadata"], api_key.metadata)
        kwargs["metadata"] = with_held_limits(
            kwargs["metadata"], api_key.metadata, limits
        )
        # A limit that this edit leaves as it is may be changed by another one
        # right now, so the gateway is not sent it, and keeps the one it has.
        unsent = held_limits(api_key.metadata).keys() - limits.keys()
        if not limits:
            unsent |= {KEY_LIMITS_ENFORCED}
        gw_metadata = platform_key_metadata(
            {
                name: value
                for name, value in kwargs["metadata"].items()
                if name not in unsent
            },
            api_key.organization_id,
            speech_relay=marked,
            byok_relay=byok_marked,
            include_cloud_bundle=False,
        )
        kwargs["metadata"] = platform_key_metadata(
            kwargs["metadata"],
            api_key.organization_id,
            include_cloud_bundle=False,
        )
        if marked:
            kwargs["metadata"][PLATFORM_SPEECH_RELAY] = api_key.metadata[
                PLATFORM_SPEECH_RELAY
            ]
        if byok_marked:
            kwargs["metadata"][PLATFORM_BYOK_RELAY] = api_key.metadata[
                PLATFORM_BYOK_RELAY
            ]
        if existing_allowed_ips and "allowed_ips" not in kwargs:
            kwargs["metadata"][PLATFORM_ALLOWED_IPS] = existing_allowed_ips
    if "allowed_ips" in kwargs:
        target_meta = dict(
            kwargs["metadata"] if metadata_passed else (api_key.metadata or {})
        )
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
    if metadata_passed:
        gw_kwargs["metadata"] = gw_metadata
    else:
        gw_kwargs.pop("metadata", None)

    if kwargs.get("metadata_enforcement", "off") != "off" and api_key.organization_id:
        from agentcc.services.org_config_service import get_or_create_org_config

        get_or_create_org_config(api_key.organization)

    expiry = {"expires_at": kwargs["expires_at"]} if "expires_at" in kwargs else {}
    if gw_kwargs:
        client.update_key(api_key.gateway_key_id, **gw_kwargs, **expiry)
    elif expiry:
        try:
            client.update_key(api_key.gateway_key_id, **expiry)
        except GatewayClientError:
            logger.warning("gateway_key_expiry_not_sent", key_id=api_key.gateway_key_id)

    # Update local DB fields
    update_fields = ["updated_at"]
    for field in (
        "name",
        "owner",
        "allowed_models",
        "allowed_providers",
        "metadata",
        "metadata_enforcement",
        "expires_at",
    ):
        if field in kwargs:
            setattr(api_key, field, kwargs[field])
            update_fields.append(field)

    from agentcc.services import deployment_grants

    new_expiry = "expires_at" in kwargs
    with transaction.atomic():
        if new_expiry:
            deployment_grants.lock_grant_of(api_key)
        row = (
            AgentccAPIKey.no_workspace_objects.select_for_update()
            .filter(pk=api_key.pk, deleted=False)
            .values("status", "metadata")
            .first()
        )
        # A key that was replaced while the gateway was asked has handed its
        # settings on without this change, so the change is not made.
        if row and row["status"] == AgentccAPIKey.REVOKED:
            raise ValueError("Cannot update a revoked key")
        if row and "metadata" in kwargs:
            api_key.metadata = _metadata_after_edit(
                row["metadata"] or {},
                kwargs["metadata"],
                metadata_edited=metadata_passed,
                addresses_edited="allowed_ips" in kwargs,
                limits=limits,
            )
        api_key.save(update_fields=update_fields)
        if new_expiry:
            deployment_grants.key_expiry_changed(api_key)
    if "metadata" in kwargs:
        _schedule_bundle_key_sync_if_enrolled(
            kwargs["metadata"],
            api_key.organization_id,
            api_key.user_id,
        )
    return api_key


KEY_NOT_HELD_TOMBSTONED_CODE = "key_not_held_tombstoned"


def _is_tombstoned_revocation(exc: GatewayClientError) -> bool:
    """Return True when the gateway answered 503 with ``key_not_held_tombstoned``,
    meaning the replica did not hold the key and wrote a durable tombstone."""
    return exc.status_code == 503 and exc.error_code == KEY_NOT_HELD_TOMBSTONED_CODE


def _revoke_on_gateway(client, gateway_key_id: str) -> bool:
    """Revoke ``gateway_key_id`` on the gateway.

    Returns True when the gateway confirmed the revoke, answered 404, or
    recorded a durable tombstone (503 ``key_not_held_tombstoned``). Any other
    503 or gateway error stays unconfirmed and returns False.
    """
    try:
        client.revoke_key(gateway_key_id)
    except GatewayClientError as exc:
        if exc.status_code == 404:
            return True
        if _is_tombstoned_revocation(exc):
            logger.info(
                "gateway_revoke_tombstoned",
                key_id=gateway_key_id,
                gateway_unconfirmed=True,
                error_class=type(exc).__name__,
                error_code=exc.error_code,
            )
            return True
        logger.warning(
            "gateway_revoke_unconfirmed",
            key_id=gateway_key_id,
            error_class=type(exc).__name__,
            error_code=exc.error_code,
        )
        return False
    return True


def revoke_gateway_key_best_effort(gateway_key_id: str) -> bool:
    """Best-effort gateway revocation invoked on transaction commit."""
    if not gateway_key_id:
        return True
    revoked = _revoke_on_gateway(get_gateway_client(), gateway_key_id)
    if revoked:
        _clear_orphan_gateway_key(gateway_key_id)
    return revoked


def _mark_revoked(api_key):
    """Mark ``api_key`` revoked, and with it every live deployment grant made
    from it. The grants' own keys go to the gateway when this commits."""
    from agentcc.services import deployment_grants

    with transaction.atomic():
        # A grant's row before its key's row: the lock order of deployment_grants.
        deployment_grants.lock_grant_of(api_key)
        api_key.status = AgentccAPIKey.REVOKED
        api_key.save(update_fields=["status", "updated_at"])
        deployment_grants.key_revoked(api_key)


def revoke_key(api_key):
    """
    Revoke an API key on the Go gateway and mark it locally as revoked,
    together with the deployment grants made from it.

    Django is always marked REVOKED (security-first). If the gateway is
    unreachable, ``gateway_failed`` is returned as True so the caller
    can surface a warning to the user. A 503 ``key_not_held_tombstoned``
    answer is treated as recorded (``gateway_failed=False``).

    Returns (AgentccAPIKey, gateway_failed: bool).
    """
    gateway_failed = False
    try:
        client = get_gateway_client()
        client.revoke_key(api_key.gateway_key_id)
    except GatewayClientError as exc:
        if _is_tombstoned_revocation(exc):
            logger.info(
                "gateway_revoke_tombstoned",
                key_id=api_key.gateway_key_id,
                gateway_unconfirmed=True,
                error_class=type(exc).__name__,
                error_code=exc.error_code,
            )
            _clear_orphan_gateway_key(api_key.gateway_key_id)
        else:
            logger.warning(
                "gateway_unreachable_on_revoke",
                key_id=api_key.gateway_key_id,
            )
            gateway_failed = True
    else:
        _clear_orphan_gateway_key(api_key.gateway_key_id)

    _mark_revoked(api_key)
    return api_key, gateway_failed


# --- Secret rotation (TH-14033) -------------------------------------------

# How long the secret a rotation replaced keeps working, by the grace period
# names the API and the dashboard offer.
SECRET_ROTATION_GRACE_PERIODS = {
    "none": timedelta(0),
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
DEFAULT_SECRET_ROTATION_GRACE = "24h"

# The gateway mints keys as sk-agentcc-<48 hex> and shows the first 12
# characters (internal/auth/keystore.go generateKey, keyPrefix); a rotated
# secret has the same shape, so it reads and validates like any other key.
_GATEWAY_KEY_PREFIX = "sk-agentcc-"


class SecretRotationRefused(Exception):
    """The key cannot have its secret rotated in its current state."""


# A rotated secret's display prefix shows six hex characters, not the one the
# gateway's 12-character prefix leaves after "sk-agentcc-", so the current and
# previous secret of a key can be told apart (it fits key_prefix's 20).
_ROTATED_SECRET_PREFIX_LEN = len(_GATEWAY_KEY_PREFIX) + 6


def _generate_gateway_secret(avoid_prefixes=()):
    while True:
        raw_key = _GATEWAY_KEY_PREFIX + secrets.token_hex(24)
        key_prefix = display_key_prefix(raw_key)
        if key_prefix not in avoid_prefixes:
            break
    return raw_key, key_prefix, hashlib.sha256(raw_key.encode()).hexdigest()


def _push_rotated_key(client, api_key) -> bool:
    """Push a key's current secret state to the gateway, additively.

    Returns False when the gateway could not be reached or refused it; the
    gateway's next key sync pull then loads the same state, as for a revoke
    the gateway missed.
    """
    # It runs after the rotation is committed: any failure here, not only a
    # GatewayClientError (a transport error, a 2xx that is not JSON), is the
    # gateway missing the change, never an error that loses the new secret.
    try:
        # The gateway replaces the whole key with this payload, so it carries
        # the platform's own limits too (scopes, spend budget), as a sync does.
        server_metadata = server_metadata_for_keys([api_key]).get(api_key.pk)
        client.import_keys(
            [gateway_key_payload(api_key, server_metadata=server_metadata)]
        )
    except Exception as exc:  # noqa: BLE001 - call into the gateway after the commit: logged, reported as gateway_failed
        logger.exception(
            "gateway_unreachable_on_secret_rotation",
            key_id=api_key.gateway_key_id,
            error_class=type(exc).__name__,
            error_code=getattr(exc, "error_code", None),
        )
        return False
    return True


def rotate_key_secret(api_key, grace=DEFAULT_SECRET_ROTATION_GRACE):
    """Replace a key's secret in place, keeping its ID and every setting.

    The new secret is returned once and stored only as its hash. The secret
    it replaces keeps working until the grace period ends; with no grace it
    stops at once. Rotating again while a previous secret is held drops that
    older secret immediately: at most one previous secret is kept. A
    deployment grant made from the key ends together with the secret that was
    current when it was made.

    Returns (api_key, raw_key, gateway_failed). As for a revoke, the change is
    stored even when the gateway cannot be reached; ``gateway_failed`` is then
    True and the gateway applies it on its next key sync.
    """
    if grace not in SECRET_ROTATION_GRACE_PERIODS:
        raise ValueError(f"Unknown grace period: {grace}")
    from agentcc.services import deployment_grants

    raw_key, key_prefix, key_hash = _generate_gateway_secret()
    with transaction.atomic():
        locked = (
            AgentccAPIKey.no_workspace_objects.select_for_update()
            .filter(pk=api_key.pk, deleted=False)
            .first()
        )
        if locked is None:
            raise SecretRotationRefused("API key not found")
        now = timezone.now()
        if locked.status != AgentccAPIKey.ACTIVE or (
            locked.expires_at is not None and locked.expires_at <= now
        ):
            raise SecretRotationRefused(
                "Only an active key can have its secret rotated"
            )
        if key_prefix == locked.key_prefix:
            raw_key, key_prefix, key_hash = _generate_gateway_secret(
                {locked.key_prefix}
            )
        last_rotation = locked.secret_rotated_at
        grace_period = SECRET_ROTATION_GRACE_PERIODS[grace]
        keep_previous = bool(grace_period) and bool(locked.key_hash)
        locked.previous_key_hash = locked.key_hash if keep_previous else ""
        locked.previous_key_prefix = locked.key_prefix
        locked.previous_key_expires_at = now + grace_period
        locked.key_hash = key_hash
        locked.key_prefix = key_prefix
        locked.secret_rotated_at = now
        locked.save(
            update_fields=[
                "key_hash",
                "key_prefix",
                "previous_key_hash",
                "previous_key_prefix",
                "previous_key_expires_at",
                "secret_rotated_at",
                "updated_at",
            ]
        )
        deployment_grants.secret_rotated(locked, last_rotation)
    try:
        client = get_gateway_client()
    except Exception as exc:  # noqa: BLE001 - gateway client after the commit: logged, reported as gateway_failed
        logger.exception(
            "gateway_client_unavailable_on_secret_rotation",
            key_id=locked.gateway_key_id,
            error_class=type(exc).__name__,
        )
        return locked, raw_key, True
    gateway_failed = not _push_rotated_key(client, locked)
    return locked, raw_key, gateway_failed


def end_previous_secret(api_key):
    """End a rotated key's grace period now: its previous secret stops working.

    Returns (api_key, gateway_failed). Raises SecretRotationRefused when the
    key holds no previous secret that still works.
    """
    with transaction.atomic():
        locked = (
            AgentccAPIKey.no_workspace_objects.select_for_update()
            .filter(pk=api_key.pk, deleted=False)
            .first()
        )
        if locked is None:
            raise SecretRotationRefused("API key not found")
        now = timezone.now()
        if not locked.previous_secret_active(now):
            raise SecretRotationRefused("This key has no previous secret to end")
        from agentcc.services import deployment_grants

        locked.previous_key_hash = ""
        locked.previous_key_expires_at = now
        locked.save(
            update_fields=[
                "previous_key_hash",
                "previous_key_expires_at",
                "updated_at",
            ]
        )
        # The grants made before the rotation end with the secret it replaced.
        deployment_grants.revoke_grants_of(
            locked, created_at__lt=locked.secret_rotated_at
        )
    gateway_failed = not _push_rotated_key(get_gateway_client(), locked)
    return locked, gateway_failed


def expire_previous_secrets(now=None):
    """Close the grace periods that have run out; returns how many.

    The gateway already rejects a previous secret past its expiry on its own
    clock. This clears the stored hash and writes the "grace period expired"
    audit entry, once per rotation.
    """
    from accounts.models.audit_log import AuditAction, AuditScope
    from tfc.utils.audit import log_audit

    now = now or timezone.now()
    closed = 0
    # A revoked key's secrets both stopped at the revoke: no expiry to record.
    due = AgentccAPIKey.no_workspace_objects.filter(
        deleted=False,
        status=AgentccAPIKey.ACTIVE,
        previous_key_expires_at__lte=now,
    ).exclude(previous_key_hash="")
    for key_pk in due.values_list("pk", flat=True)[:1000]:
        with transaction.atomic():
            key = (
                AgentccAPIKey.no_workspace_objects.select_for_update()
                .filter(
                    pk=key_pk,
                    deleted=False,
                    status=AgentccAPIKey.ACTIVE,
                    previous_key_expires_at__lte=now,
                )
                .exclude(previous_key_hash="")
                .first()
            )
            if key is None or key.previous_key_expires_at is None:
                continue
            key.previous_key_hash = ""
            key.save(update_fields=["previous_key_hash", "updated_at"])
            log_audit(
                organization=key.organization,
                action=AuditAction.GATEWAY_KEY_SECRET_GRACE_EXPIRED,
                scope=AuditScope.ORGANIZATION,
                target_id=key.id,
                changes={},
                metadata={
                    "key_name": key.name,
                    "key_prefix": key.key_prefix,
                    "gateway_key_id": key.gateway_key_id,
                    "previous_key_prefix": key.previous_key_prefix,
                    "previous_key_expires_at": key.previous_key_expires_at.isoformat(),
                    "actor_type": "system",
                },
                actor=None,
            )
            closed += 1
    return closed


# The gateway replica that answered did not hold the key, and wrote a durable
# revocation by key id that every replica reads when it checks a credential
# (agentcc-gateway RevokeKey, TombstoneUnheldKeyID).
KEY_NOT_HELD_TOMBSTONED = KEY_NOT_HELD_TOMBSTONED_CODE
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
        "key_name": api_key.name,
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
    A gateway that does not hold the key (404) or wrote a durable tombstone
    (503 ``key_not_held_tombstoned``, audited as not confirmed) counts as
    revoked; any other gateway error raises ``GatewayClientError`` and leaves
    the key as it was. The deployment grants made from the key are revoked too.
    """
    if api_key.gateway_key_id:
        _revoke_for_retirement(get_gateway_client(), api_key)
    # Committed before the delete: the gateway has already revoked the key, so a
    # delete that fails must not bring it or its grants back.
    _mark_revoked(api_key)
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
    Confirm gateway revocation for the keys that end with their workspace (agent
    and deployment grant keys) and mark active ones revoked locally. The
    workspace's other keys are left as they are.

    These keys of ``workspace`` are loaded in a single query and partitioned so
    active keys are processed before previously revoked keys. Previously
    revoked keys are resent when ``resend_revoked=True`` or when updated or
    created at or after ``resend_revoked_since`` (excluding ``skip_revoked_ids``).
    When ``continue_on_error=True`` (used by a workspace delete), a
    ``GatewayClientError`` on one key is audited and logged while remaining keys
    continue to be attempted and marked revoked locally. After a call that got no
    answer (no connection or a timeout) the gateway is not called again: the
    remaining active keys are only audited and marked revoked locally, and the
    gateway's next key list leaves them out. Returns how many keys were newly
    marked revoked.
    """
    all_keys = list(
        AgentccAPIKey.no_workspace_objects.filter(
            _ENDS_WITH_ITS_WORKSPACE, workspace=workspace, deleted=False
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
    no_answer = None
    revoked = 0
    for api_key in live_keys:
        if api_key.gateway_key_id:
            error = no_answer
            if error is None:
                try:
                    client = client or get_gateway_client()
                    _revoke_for_retirement(client, api_key)
                except GatewayClientError as e:
                    if not continue_on_error:
                        raise
                    error = e
                    if e.status_code is None:
                        no_answer = e
            if error is not None:
                _audit_unconfirmed_retirement(api_key, error, resend=False)
                logger.warning(
                    "workspace_delete_late_gateway_key_not_revoked",
                    workspace_id=str(workspace.id),
                    key_id=api_key.gateway_key_id,
                    status_code=error.status_code,
                )
        api_key.status = AgentccAPIKey.REVOKED
        api_key.save(update_fields=["status", "updated_at"])
        if confirmed_ids is not None:
            confirmed_ids.add(api_key.id)
        revoked += 1
    for api_key in already_revoked:
        if api_key.gateway_key_id and no_answer is None:
            try:
                client = client or get_gateway_client()
                _revoke_for_retirement(client, api_key, resend=True)
            except GatewayClientError as e:
                if not continue_on_error:
                    raise
                if e.status_code is None:
                    no_answer = e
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


_CONTROL_PLANE_KEY_SOURCE = "sync"


def _is_control_plane_gateway_entry(entry: dict) -> bool:
    """Return True only for gateway key entries owned by the control plane."""
    return isinstance(entry, dict) and entry.get("source") == _CONTROL_PLANE_KEY_SOURCE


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
            if not _is_control_plane_gateway_entry(gw_entry):
                logger.warning(
                    "sync_keys_skip_non_control_plane_orphan",
                    key_id=orphan_id,
                    source=gw_entry.get("source"),
                )
                continue
            gw_org_id = str((gw_entry.get("metadata") or {}).get("org_id", ""))
            if org_id_str and gw_org_id != org_id_str:
                continue
            local_row_qs = AgentccAPIKey.no_workspace_objects.filter(
                gateway_key_id=orphan_id
            )
            if org is not None:
                local_row_qs = local_row_qs.filter(organization=org)
            local_row = local_row_qs.first()
            if local_row is not None and _is_same_key(
                local_row, key_prefix=gw_entry.get("key_prefix", "")
            ):
                continue
            if _revoke_on_gateway(client, orphan_id):
                _clear_orphan_gateway_key(orphan_id)
                reconciled_orphan_ids.add(orphan_id)
            else:
                logger.warning("sync_keys_orphan_revoke_failed", key_id=orphan_id)

    # Pre-filter to control-plane org keys and collect their IDs.
    # Configuration-owned ("config") and other non-control-plane entries stay
    # managed in gateway configuration: sync never creates, revokes, or
    # re-homes them.
    org_gateway_keys = []
    for gk in gateway_keys:
        gateway_key_id = gk.get("id", "")
        if not gateway_key_id:
            continue
        if not _is_control_plane_gateway_entry(gk):
            logger.debug(
                "sync_keys_skip_non_control_plane_key",
                gateway_key_id=gateway_key_id,
                source=gk.get("source"),
            )
            continue
        gw_metadata = gk.get("metadata") or {}
        gw_org_id = gw_metadata.get("org_id", "")
        if org_id_str and gw_org_id != org_id_str:
            continue
        org_gateway_keys.append(gk)

    # Bulk-fetch all local keys in one query instead of N+1
    all_gw_ids = [gk["id"] for gk in org_gateway_keys if gk.get("id")]
    existing_qs = AgentccAPIKey.no_workspace_objects.filter(
        gateway_key_id__in=all_gw_ids,
    )
    if org is not None:
        existing_qs = existing_qs.filter(organization=org)
    existing_keys = {k.gateway_key_id: k for k in existing_qs}
    ended_with_workspace = set(
        existing_qs.filter(
            _ENDS_WITH_ITS_WORKSPACE, workspace__is_active=False
        ).values_list("pk", flat=True)
    )
    # Keys deleted in Django stay deleted: Sync never stores them again.
    deleted_qs = AgentccAPIKey._base_manager.filter(
        gateway_key_id__in=all_gw_ids, deleted=True
    )
    if org is not None:
        deleted_qs = deleted_qs.filter(organization=org)
    deleted_keys_by_id: dict[str, list[AgentccAPIKey]] = {}
    for row in deleted_qs:
        deleted_keys_by_id.setdefault(row.gateway_key_id, []).append(row)

    for gk in org_gateway_keys:
        gateway_key_id = gk.get("id", "")
        if gateway_key_id in reconciled_orphan_ids:
            continue
        local_key = existing_keys.get(gateway_key_id)
        if local_key is None and gateway_key_id in orphan_ids:
            continue

        gateway_key_ids.add(gateway_key_id)
        org_key_count += 1

        if local_key and org and local_key.organization_id != org.id:
            # A stored key of another organization is left as it is.
            logger.warning("sync_keys_other_org_key", gateway_key_id=gateway_key_id)
            continue

        gk_org_id = str((gk.get("metadata") or {}).get("org_id", ""))
        if (
            local_key is not None
            and gk_org_id
            and str(local_key.organization_id) != gk_org_id
        ):
            logger.warning(
                "sync_keys_id_collision",
                gateway_key_id=gateway_key_id,
                hint="gateway key organization does not match local key",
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
            # Django is source of truth. Only sync Go→Django if the
            # gateway revoked a key that Django still considers active
            # (gateway-initiated revoke). Never un-revoke: if Django
            # says REVOKED, keep it REVOKED regardless of Go state.
            if local_key.status == AgentccAPIKey.ACTIVE and gw_status == "revoked":
                _mark_revoked(local_key)
            elif (
                local_key.status == AgentccAPIKey.ACTIVE
                and local_key.pk in ended_with_workspace
            ):
                # An agent or grant key of a deleted workspace: it is revoked on
                # the gateway and never pushed back. Unconfirmed, it stays for the
                # next sync.
                if _revoke_on_gateway(client, gateway_key_id):
                    _mark_revoked(local_key)
            elif local_key.status == AgentccAPIKey.REVOKED and gw_status == "active":
                # A revoke the gateway missed (it was unreachable at the time).
                _revoke_on_gateway(client, gateway_key_id)
            elif (
                local_key.status == AgentccAPIKey.ACTIVE
                and local_key.key_hash
                and local_key.secret_rotated_at is not None
            ):
                # A rotated key is pushed again on every sync, so a rotation
                # the gateway missed reaches it. Comparing display prefixes
                # cannot tell: two secrets can share one. The push is
                # additive and idempotent.
                _push_rotated_key(client, local_key)
            gw_expires_at = _gateway_expires_at(gk)
            if (
                local_key.status == AgentccAPIKey.ACTIVE
                and gw_expires_at is not None
                and (
                    local_key.expires_at is None or gw_expires_at < local_key.expires_at
                )
            ):
                local_key.expires_at = gw_expires_at
                local_key.save(update_fields=["expires_at", "updated_at"])
        elif any(
            (
                org is not None
                or str(row.organization_id)
                == str((gk.get("metadata") or {}).get("org_id", ""))
            )
            and _is_same_key(row, key_prefix=gk.get("key_prefix", ""))
            for row in deleted_keys_by_id.get(gateway_key_id, [])
        ):
            # Deleted in Django: revoke it on the gateway if still active.
            if gk.get("status", "active") != "revoked":
                _revoke_on_gateway(client, gateway_key_id)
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

            try:
                with transaction.atomic():
                    AgentccAPIKey.no_workspace_objects.update_or_create(
                        gateway_key_id=gateway_key_id,
                        organization=gw_org,
                        defaults={
                            "key_prefix": gk.get("key_prefix", ""),
                            "name": gk.get("name", ""),
                            "owner": gk.get("owner", ""),
                            "status": (
                                AgentccAPIKey.ACTIVE
                                if gk.get("status") != "revoked"
                                else AgentccAPIKey.REVOKED
                            ),
                            "allowed_models": gk.get("allowed_models") or [],
                            "allowed_providers": gk.get("allowed_providers") or [],
                            "metadata": _adopted_key_metadata(gk),
                            "metadata_enforcement": gk.get("metadata_enforcement")
                            or "off",
                            # The row records the key's expiry as the gateway holds it.
                            "expires_at": _gateway_expires_at(gk),
                            "deleted": False,
                        },
                    )
            except IntegrityError:
                logger.warning(
                    "sync_keys_id_collision",
                    gateway_key_id=gateway_key_id,
                    hint="gateway key ID already belongs to another organization",
                )
                continue

    return org_key_count + _restore_missing_keys(client, org, gateway_key_ids)


def _adopted_key_metadata(gateway_key):
    """The metadata to store for a key only the gateway holds, with the IP
    addresses it is limited to: the row is what the gateway is sent later."""
    metadata = dict(gateway_key.get("metadata") or {})
    metadata.pop(PLATFORM_ALLOWED_IPS, None)
    allowed_ips = gateway_key.get("allowed_ips")
    if allowed_ips:
        metadata[PLATFORM_ALLOWED_IPS] = list(allowed_ips)
    return metadata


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
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, UTC)
    return parsed


def _restore_missing_keys(client, org, gateway_key_ids):
    """Push the keys the gateway should hold but lacks (e.g. after a restart
    without startup sync) and return how many it loaded."""
    missing_keys = list(
        gateway_loadable_keys(org).exclude(gateway_key_id__in=gateway_key_ids)
    )
    server_meta = server_metadata_for_keys(missing_keys)
    payload_by_pk = [
        (key.pk, gateway_key_payload(key, server_metadata=server_meta.get(key.pk)))
        for key in missing_keys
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
    if not payload_by_pk:
        return 0

    # Re-check live IDs immediately before import_keys to narrow the race
    # window where a key deleted or revoked while building payloads is restored.
    still_live_pks = set(
        gateway_loadable_keys(org)
        .filter(pk__in=[pk for pk, _ in payload_by_pk])
        .values_list("pk", flat=True)
    )
    payload = [item for pk, item in payload_by_pk if pk in still_live_pks]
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

GATEWAY_KEY_SCHEME = "pk-"


def display_key_prefix(raw_key: str) -> str:
    """Non-secret display prefix for a newly generated raw gateway key.

    Preserves six random characters after the key scheme prefix (e.g.
    ``sk-agentcc-abcdef...`` or ``pk-abcdef...``) within ``key_prefix``'s
    20-character column limit so a key row can be matched to its secret.
    """
    if not raw_key:
        return ""
    if raw_key.startswith(_GATEWAY_KEY_PREFIX):
        return raw_key[:_ROTATED_SECRET_PREFIX_LEN] + "..."
    if raw_key.startswith(GATEWAY_KEY_SCHEME):
        return raw_key[: len(GATEWAY_KEY_SCHEME) + 6] + "..."
    return raw_key[:12]


def bound_key_metadata(metadata, organization_id):
    """Key metadata as the gateway may hold it, bound to ``organization_id``.

    org_id is always the key's own organization, never a stored or supplied
    value, and the other reserved entries are dropped: the gateway reads them
    as authority, so none may come from a tenant, including metadata stored
    before they were rejected.
    """
    return platform_key_metadata(
        metadata if isinstance(metadata, dict) else {},
        organization_id,
    )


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
