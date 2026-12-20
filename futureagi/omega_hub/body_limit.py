"""Request-body caps for every Hub route (HUB-17) and three model-hub file uploads, enforced before
any byte of the body is read.

Production serves Django through ASGI (granian, `tfc/asgi.py`). Django's `ASGIHandler.read_body`
spools the whole body into a `SpooledTemporaryFile` whose in-memory size is
`FILE_UPLOAD_MAX_MEMORY_SIZE` (1 GB in `tfc/settings`) before any middleware or view runs, so a check
inside a view comes too late: the worker has already buffered the upload. `HubBodyLimit` wraps the
Django ASGI app and answers 413 from the request headers alone; a body sent without a length is
counted as it arrives and cut off at the cap. `refuse_oversized` repeats the header check for WSGI
and the Django test client, where the body is read lazily.

The caps are the largest body each route can legitimately need:
- a submission is a bundle of at most `intake.MAX_RAW_BYTES` (2 MiB) plus the multipart envelope and
  its text fields;
- an avatar is at most 256 KiB (`PublisherAvatarView`);
- a checker result carries four parts of at most 8 MiB each (`checker_views.MAX_PART`);
- every other Hub route takes a small JSON object;
- the dataset file import (`CreateDatasetFromLocalFileView`) takes one file of at most
  `file_import_limits.MAX_IMPORT_FILE_BYTES` plus `UPLOAD_ENVELOPE` for the multipart boundaries,
  part headers and its text fields (dataset name, import options). The view's own size check runs
  only after the body is spooled;
- adding rows from a file (`AddRowsFromFile`) takes one file of at most
  `file_import_limits.MAX_FILE_SIZE_BYTES` plus `UPLOAD_ENVELOPE` (the file and a dataset id);
- a ground truth upload (`GroundTruthUploadView`) takes one file of at most
  `file_import_limits.MAX_GROUND_TRUTH_FILE_BYTES` plus `UPLOAD_ENVELOPE` (the file, name,
  description and mappings). Its JSON mode shares the route and so the same cap.
The views keep their own size checks. Every other path passes through untouched.
"""

from __future__ import annotations

import json
import re

from model_hub.constants import MAX_FILE_SIZE_BYTES, MAX_FILE_SIZE_MB
from model_hub.utils.ground_truth_parser import (
    MAX_FILE_SIZE_BYTES as MAX_GROUND_TRUTH_FILE_BYTES,
)

MAX_IMPORT_FILE_BYTES = MAX_FILE_SIZE_BYTES

KIB = 1024
MIB = 1024 * KIB
PREFIX = "/omega-hub/"

SUBMISSION_LIMIT = 2 * MIB + 512 * KIB
AVATAR_LIMIT = 256 * KIB + 64 * KIB
CHECKER_RESULT_LIMIT = 4 * 8 * MIB + MIB
DEFAULT_LIMIT = 1 * MIB
# Room for the multipart envelope and the import's small text fields around the file itself.
UPLOAD_ENVELOPE = 1 * MIB
UPLOAD_LIMIT = MAX_IMPORT_FILE_BYTES + UPLOAD_ENVELOPE
UPLOAD_CODE = "FILE_SIZE_EXCEEDS_LIMIT"
ADD_ROWS_LIMIT = MAX_FILE_SIZE_BYTES + UPLOAD_ENVELOPE
GROUND_TRUTH_LIMIT = MAX_GROUND_TRUTH_FILE_BYTES + UPLOAD_ENVELOPE
# The exact mounted path: `model-hub/` (tfc/urls.py) + `develops/create-dataset-from-local-file/`.
_UPLOAD_ROUTE = re.compile(r"^/model-hub/develops/create-dataset-from-local-file/?$")
# Django's `uuid` path converter.
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

