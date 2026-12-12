"""F32 (New dataset > Upload a file): which reader stores a local-file upload.

The reader is on unless turned off, read at call time. A deployment turns it
off with the env var DSX_PREVIEWED_JSON_UPLOAD_ENABLED (the Django setting of
the same name parses it): only an explicit true keeps it on once the env var
holds a value; a blank one counts as unset. A caller that overrides the setting (override_settings, as tests do)
decides with an explicit True. With neither, it is on.

OFF, nothing changes: create-from-local-file validates every file with
FileProcessor, and the file worker stores it with FileProcessor and column
types inferred from its frame, as before.

ON admits one new reader. A .json or .jsonl file sent to the HTTP route by a
signed-in user from the Upload dialog (source "build", no API key) is read
with services/file_import_json.py, so the dataset stores exactly the rows,
columns, types and values the dialog previewed. The route records that
admission in the new dataset's dataset_config (READER_KEY); only the server
writes it. The worker follows that record, never the file name alone:

- no record (SDK service uploads, API-key and SDK-source uploads, plain CSV
  and spreadsheets, anything queued while OFF or before F32): FileProcessor,
  even while ON, provided no enabled transforms were persisted;
- PREVIEWED_JSON while ON: the previewed JSON reader;
- PREVIEWED_TRANSFORMS while ON: CSV/JSON/JSONL with validated, enabled
  transforms persisted under OPTIONS_KEY; admission and worker use the same reader;
- invalid options, any record while OFF, or an unknown one: refused before the file is
  downloaded or parsed. The upload fails with HELD_MESSAGE, stores no table
  and is not retried.

Turn it on with the env var on the tasks_l workers first, then the API
(each with a restart); turn it off in the reverse order. No rebuild.
"""

import os

from django.conf import UserSettingsHolder, settings

from model_hub.models.choices import DatasetSourceChoices
from model_hub.services import file_import_json
from model_hub.services.file_import_transforms import (
    OPTIONS_KEY,
    read_csv_import,
    validate_import_options,
)

SETTING = "DSX_PREVIEWED_JSON_UPLOAD_ENABLED"
READER_KEY = "file_import_reader"
PREVIEWED_JSON = "previewed_json_v1"
PREVIEWED_TRANSFORMS = "previewed_transforms_v1"
UNSUPPORTED_TRANSFORMS = (
    "Import transforms require an enabled Upload dialog reader and a CSV, JSON "
    "or JSONL file. They are not supported for legacy or SDK uploads."
)
HELD_MESSAGE = "This upload can't be imported right now. Upload the file again."


def _overridden() -> bool:
    """Whether a caller set or removed the setting with override_settings; the
    settings module's own value is never an override."""
    holder = getattr(settings, "_wrapped", None)
    while isinstance(holder, UserSettingsHolder):
        if SETTING in holder.__dict__ or SETTING in holder.__dict__.get("_deleted", ()):
            return True
        holder = holder.default_settings
    return False


def previewed_json_enabled() -> bool:
    if os.environ.get(SETTING, "").strip() or _overridden():
        return getattr(settings, SETTING, False) is True
    return True


def _api_key_request(request) -> bool:
    # APIKeyAuthentication sets org_api_key; this view already reports any
    # X-Api-Key request as an SDK create.
    return (
        getattr(request, "org_api_key", None) is not None
        or request.headers.get("X-Api-Key") is not None
    )


def upload_reader(request, filename, source, import_options=None):
    """Admit a previewed reader, or retain FileProcessor for legacy uploads."""
    options = validate_import_options({} if import_options is None else import_options)
    eligible = (
        previewed_json_enabled()
        and source == DatasetSourceChoices.BUILD.value
        and not _api_key_request(request)
    )
    json_file = file_import_json.json_lines_mode(filename) is not None
    if any(options.values()):
        csv_file = os.path.splitext(str(filename or "").lower())[1] == ".csv"
        if not eligible or not (json_file or csv_file):
            raise ValueError(UNSUPPORTED_TRANSFORMS)
        return PREVIEWED_TRANSFORMS
    return PREVIEWED_JSON if eligible and json_file else None


def worker_reader(dataset_config):
    """Validate persisted options and admission before any download or writes."""
    config = dataset_config or {}
    record = config.get(READER_KEY)
    try:
        options = validate_import_options(config.get(OPTIONS_KEY, {}))
    except ValueError as exc:
        return None, str(exc)
    transforms = any(options.values())
    if transforms != (record == PREVIEWED_TRANSFORMS):
        return None, HELD_MESSAGE
    if record is None:
        return None, None
    if record in (PREVIEWED_JSON, PREVIEWED_TRANSFORMS) and previewed_json_enabled():
        return record, None
    return None, HELD_MESSAGE


def read_previewed_json(file_obj, filename, import_options=None):
    """Shared admission/worker reader, gated before parsing.

    JSON/JSONL retain the existing preview reader. CSV is admitted here only
    for explicit transforms; all other legacy readers remain unchanged.
    """
    if not previewed_json_enabled():
        return None, None, HELD_MESSAGE
    try:
        options = validate_import_options(
            {} if import_options is None else import_options
        )
        lines = file_import_json.json_lines_mode(filename)
        if lines is not None:
            imported = file_import_json.read_json_import(file_obj, lines, options)
        elif os.path.splitext(str(filename or "").lower())[1] == ".csv" and any(
            options.values()
        ):
            imported = read_csv_import(file_obj, options)
        else:
            return None, None, HELD_MESSAGE
    except ValueError as exc:
        return None, None, str(exc)
    return imported.frame, imported.data_types, None
