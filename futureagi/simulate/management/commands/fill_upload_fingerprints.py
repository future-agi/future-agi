"""
Fill the fingerprint of an uploaded agent's code on the versions that have none: their upload
was stored before uploads were hashed, or could not be asked for it when they were made.

A version whose fingerprint is unknown (null) gets the one of its stored archive, by the rule
a new upload is hashed with. One whose upload is gone, can't be hashed, or disagrees with the
value stored with it is left as it is. Only that column is written: no version changes
identity, time or status. A dry run reads every upload too, so its counts are real. Safe to
stop and to run again. Needs room in the temporary folder for an archive and what it unpacks
to: 768 MB with the default upload limit.
"""

from __future__ import annotations

import errno
import re
import shutil
import tempfile
import uuid
from collections import Counter
from typing import IO, Any
from xml.etree.ElementTree import ParseError

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from minio.error import MinioException, S3Error
from urllib3.exceptions import HTTPError, MaxRetryError, ResponseError

from simulate.models import HarnessAgentVersionRuntime
from simulate.services.harness_versioning.archives import MAX_ARCHIVE_INFLATED_BYTES
from simulate.services.hosted_harness_gateway import (
    _FINGERPRINT,
    _FINGERPRINT_METADATA,
    _source_object_key,
)
from simulate.services.source_fingerprint import (
    NoFingerprint,
    archive_fingerprint,
    unpack,
)
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import get_storage_client

_CODE = re.compile("[A-Za-z]{1,40}")
UNANSWERED_MAX = 3
UNPACKED_MAX = MAX_ARCHIVE_INFLATED_BYTES
_LEFT = (
    "gone",
    "storage errors",
    "broken",
    "too large",
    "cannot be hashed",
    "disagrees",
    "versions changed meanwhile",
    "bytes read",
)


def packed_max() -> int:
    return getattr(settings, "ALK_HOSTED_SOURCE_MAX_BYTES", 256 * 1024 * 1024)


def _unfilled() -> Any:
    return HarnessAgentVersionRuntime.no_workspace_objects.filter(
        source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        source_fingerprint__isnull=True,
    )


