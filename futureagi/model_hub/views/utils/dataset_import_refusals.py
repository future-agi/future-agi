"""Refusals for a dataset file import: unsupported type, too large, bad mapping.

Each keeps the route's legacy 400 body (status, type, code, detail, message,
result) byte for byte and adds the refusal envelope under ``error``. The
cause names the allowed types or the size limit, never a file name, a column
name or a server path; the next step is plain text.
"""

import os

from rest_framework import status
from rest_framework.response import Response

from model_hub.utils.file_reader import FileProcessor
from tfc.utils.general_methods import GeneralMethods

try:
    from tfc.utils.refusals import refusal_response
except ImportError:
    from model_hub._compat.refusals import refusal_response

_gm = GeneralMethods()

UNSUPPORTED_FILE = "DATASET_IMPORT_UNSUPPORTED_FILE"
TOO_LARGE = "DATASET_IMPORT_TOO_LARGE"
MAPPING_INVALID = "DATASET_IMPORT_MAPPING_INVALID"

_ALLOWED = ", ".join(sorted(FileProcessor.SUPPORTED_EXTENSIONS))


def is_supported_import_file(file_name) -> bool:
    """The same extension check the file reader applies."""
    if not isinstance(file_name, str) or not file_name:
        return False
    return os.path.splitext(file_name.lower())[1] in FileProcessor.SUPPORTED_EXTENSIONS


def _refusal(legacy_message, *, kind, code, cause, next_step) -> Response:
    legacy = _gm.bad_request(legacy_message).data
    return refusal_response(
        kind=kind,
        code=code,
        cause=cause,
        next=next_step,
        status=status.HTTP_400_BAD_REQUEST,
        legacy=legacy,
    )


def unsupported_file_refusal(legacy_message) -> Response:
    return _refusal(
        legacy_message,
        kind="input",
        code=UNSUPPORTED_FILE,
        cause=f"The file was not imported because its type is not one of {_ALLOWED}.",
        next_step="Save the data as CSV, XLSX, JSON or JSONL and upload it again.",
    )


def too_large_refusal(legacy_message, limit_mb) -> Response:
    return _refusal(
        legacy_message,
        kind="limit",
        code=TOO_LARGE,
        cause=(
            "The file was not imported because it is larger than the "
            f"{int(limit_mb)} MB import limit."
        ),
        next_step=f"Split the data into files under {int(limit_mb)} MB and import each one.",
    )


def mapping_invalid_refusal(legacy_message) -> Response:
    return _refusal(
        legacy_message,
        kind="input",
        code=MAPPING_INVALID,
        cause=(
            "The file was not imported because the column mapping does not match "
            "the columns in the file."
        ),
        next_step=(
            "Map only columns from the file's header row and keep at least one "
            "Input, Expected, Metadata or ID column, then upload again."
        ),
    )
