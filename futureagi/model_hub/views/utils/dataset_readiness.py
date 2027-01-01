"""Admission guard for consumers of file imports, after tenant lookup.

Atomic publication prevents partial rows. This additionally prevents an empty
export/copy/run of the queued shell before publication (and reads straddling the
commit). Non-file datasets keep their existing behavior.
"""

from model_hub.services.file_import_state import (
    ACTIVE_FILE_IMPORT_STATUSES,
    refresh_file_import_status,
)
from tfc.utils.general_methods import GeneralMethods

PROCESSING_IMPORT_STATES = set(ACTIVE_FILE_IMPORT_STATUSES)


def dataset_import_refusal(dataset):
    config = dataset.dataset_config if isinstance(dataset.dataset_config, dict) else {}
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
    if state == "failed":
        return GeneralMethods().custom_error_response(
            409,
            "Dataset import failed. Upload the file again before using this dataset.",
            code="dataset_import_failed",
        )
    return None
