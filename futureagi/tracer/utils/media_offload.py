"""Offload base64 media out of span input/output at ingest.

Data URIs (``data:<type>;base64,...``) of an allowlisted type at or above a
size threshold, and at most MAX_MEDIA_BYTES, are decoded, stored once per
``(project, sha256, type)`` in a private bucket (signed reads only, see
``PrivateMediaDestination``) and replaced by a stable reference token
``@@@fi-media:<id>:<mime>:<size>@@@``. At most MAX_ITEMS_PER_SPAN values per
call are offloaded; the rest stay inline. Media bytes, data URIs and signed
URLs are never logged.

Offload is ON unless a project opts out (``media_offload_enabled`` set to
false in its metadata), and never happens for a project with PII redaction on
(any mode).

Offload also needs object storage: it is off when STORAGE_BACKEND is not s3 or
minio. ``media_offload_enabled`` is a project setting (``update_project_name``
writes it as a boolean).

Every consumer of span data resolves a token back to a data URI server-side
with ``resolve_media`` (same project only, a size cap, a placeholder for a
missing object, never an exception): evaluation inputs (the span, trace and
session eval paths in tracer/utils/eval.py, before evaluations/engine/
preprocessing.py sees them, and the eval playground span context), dataset
add-from-trace, exports (bulk and scheduled jobs, bounded CSV), the
public query API serializers, shared trace links (privacy off) and the AI
tools span reader. A response that carries many records shares one ResolveBudget
across all of them.

Turning on PII redaction (any mode, hide_io included) stops serving through
the endpoint at once and enqueues ``purge_project_media`` for the project
(``tracer.tasks.media_purge``): chunked, idempotent and resumable, it removes
each stored object and then soft deletes its row, and logs counts only. A
project hard delete removes the objects of all its rows, soft-deleted ones
included, through the ObserveMedia ``post_delete`` receiver.

The fi-collector (Go OTLP) path applies the same rules before its ClickHouse
write (fi-collector/pkg/mediaoffload) and stores each media through the
internal route ``tracer/internal/observe-media/`` (``store_collector_media``),
so both ingest routes share one row, object and token per media.
"""

import base64
import binascii
import hashlib
import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import structlog
from django.db import IntegrityError, transaction

logger = structlog.get_logger(__name__)

DEFAULT_MIN_BYTES = 4096
MAX_MEDIA_BYTES = 10 * 1024 * 1024
MAX_ITEMS_PER_SPAN = 20
OPT_IN_KEY = "media_offload_enabled"
# The only types stored: no svg, html or other active content.
ALLOWED_MIME_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "audio/wav": "wav",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "video/mp4": "mp4",
    "video/webm": "webm",
}
# Decoded bytes one resolve_media call inlines in total (one span, one export
# row, one API record); media past it becomes a placeholder. Every single
# item fits (ingest stores at most MAX_MEDIA_BYTES per item), and a span with
# several large items keeps them.
MAX_RESOLVED_BYTES = 4 * MAX_MEDIA_BYTES
# Decoded bytes one RESPONSE (a page of API records, a CSV page, an export
# batch) inlines across all its records, through one shared ResolveBudget.
MAX_RESPONSE_RESOLVED_BYTES = 32 * 1024 * 1024
MEDIA_UNAVAILABLE = "[media unavailable]"
DEFAULT_URL_TTL_SECONDS = 300
MAX_URL_TTL_SECONDS = 3600
KEY_PREFIX = "observe-media"