class Command(BaseCommand):
    help = (
        "Fill the fingerprint of an uploaded agent's code on the versions that have none."
        " A dry run unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the values.")
        parser.add_argument(
            "--limit",
            type=int,
            help="Stop after filling this many uploads, of as many as it has to read.",
        )
        parser.add_argument(
            "--organization", type=uuid.UUID, help="Limit to this organization's id."
        )

    def handle(self, *args, **options):
        apply, limit = options["apply"], options["limit"]
        if limit is not None and limit < 1:
            raise CommandError("--limit must be at least 1.")
        self.counts: Counter[str] = Counter()
        self.errors: Counter[str] = Counter()
        self.unanswered = 0  # Reads in a row that storage said nothing to.
        uploads = self._uploads(options["organization"])
        self._print("versions found", "versions that name no upload", "uploads to read")
        filled = "versions filled" if apply else "versions that would be filled"
        done = unread = 0
        try:
            for n, ((organization_id, source_id), rows) in enumerate(uploads.items()):
                if done == limit:
                    break
                try:
                    value = self._value(organization_id, source_id)
                except NoFingerprint as why:
                    self.counts[str(why)] += 1
                    if self.unanswered == UNANSWERED_MAX:
                        unread = len(uploads) - n - 1
                        break
                    continue
                wrote = len(rows)
                if apply:
                    # Only rows still empty and still of this upload.
                    wrote = (
                        _unfilled()
                        .filter(
                            id__in=rows,
                            organization_id=organization_id,
                            source__archive_artifact_id=source_id,
                        )
                        .update(source_fingerprint=value)
                    )
                self.counts[filled] += wrote
                self.counts["versions changed meanwhile"] += len(rows) - wrote
                done += bool(wrote)
        finally:
            self._print(filled, *_LEFT)
        if failed := self.counts["storage errors"]:
            kinds = ", ".join(f"{kind} {n}" for kind, n in sorted(self.errors.items()))
            then = (
                f"Storage did not answer {UNANSWERED_MAX} times in a row, so the run"
                f" stopped: {unread} uploads were not read. When it answers, run it again."
                if self.unanswered == UNANSWERED_MAX
                else "Mend what will not pass by itself, such as a refusal, then run it"
                " again."
            )
            raise CommandError(f"Storage errors: {failed} ({kinds}). {then}")

    def _print(self, *names: str) -> None:
        for name in names:
            self.stdout.write(f"{name}: {self.counts[name]}")
        self.stdout.flush()

    def _uploads(
        self, organization_id: uuid.UUID | None
    ) -> dict[tuple[Any, str], list[uuid.UUID]]:
        """The rows to fill, by their upload's id as it is written there."""
        rows = _unfilled().order_by("id")
        if organization_id is not None:
            rows = rows.filter(organization_id=organization_id)
        uploads: dict[tuple[Any, str], list[uuid.UUID]] = {}
        for row_id, owner, source in rows.values_list(
            "id", "organization_id", "source"
        ):
            self.counts["versions found"] += 1
            try:
                source_id = source.get("archive_artifact_id")
                uuid.UUID(source_id)
            except (AttributeError, TypeError, ValueError):
                self.counts["versions that name no upload"] += 1
                continue
            uploads.setdefault((owner, source_id), []).append(row_id)
        self.counts["uploads to read"] = len(uploads)
        return uploads

    def _value(self, organization_id: Any, source_id: str) -> str:
        needed = packed_max() + UNPACKED_MAX
        no_room = CommandError(
            f"The temporary folder needs {needed >> 20} MB free. Nothing more was read:"
            " give it more room (TMPDIR) and run it again."
        )
        if shutil.disk_usage(tempfile.gettempdir()).free < needed:
            raise no_room
        try:
            # Nameless files: gone however this ends, a killed process included.
            with tempfile.TemporaryFile() as packed, tempfile.TemporaryFile() as room:
                stored = self._download(organization_id, source_id, packed)
                unpack(packed, room, UNPACKED_MAX)
                value = archive_fingerprint(room)
        except MemoryError as exc:
            raise NoFingerprint("too large") from exc
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise no_room from exc
            raise
        if _FINGERPRINT.fullmatch(stored) and stored != value:
            raise NoFingerprint("disagrees")
        return value

    def _storage_error(self, what: Exception | str) -> NoFingerprint:
        """Counts it by its kind: storage's own word for it, never one of a page's."""
        if isinstance(what, MaxRetryError) and what.reason is not None:
            what = what.reason
        kind = what if isinstance(what, str) else type(what).__name__
        code = (what.code or "") if isinstance(what, S3Error) else ""
        self.errors[code if _CODE.fullmatch(code) else kind] += 1
        return NoFingerprint("storage errors")

    def _download(self, organization_id: Any, source_id: str, packed: IO[bytes]) -> str:
        """Write the archive to ``packed``; the fingerprint stored with it, or ""."""
        key = _source_object_key(organization_id, str(uuid.UUID(source_id)))
        client = get_storage_client()
        response: Any = None
        size = 0
        try:
            response = client.get_object(UPLOAD_BUCKET_NAME, key)
            self.unanswered = 0
            while chunk := response.read(1 << 20):
                size += len(chunk)
                if size > packed_max():
                    raise NoFingerprint("too large")
                packed.write(chunk)
            headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
        except (MinioException, HTTPError, ValueError, ParseError) as exc:
            # An answer's body is read before there is a response: only a request that
            # was given up, and not for what it was answered each time, had no answer.
            silent = (
                response is None
                and isinstance(exc, MaxRetryError)
                and not isinstance(exc.reason, ResponseError)
            )
            self.unanswered = self.unanswered + 1 if silent else 0
            unreadable = not isinstance(exc, (MinioException, HTTPError))
            if unreadable and response is not None:
                raise  # minio's own come from the answer's head, before there is one.
            if isinstance(exc, S3Error) and exc.code == "NoSuchKey":
                raise NoFingerprint("gone") from exc
            raise self._storage_error(exc) from exc
        finally:
            self.counts["bytes read"] += size
            if response is not None:
                response.close()
                response.release_conn()
        if headers.get("content-length", str(size)) != str(size):
            raise self._storage_error("cut short")
        packed.seek(0)
        return headers.get(f"x-amz-meta-{_FINGERPRINT_METADATA}", "")
