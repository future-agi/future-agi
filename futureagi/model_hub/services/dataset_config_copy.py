"""Settings shared by dataset copies and experiment snapshots."""

from copy import deepcopy
from typing import Any


def copy_dataset_config(config: object) -> dict[str, Any]:
    """Copy settings without carrying over import or media jobs."""
    if not isinstance(config, dict):
        return {}

    copied: dict[str, Any] = {}
    has_file_import = False
    for key, value in config.items():
        if isinstance(key, str) and key.startswith("file_processing_"):
            has_file_import = True
            continue
        if isinstance(key, str) and key.startswith("file_media_dispatch_"):
            continue
        copied[key] = deepcopy(value)

    # The saved rows are ready, even if the source import failed.
    if has_file_import:
        copied["file_processing_status"] = "completed"
    return copied


def is_tracked_file_import_config(config: object) -> bool:
    """Queued uploads can have a workflow ID before the first attempt starts."""
    if not isinstance(config, dict):
        return False
    for key in ("file_processing_attempt_id", "file_processing_workflow_id"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


def active_file_import_refusal(dataset):
    """Block a copy only while a tracked import is still active."""
    if not is_tracked_file_import_config(dataset.dataset_config):
        return None

    from model_hub.services.file_import_state import ACTIVE_FILE_IMPORT_STATUSES

    config = dataset.dataset_config if isinstance(dataset.dataset_config, dict) else {}
    state = config.get("file_processing_status")
    if not isinstance(state, str) or state not in ACTIVE_FILE_IMPORT_STATUSES:
        return None

    from model_hub.views.utils.dataset_readiness import dataset_import_refusal

    # Reconciliation can mark a stopped workflow as failed. Copies may proceed.
    refusal = dataset_import_refusal(dataset)
    if refusal is not None and refusal.data.get("code") == "dataset_processing":
        return refusal
    return None