_DATA_URI = re.compile(
    r"data:((?:image|audio|video)/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=]+)"
)
# A token anywhere in a string (inside markdown, JSON text, a longer value).
_REF_ANYWHERE = re.compile(
    r"@@@fi-media:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r":([A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+):(\d+)@@@"
)
_REF = re.compile(
    r"^@@@fi-media:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r":([A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+):(\d+)@@@$"
)


def media_url_ttl_seconds() -> int:
    """Signed URL lifetime: OBSERVE_MEDIA_URL_TTL_SECONDS, default 300, max 3600."""
    try:
        value = int(os.getenv("OBSERVE_MEDIA_URL_TTL_SECONDS", ""))
    except ValueError:
        return DEFAULT_URL_TTL_SECONDS
    if value <= 0:
        return DEFAULT_URL_TTL_SECONDS
    return min(value, MAX_URL_TTL_SECONDS)


def make_media_ref(media) -> str:
    return f"@@@fi-media:{media.id}:{media.mime_type}:{media.size_bytes}@@@"


def parse_media_ref(token: Any) -> dict | None:
    match = _REF.match(token) if isinstance(token, str) else None
    if not match:
        return None
    return {
        "id": match.group(1),
        "mime_type": match.group(2),
        "size_bytes": int(match.group(3)),
    }


def _is_inline_type(mime_type: str) -> bool:
    return mime_type.startswith("image/")


class ResolveBudget:
    """Decoded bytes left to inline, shared by every ``resolve_media`` call
    of one response; media past it becomes a placeholder."""

    def __init__(self, total: int | None = None):
        self.remaining = MAX_RESPONSE_RESOLVED_BYTES if total is None else total


def _object_storage_configured() -> bool:
    from django.conf import settings

    return getattr(settings, "STORAGE_BACKEND", None) in ("s3", "minio")


def project_offload_enabled(project) -> bool:
    """On unless the project opts out (``media_offload_enabled`` is the boolean
    false), never with PII redaction of any mode on (it does not scan media),
    and never without S3 or MinIO storage (every put would fail)."""
    if not _object_storage_configured():
        return False
    metadata = getattr(project, "metadata", None)
    if not isinstance(metadata, dict):
        return True
    if metadata.get("pii_redaction_enabled"):
        return False
    return metadata.get(OPT_IN_KEY) is not False


def project_hides_io(project) -> bool:
    metadata = getattr(project, "metadata", None)
    if not isinstance(metadata, dict):
        return False
    return bool(
        metadata.get("pii_redaction_enabled")
        and metadata.get("pii_redaction_mode") == "hide_io"
    )


def project_redacts_pii(project) -> bool:
    """Whether the project redacts PII in any mode: its media is not served."""
    metadata = getattr(project, "metadata", None)
    return isinstance(metadata, dict) and bool(metadata.get("pii_redaction_enabled"))


def _destination(mime_type: str | None = None):
    from tracer.services.export_destination import StorageExportDestination

    class PrivateMediaDestination(StorageExportDestination):
        """Media lives in a bucket that denies unsigned reads (the exports
        pattern), signed against the browser-facing host. Images are served
        inline, everything else as an attachment."""

        # Media is written on the ingest path: a bucket enforced once in this
        # process is not re-checked on every upload.
        _trust_enforced_buckets = True

        def _bucket(self, path):
            from django.conf import settings

            if not path.startswith(f"{KEY_PREFIX}/"):
                raise ValueError("Not an observe media key.")
            if settings.STORAGE_BACKEND not in ("s3", "minio"):
                raise ValueError("Configure S3 or MinIO storage for media.")
            return f"{settings.UPLOAD_BUCKET_NAME}-private-media"

        def _content_type(self, path):
            return mime_type or "application/octet-stream"

        def _put_metadata(self, path):
            if mime_type and not _is_inline_type(mime_type):
                return {"Content-Disposition": "attachment"}
            return None

    return PrivateMediaDestination()


def put_media_object(key: str, data: bytes, mime_type: str) -> None:
    from io import BytesIO

    _destination(mime_type).write(key, BytesIO(data))


def presign_media_url(key: str, expires_in: int) -> str:
    extension = key.rsplit(".", 1)[-1]
    inline = any(
        _is_inline_type(mime) and ext == extension
        for mime, ext in ALLOWED_MIME_TYPES.items()
    )
    return str(
        _destination().url(
            key,
            ttl_seconds=expires_in,
            response_headers=None
            if inline
            else {"response-content-disposition": "attachment"},
        )
    )


def remove_media_objects_after_commit(keys) -> None:
    """Remove stored objects once the transaction that soft-deleted their rows
    commits (at once outside one). Best effort: a storage failure is logged and
    never fails the delete."""
    from django.db import transaction

    keys = [key for key in keys if key]

    def remove():
        from tracer.models.observe_media import ObserveMedia

        failed_prefixes = set()
        for key in keys:
            try:
                # The same content ingested again after a soft delete reuses
                # the key: a live row still using it keeps its object.
                if ObserveMedia.all_objects.filter(
                    storage_key=key, deleted=False
                ).exists():
                    continue
                delete_media_object(key)
            except Exception as exc:  # noqa: BLE001 - best-effort post-commit storage delete; fall back to sweep
                logger.warning("media_delete_failed", error_class=type(exc).__name__)
                prefix = _prefix_of_key(key)
                if prefix:
                    failed_prefixes.add(prefix)
        for prefix in sorted(failed_prefixes):
            _enqueue_prefix_sweep(prefix)

    if keys:
        transaction.on_commit(remove)


_PREFIX = re.compile(rf"^{KEY_PREFIX}/[0-9a-fA-F-]{{36}}/[0-9a-fA-F-]{{36}}/$")


def _prefix_of_key(key: str) -> str | None:
    """``observe-media/<org>/<project>/`` of a stored key, or None."""
    prefix = key.rsplit("/", 1)[0] + "/" if "/" in key else ""
    return prefix if _PREFIX.match(prefix) else None


def _enqueue_prefix_sweep(prefix: str) -> None:
    """Retry what a failed removal left behind: a delayed, retried sweep of the
    project's key prefix. Never fails the caller."""
    try:
        from tracer.tasks.media_purge import sweep_observe_media_prefix

        sweep_observe_media_prefix.delay(prefix)
    except Exception as exc:  # noqa: BLE001 - best-effort sweep enqueue; never fail caller
        logger.warning("media_sweep_enqueue_failed", error_class=type(exc).__name__)


def _media_bucket(prefix: str) -> str:
    return str(cast(Any, _destination())._bucket(prefix))


SWEEP_BATCH = 1000
# An object is put before its row is created, so a young object with no live
# row may belong to an upload that is about to commit.
SWEEP_GRACE = timedelta(minutes=15)


def _prefix_project_id(prefix: str) -> str:
    return prefix.rstrip("/").rsplit("/", 1)[-1]


def sweep_media_prefix(prefix: str) -> dict:
    """Remove the stored objects under one project's key prefix that no live row
    uses (every object, once the project is hard deleted). Idempotent. The prefix
    must be exactly ``observe-media/<org>/<project>/``: no other project's
    objects can be named. Counts only are logged.

    While the project still exists, an object younger than ``SWEEP_GRACE``
    is skipped: its row may be about to commit. Listing and row
    lookups are paged; each batch is re-checked against the live rows under
    their lock just before it is removed."""
    from minio.deleteobjects import DeleteObject

    from tfc.utils.storage_client import get_storage_client
    from tracer.models.observe_media import ObserveMedia
    from tracer.models.project import Project

    if not isinstance(prefix, str) or not _PREFIX.match(prefix):
        raise ValueError("Not an observe media project prefix.")
    client = get_storage_client()
    bucket = _media_bucket(prefix)
    project_gone = not Project.all_objects.filter(
        pk=_prefix_project_id(prefix)
    ).exists()
    cutoff = datetime.now(UTC) - SWEEP_GRACE
    counts = {"removed": 0, "failed": 0, "kept": 0, "skipped": 0}

    def sweep(batch: list[str]) -> None:
        # The lock holds a row's delete or commit back until the batch is gone.
        with transaction.atomic():
            in_use = set(
                ObserveMedia.all_objects.select_for_update(of=("self",))
                .filter(storage_key__in=batch, deleted=False)
                .values_list("storage_key", flat=True)
            )
            doomed = [name for name in batch if name not in in_use]
            failed = 0
            if doomed:
                failed = sum(
                    1
                    for _ in client.remove_objects(
                        bucket, [DeleteObject(n) for n in doomed]
                    )
                )
        counts["removed"] += len(doomed) - failed
        counts["failed"] += failed
        counts["kept"] += len(in_use)

    batch: list[str] = []
    for obj in client.list_objects(bucket, prefix=prefix, recursive=True):
        modified = getattr(obj, "last_modified", None)
        if not project_gone and modified is not None and modified > cutoff:
            counts["skipped"] += 1
            continue
        batch.append(obj.object_name)
        if len(batch) >= SWEEP_BATCH:
            sweep(batch)
            batch = []
    if batch:
        sweep(batch)
    logger.info("observe_media_swept", **counts)
    return counts


def soft_delete_media(queryset, now) -> None:
    """Soft delete the rows of ``queryset`` and remove their objects after
    commit (queryset updates skip ObserveMedia.delete)."""
    keys = list(queryset.values_list("storage_key", flat=True))
    queryset.update(deleted=True, deleted_at=now)
    remove_media_objects_after_commit(keys)


def read_media_object(key: str, max_bytes: int) -> bytes:
    """The stored bytes of ``key``; raises past ``max_bytes``."""
    from tfc.utils.storage_client import get_storage_client

    response = get_storage_client().get_object(_destination()._bucket(key), key)
    try:
        data = response.read(max_bytes + 1)
    finally:
        response.close()
        response.release_conn()
    if len(data) > max_bytes:
        raise ValueError("Stored media is larger than expected.")
    return data


def delete_media_object(key: str) -> None:
    from tfc.utils.storage_client import get_storage_client

    destination = _destination()
    get_storage_client().remove_object(destination._bucket(key), key)


def _store(project, data: bytes, mime_type: str):
    from tracer.models.observe_media import ObserveMedia

    sha = hashlib.sha256(data).hexdigest()
    existing = ObserveMedia.no_workspace_objects.filter(
        project=project, sha256=sha, mime_type=mime_type, deleted=False
    ).first()
    if existing:
        return existing
    if _redacts_pii_now(project.id):
        # Redaction was turned on after this ingest loaded the project: the
        # purge may already have run, so nothing new is stored.
        raise ValueError("Project now redacts PII.")
    extension = ALLOWED_MIME_TYPES[mime_type]
    key = f"{KEY_PREFIX}/{project.organization_id}/{project.id}/{sha}.{extension}"
    put_media_object(key, data, mime_type)
    try:
        with transaction.atomic():
            row = ObserveMedia.no_workspace_objects.create(
                organization_id=project.organization_id,
                workspace_id=getattr(project, "workspace_id", None),
                project=project,
                sha256=sha,
                mime_type=mime_type,
                size_bytes=len(data),
                storage_key=key,
            )
    except IntegrityError:
        return ObserveMedia.no_workspace_objects.get(
            project=project, sha256=sha, mime_type=mime_type, deleted=False
        )
    if _redacts_pii_now(project.id):
        # Redaction was turned on while the object was being uploaded: the
        # switch's purge may have found no row to remove. Take the object and
        # the row back, and let the value stay inline.
        from django.utils import timezone

        ObserveMedia.all_objects.filter(pk=row.pk).update(
            deleted=True, deleted_at=timezone.now()
        )
        try:
            delete_media_object(key)
        except Exception as exc:  # noqa: BLE001 - best-effort rollback before raising PII error; fall back to sweep
            logger.warning("media_delete_failed", error_class=type(exc).__name__)
            _enqueue_prefix_sweep(
                f"{KEY_PREFIX}/{project.organization_id}/{project.id}/"
            )
        raise ValueError("Project now redacts PII.")
    return row


_PAYLOAD = re.compile(r"[A-Za-z0-9+/=]+")


class MediaRefused(ValueError):
    """Media the Django ingest path would leave inline."""


def store_collector_media(project, mime_type: str, payload: str):
    """Store one base64 media the fi-collector found in a span, with the rules
    of ``_replace_in_string``. The caller checks ``project_offload_enabled``.
    Raises MediaRefused for media that stays inline; storage errors propagate."""
    if mime_type not in ALLOWED_MIME_TYPES:
        raise MediaRefused("type")
    if not isinstance(payload, str) or not _PAYLOAD.fullmatch(payload):
        raise MediaRefused("encoding")
    size = len(payload) * 3 // 4
    if size < DEFAULT_MIN_BYTES or size > MAX_MEDIA_BYTES:
        raise MediaRefused("size")
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise MediaRefused("encoding") from None
    if len(data) < DEFAULT_MIN_BYTES:
        raise MediaRefused("size")
    return _store(project, data, mime_type)


def _replace_in_string(text: str, project, min_bytes: int, budget: list) -> str:
    if "data:" not in text:
        return text

    def swap(match):
        mime_type, payload = match.group(1), match.group(2)
        if mime_type not in ALLOWED_MIME_TYPES:
            return match.group(0)
        # An escaped slash ends the match early: the tail would be left behind.
        if text[match.end() : match.end() + 1] == "\\":
            return match.group(0)
        size = len(payload) * 3 // 4
        if size < min_bytes or size > MAX_MEDIA_BYTES:
            return match.group(0)
        if budget[0] <= 0:
            return match.group(0)
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            return match.group(0)
        if len(data) < min_bytes:
            return match.group(0)
        budget[0] -= 1
        try:
            return make_media_ref(_store(project, data, mime_type))
        except Exception as exc:  # noqa: BLE001 - offload boundary; keep media inline if storage or DB fails
            # The error class only: provider messages can carry keys or URLs.
            logger.warning("media_offload_failed", error_class=type(exc).__name__)
            return match.group(0)

    return _DATA_URI.sub(swap, text)


def offload_media(value: Any, project, *, min_bytes: int | None = None) -> Any:
    """``value`` with large base64 media replaced by reference tokens."""
    if project is None or not project_offload_enabled(project):
        return value
    threshold = DEFAULT_MIN_BYTES if min_bytes is None else min_bytes
    budget = [MAX_ITEMS_PER_SPAN]

    def walk(item):
        if isinstance(item, str):
            return _replace_in_string(item, project, threshold, budget)
        if isinstance(item, dict):
            return {key: walk(child) for key, child in item.items()}
        if isinstance(item, list):
            return [walk(child) for child in item]
        return item

    return walk(value)


def offload_span_media(attributes: dict, project) -> dict:
    """Span attributes (input, output and all others) with media offloaded."""
    return cast(dict[Any, Any], offload_media(attributes, project))


PURGE_BATCH_SIZE = 500


def _redacts_pii_now(project_id) -> bool:
    from tracer.models.project import Project

    metadata = (
        Project.all_objects.filter(pk=project_id)
        .values_list("metadata", flat=True)
        .first()
    )
    return isinstance(metadata, dict) and bool(metadata.get("pii_redaction_enabled"))


def purge_project_media(
    project_id,
    *,
    batch_size: int = PURGE_BATCH_SIZE,
    time_budget_seconds: float | None = None,
) -> dict:
    """Remove the stored objects of a PII-redacting project and soft delete their
    rows, ``batch_size`` rows at a time. A row is marked only once its object is
    gone, so a re-run resumes with what failed and is a no-op when nothing is
    left. Does nothing for a project that no longer redacts PII. Counts only are
    logged: no keys, hashes, bytes or URLs.

    Rows created after the purge started are left: they were stored while
    redaction was off. Redaction is re-read before every object. When
    ``time_budget_seconds`` is spent before the rows are gone, the result says
    ``more`` and the caller enqueues the purge again."""
    import time

    from django.utils import timezone

    from tracer.models.observe_media import ObserveMedia
    from tracer.models.project import Project

    project = Project.all_objects.filter(pk=project_id).only("id", "metadata").first()
    if project is None or not project_redacts_pii(project):
        return {"purged": 0, "failed": 0}
    purged = failed = 0
    failed_ids: list[Any] = []
    started = timezone.now()
    clock = time.monotonic()
    more = False
    # Redaction is re-read before every batch: once it is off again, media is
    # served and offloaded again and the rest is kept.
    while _redacts_pii_now(project.id):
        rows = list(
            ObserveMedia.all_objects.filter(
                project_id=project.id, deleted=False, created_at__lte=started
            )
            .exclude(id__in=failed_ids)
            .order_by("created_at", "id")
            .values_list("id", "storage_key")[:batch_size]
        )
        if not rows:
            break
        removed = []
        for media_id, key in rows:
            if not _redacts_pii_now(project.id):
                break
            try:
                delete_media_object(key)
                removed.append(media_id)
            except Exception as exc:  # noqa: BLE001 - isolate per-object storage delete failure during batch purge
                failed_ids.append(media_id)
                logger.warning("media_delete_failed", error_class=type(exc).__name__)
        if removed:
            purged += ObserveMedia.all_objects.filter(
                id__in=removed, deleted=False
            ).update(deleted=True, deleted_at=timezone.now())
        failed = len(failed_ids)
        if not removed:
            # A whole batch failed: storage is down. Stop; the retry resumes.
            break
        if (
            time_budget_seconds is not None
            and time.monotonic() - clock >= time_budget_seconds
        ):
            more = True
            break
    logger.info(
        "observe_media_purged",
        project_id=str(project.id),
        purged=purged,
        failed=failed,
    )
    result = {"purged": purged, "failed": failed}
    if more:
        result["more"] = True
    return result


def _media_too_large(mime_type: str, size: int) -> str:
    return f"[media omitted: {mime_type}, {size} bytes]"


def _project_id(project):
    if project is None or isinstance(project, (str, uuid.UUID)):
        return project
    return getattr(project, "pk", None) or getattr(project, "id", None)


def _token_ids(value: Any, found: set) -> None:
    if isinstance(value, str):
        if "@@@fi-media:" in value:
            found.update(match.group(1) for match in _REF_ANYWHERE.finditer(value))
    elif isinstance(value, dict):
        for child in value.values():
            _token_ids(child, found)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _token_ids(child, found)


def resolve_media(
    value: Any,
    project,
    *,
    max_bytes: int | None = None,
    budget: ResolveBudget | None = None,
) -> Any:
    """``value`` with every reference token replaced by its data URI.

    The consumers of span data (evaluations, dataset add-from-trace, exports,
    the public query API) call this before they use a value. ``project`` is
    the Project (or its id) the value was read from: a token resolves only
    against that project's live media. A token of another project, of a
    deleted or missing object, of a project that redacts PII, or one that
    fails to read becomes ``MEDIA_UNAVAILABLE``; media past ``max_bytes`` (by
    default MAX_RESOLVED_BYTES, decoded, per call) becomes a short "media
    omitted" placeholder. Pass one ``budget`` to every call of a response that
    resolves several records, so the response as a whole stays bounded (it
    replaces ``max_bytes``). Never raises for a token.
    """
    found: set = set()
    _token_ids(value, found)
    if not found:
        return value
    if budget is None:
        budget = ResolveBudget(MAX_RESOLVED_BYTES if max_bytes is None else max_bytes)
    project_id = _project_id(project)
    media_by_id = {}
    if project_id is not None:
        from tracer.models.observe_media import ObserveMedia

        try:
            rows = ObserveMedia.no_workspace_objects.filter(
                pk__in=found, project_id=project_id, deleted=False
            ).select_related("project")
            media_by_id = {
                str(media.id): media
                for media in rows
                if not project_redacts_pii(media.project)
            }
        except Exception as exc:  # noqa: BLE001 - resolve_media never raises; fall back to unavailable on DB error
            logger.warning("media_resolve_failed", error_class=type(exc).__name__)
            media_by_id = {}
    # media id -> (text, decoded bytes it inlines). Every inlined copy is charged
    # to the budget, so a token repeated in one record cannot exceed it.
    resolved: dict[str, tuple[str, int]] = {}

    def resolve_one(match) -> str:
        media_id = match.group(1)
        media = media_by_id.get(media_id)
        if media_id not in resolved:
            if media is None or media.mime_type not in ALLOWED_MIME_TYPES:
                resolved[media_id] = (MEDIA_UNAVAILABLE, 0)
            elif media.size_bytes > budget.remaining:
                return _media_too_large(media.mime_type, media.size_bytes)
            else:
                try:
                    data = read_media_object(media.storage_key, media.size_bytes)
                    encoded = base64.b64encode(data).decode("ascii")
                    resolved[media_id] = (
                        f"data:{media.mime_type};base64,{encoded}",
                        len(data),
                    )
                except Exception as exc:  # noqa: BLE001 - resolve_media never raises; return MEDIA_UNAVAILABLE on read error
                    # The error class only: provider messages can carry keys or URLs.
                    logger.warning(
                        "media_resolve_failed", error_class=type(exc).__name__
                    )
                    resolved[media_id] = (MEDIA_UNAVAILABLE, 0)
        text, cost = resolved[media_id]
        if cost:
            if media is not None and cost > budget.remaining:
                return _media_too_large(media.mime_type, media.size_bytes)
            budget.remaining -= cost
        return text

    def walk(item):
        if isinstance(item, str):
            if "@@@fi-media:" not in item:
                return item
            return _REF_ANYWHERE.sub(resolve_one, item)
        if isinstance(item, dict):
            return {key: walk(child) for key, child in item.items()}
        if isinstance(item, list):
            return [walk(child) for child in item]
        if isinstance(item, tuple):
            return tuple(walk(child) for child in item)
        return item

    return walk(value)