# Uploads outside the Hub, each on its exact mounted path (`model-hub/` in tfc/urls.py plus the
# model_hub/urls.py route): (route, cap, code, the view's own size message; None = err_dict text).
_UPLOAD_ROUTES = (
    (_UPLOAD_ROUTE, UPLOAD_LIMIT, UPLOAD_CODE, None),
    (
        re.compile(r"^/model-hub/develops/add_rows_from_file/?$"),
        ADD_ROWS_LIMIT,
        UPLOAD_CODE,
        f"File size exceeds the {MAX_FILE_SIZE_MB} MB limit",
    ),
    (
        re.compile(rf"^/model-hub/eval-templates/{_UUID}/ground-truth/upload/?$"),
        GROUND_TRUTH_LIMIT,
        UPLOAD_CODE,
        f"File exceeds maximum size of {MAX_GROUND_TRUTH_FILE_BYTES // MIB}MB.",
    ),
)

_ROUTES = (
    (
        re.compile(r"^/omega-hub/v1/submissions/?$"),
        SUBMISSION_LIMIT,
        "OMEGA_HUB_BUNDLE_TOO_LARGE",
    ),
    (
        re.compile(r"^/omega-hub/v1/publishers/[^/]+/avatar/?$"),
        AVATAR_LIMIT,
        "OMEGA_HUB_BODY_TOO_LARGE",
    ),
    (
        re.compile(r"^/omega-hub/internal/checker/jobs/[^/]+/result/?$"),
        CHECKER_RESULT_LIMIT,
        "OMEGA_HUB_BODY_TOO_LARGE",
    ),
)


def _rule_for(path: str) -> tuple[int, str, str | None] | None:
    """(cap in bytes, error code, message or None) for a capped path, None when it passes through."""
    for pattern, limit, code, message in _UPLOAD_ROUTES:
        if pattern.match(path):
            return limit, code, message
    if not path.startswith(PREFIX):
        return None
    for pattern, limit, code in _ROUTES:
        if pattern.match(path):
            return limit, code, None
    return DEFAULT_LIMIT, "OMEGA_HUB_BODY_TOO_LARGE", None


def limit_for(path: str) -> tuple[int, str] | None:
    """(cap in bytes, error code) for a capped path, or None for a path that passes through."""
    rule = _rule_for(path)
    return None if rule is None else rule[:2]


def declared_length(value) -> int | None:
    """The Content-Length as an int, None when absent; a malformed value counts as too large."""
    if value in (None, b"", ""):
        return None
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    value = value.strip()
    if not value.isdigit():
        return -1
    return int(value)


def _too_large(length: int | None, limit: int) -> bool:
    return length is not None and (length < 0 or length > limit)


def _message(code: str, message: str | None = None) -> str | None:
    """A route's own copy, else the import's err_dict copy with its size in MB; Hub codes use
    their err_dict text as is."""
    if message is not None or code != UPLOAD_CODE:
        return message
    from tfc.utils.error_codes import get_error_message

    return str(get_error_message(UPLOAD_CODE)).format(MAX_IMPORT_FILE_BYTES // MIB)


def _error_bytes(code: str, message: str | None = None) -> bytes:
    from omega_hub.errors import error_body

    return json.dumps(error_body(code, _message(code, message))).encode("utf-8")


async def _send_413(send, code: str, message: str | None = None) -> None:
    payload = _error_bytes(code, message)
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("ascii")),
                (b"x-content-type-options", b"nosniff"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


class HubBodyLimit:
    """ASGI middleware: capped requests over their cap get 413 before the body is read; others pass."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        rule = _rule_for(scope.get("path", ""))
        if rule is None:
            return await self.app(scope, receive, send)
        limit, code, message = rule
        headers = dict(scope.get("headers") or ())
        if _too_large(declared_length(headers.get(b"content-length")), limit):
            return await _send_413(send, code, message)

        seen = 0
        cut = False

        async def counted_receive():
            nonlocal seen, cut
            message = await receive()
            if message.get("type") == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    # Django's read_body takes a disconnect as RequestAborted and answers nothing,
                    # which frees what it spooled; the 413 is sent below.
                    cut = True
                    return {"type": "http.disconnect"}
            return message

        await self.app(scope, counted_receive, send)
        if cut:
            await _send_413(send, code, message)


def refuse_oversized(request) -> None:
    """The same cap for a WSGI request, from its headers, before `request.data` is touched."""
    from omega_hub.errors import HubError

    rule = limit_for(request.path)
    if rule is None:
        return
    limit, code = rule
    if _too_large(declared_length(request.META.get("CONTENT_LENGTH")), limit):
        raise HubError(code, 413)
