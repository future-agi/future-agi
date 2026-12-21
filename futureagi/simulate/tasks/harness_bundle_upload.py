"""Clean up expired, unreferenced hosted harness bundle uploads."""

from __future__ import annotations

import structlog

from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=300, max_retries=0, queue="default")
def cleanup_unused_uploaded_bundles() -> dict[str, int]:
    """Remove expired, unreferenced bundle upload index objects from object storage."""
    from simulate.services.harness_bundle_upload import (
        cleanup_unused_uploaded_bundles as run_cleanup,
    )

    stats = run_cleanup()
    if stats["deleted"] or stats["errors"]:
        logger.info("harness_bundle_uploads_cleaned", **stats)
    return stats
