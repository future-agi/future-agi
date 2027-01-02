"""Admission guard for consumers of file imports, after tenant lookup.

Only active tracked uploads need to wait. Preserved data from a failed
import and older datasets without tracking IDs remain available to copy.
"""

from model_hub.services.file_import_state import (
    ACTIVE_FILE_IMPORT_STATUSES,
    is_tracked_file_import,
    refresh_file_import_status,
)
from tfc.utils.general_methods import GeneralMethods

PROCESSING_IMPORT_STATES = set(ACTIVE_FILE_IMPORT_STATUSES)


def dataset_import_refusal(dataset):
    config = dataset.dataset_config if isinstance(dataset.dataset_config, dict) else {}
    if not is_tracked_file_import(config):
        return None
    state = config.get("file_processing_status")
    if state in PROCESSING_IMPORT_STATES:
        config = refresh_file_import_status(dataset)
        state = config.get("file_processing_status")
    if state in PROCESSING_IMPORT_STATES:
        response = GeneralMethods().custom_error_response(
            409,
            "Dataset import is still processing. Try again after it completes.",
            code="dataset_processing",
        )
        response["Retry-After"] = "2"
        return response
    return None
