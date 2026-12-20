"""Organization erasure cleanup for simulation environment object storage.

Soft-deleting a harness environment leaves its stored objects intact. Only
hard-erasing the owning organization (via ``hard_erase_organization`` or
``Organization.delete()``) removes the organization's stored environment
archives, bundles, and customization workspaces after the database transaction
commits.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from minio.error import S3Error

from tfc.utils.storage_client import get_storage_client

logger = logging.getLogger(__name__)

# Object-key roots in UPLOAD_BUCKET_NAME where environment artifacts are stored
# under ``<prefix><organization_id>/...``.
ENVIRONMENT_STORAGE_PREFIXES: tuple[str, ...] = (
    "harness-customizations/",
    "harness-environments/",
    "harness-suites/",
    "harness-authoring/",
    "harness-assembled/",
    "harness-sealed/",
    "harness-bundles/",
    "harness-bundle-uploads/",
)

_MISSING_OBJECT_CODES = frozenset({"NoSuchBucket", "NoSuchKey"})


def organization_environment_prefixes(organization_id: object) -> tuple[str, ...]:
    """Return the per-organization object-key prefixes for environment storage."""
    org_key = str(organization_id or "").strip()
    if not org_key:
        return ()
    return tuple(f"{prefix}{org_key}/" for prefix in ENVIRONMENT_STORAGE_PREFIXES)


def purge_organization_environment_storage(organization_id: object) -> int:
    """Delete all stored environment objects belonging to ``organization_id``.

    Returns the number of removed objects. Storage errors are logged and do not
    propagate into post-commit hooks.
    """
    prefixes = organization_environment_prefixes(organization_id)
    if not prefixes:
        return 0

    bucket = getattr(settings, "UPLOAD_BUCKET_NAME", None)
    if not bucket:
        return 0

    try:
        client = get_storage_client()
    except Exception:  # noqa: BLE001 - never raise into post-commit callback
        logger.warning(
            "simulate_environment_erasure_client_unavailable organization_id=%s",
            organization_id,
            exc_info=True,
        )
        return 0

    removed = 0
    for prefix in prefixes:
        try:
            objects = list(client.list_objects(bucket, prefix=prefix, recursive=True))
        except S3Error as exc:
            if exc.code in _MISSING_OBJECT_CODES:
                continue
            logger.warning(
                "simulate_environment_erasure_list_failed organization_id=%s prefix=%s code=%s",
                organization_id,
                prefix,
                exc.code,
            )
            continue
        except Exception:  # noqa: BLE001 - continue purging remaining prefixes
            logger.warning(
                "simulate_environment_erasure_list_failed organization_id=%s prefix=%s",
                organization_id,
                prefix,
                exc_info=True,
            )
            continue

        for item in objects:
            object_name = getattr(item, "object_name", None)
            if not isinstance(object_name, str) or not object_name.startswith(prefix):
                continue
            try:
                client.remove_object(bucket, object_name)
                removed += 1
            except S3Error as exc:
                if exc.code in _MISSING_OBJECT_CODES:
                    continue
                logger.warning(
                    "simulate_environment_erasure_remove_failed organization_id=%s key=%s code=%s",
                    organization_id,
                    object_name,
                    exc.code,
                )
            except Exception:  # noqa: BLE001 - continue removing remaining objects
                logger.warning(
                    "simulate_environment_erasure_remove_failed organization_id=%s key=%s",
                    organization_id,
                    object_name,
                    exc_info=True,
                )
    return removed


@receiver(
    pre_delete,
    sender="accounts.Organization",
    dispatch_uid="simulate_erase_organization_environment_storage",
)
def erase_organization_environment_storage(sender, instance, using, **kwargs) -> None:
    """Schedule post-commit removal of environment storage when an org is erased."""
    org_id = getattr(instance, "pk", None)
    if not org_id:
        return
    transaction.on_commit(
        lambda: purge_organization_environment_storage(org_id),
        using=using,
    )
