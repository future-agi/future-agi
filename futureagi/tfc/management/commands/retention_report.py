"""What the nightly retention jobs would delete, for each organization.

Usage:
    python manage.py retention_report
    python manage.py retention_report --json
    python manage.py retention_report --recording-files

Changes nothing, whether ``RETENTION_DELETES_DATA`` is on or off: what a look-up stores on
its way, such as a first free subscription, is rolled back. ``hidden`` logs, eval results
and recordings are out of the customers' sight already, and no job deletes them. A deleted
Insight report that still holds its text is counted under ``rows``: its text would go.

``contract`` stands beside every line whose days are fewer than those that the active
contract of the organization promises. By such a line nothing may be deleted, unless the
fewer days were saved in the product.

``--recording-files`` also asks the storage for the recordings of hidden calls that
are older than the days, with their separate tracks: how many files there are and their
size, for each organization. No job takes these files, and this command does not either.

Only the report goes to the output; the log goes to the error output (``manage.py``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

import structlog
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Func, JSONField
from django.utils import timezone
from urllib3 import Retry, Timeout

from tfc.retention_switch import Expired

logger = structlog.get_logger(__name__)

_STATES = {
    True: "ON: the nightly jobs delete the rows below for good.",
    False: "OFF: the nightly jobs delete nothing.",
    None: (
        "not set: the nightly jobs only count. On a self-hosted server they delete "
        "gateway logs by the days that were saved in the gateway settings there."
    ),
}


# What is written about traces goes by the days of the traces.
_OWN_DAYS = {
    "gateway_logs": "gateway_logs",
    "gateway_outcomes": "gateway_logs",
    "eval_results": "eval_results",
    "simulation_recordings": "simulation_recordings",
}


def _promised_days(expired: Expired) -> int | None:
    """The days of the organization's contract when they are more than the line's."""
    try:
        from ee.usage.services.retention_policy import days_promised_by_contract
    except ImportError:
        return None
    with transaction.atomic():
        days = days_promised_by_contract(
            expired.organization_id, _OWN_DAYS.get(expired.data, "traces")
        )
    return days if days is not None and days > expired.days else None


def _are_saved(expired: Expired) -> bool:
    """Whether somebody saved the days of the line, in the product or its staff form."""
    from agentcc.services.retention import log_days_entered_by
    from ee.usage.services.retention_policy import days_saved_in_the_product

    org_id = expired.organization_id
    stream = _OWN_DAYS.get(expired.data, "traces")
    with transaction.atomic():
        saved = (
            log_days_entered_by(org_id)
            if stream == "gateway_logs"
            else days_saved_in_the_product(org_id, stream, strict=True)
        )
    return saved is not None and saved == expired.days


def _all_expired(failed: set[str]) -> Iterator[Expired]:
    from agentcc.services.retention import expired_request_logs

    yield from expired_request_logs(failed)
    try:
        from ee.usage.services.data_retention_enforcement import expired_org_data
    except ImportError:
        return
    yield from expired_org_data(failed)


_FILES_BATCH_SIZE = 500
# The storage is not asked again after so many failures in a row.
_STORAGE_FAILURES = 3
_GB = 1_000_000_000


@dataclass
class RecordingFiles:
    """The files of the hidden recordings of one organization past its ``days``."""

    organization_id: str
    days: int
    files: int = 0
    size_bytes: int = 0
    # Files the storage did not answer for. They are not in the numbers above.
    unread: int = 0
    # Not in the numbers above either: a record that is not hidden has the same file.
    still_used: int = 0
    # Nor these: files in our own storage whose name does not say whose they are.
    unproven: int = 0
    # Addresses outside our own storage.
    not_ours: int = 0


class _Storage:
    """Asks for the size of files, and stops asking a storage that is away."""

    def __init__(self) -> None:
        from tfc.utils.storage_client import build_storage_client, storage_http_client

        # The shared client waits for minutes, and tries five times.
        self._client = build_storage_client(
            storage_http_client(
                timeout=Timeout(connect=5, read=30), retries=Retry(total=1)
            )
        )
        self._failures = 0

    def size(self, bucket: str, key: str) -> int | None:
        """The bytes of the file, 0 when there is none, None when nobody can say."""
        from minio.error import S3Error

        if self._failures >= _STORAGE_FAILURES:
            return None
        try:
            size = self._client.stat_object(bucket, key).size
        except Exception as exc:  # noqa: BLE001 - the other files are still counted
            if isinstance(exc, S3Error) and exc.code == "NoSuchKey":
                self._failures = 0
                return 0
            logger.warning("retention_recording_size_unread", exc_info=True)
            self._failures += 1
            return None
        self._failures = 0
        return size


class _ProviderTracks(Func):
    """The addresses at any depth under ``recording`` in what the voice provider sent
    about a call, such as ``vapi.artifact.recording.mono.combinedUrl``."""

    function = "jsonb_path_query_array"
    template = (
        "%(function)s(%(expressions)s, "
        """'$.**{0 to 2}.recording.** ? (@ like_regex "^[a-z0-9]+://" flag "i")')"""
    )
    output_field = JSONField()


def _hosted_track_keys(metadata: Any) -> set[str]:
    """The files of the recording of a hosted run, with its separate tracks."""
    from simulate.services.hosted_harness_ingestion import (
        _AUDIO_RECORDING_ARTIFACT_KINDS,
    )

    artifacts = (
        metadata.get("hosted_harness_artifacts") if isinstance(metadata, dict) else None
    )
    if not isinstance(artifacts, dict):
        return set()
    entries = (artifacts.get(kind) for kind in _AUDIO_RECORDING_ARTIFACT_KINDS)
    keys = (entry.get("object_key") for entry in entries if isinstance(entry, dict))
    return {key for key in keys if isinstance(key, str) and key}


def _hidden_recording_files(
    org_id: str, days: int, storage: _Storage
) -> RecordingFiles:
    """Only reads. A file counts once, however many hidden records name it."""
    from ee.usage.services.data_retention_enforcement import (
        _recorded_alk_artifact_keys,
        is_owned_recording_object_key,
        storage_target_from_recording_url,
    )
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
    from tfc.settings.settings import UPLOAD_BUCKET_NAME
    from tfc.utils.storage import is_own_storage_url, own_storage_key_organization

    def recordings(**conditions) -> Iterator[tuple[Any, Any, set[str]]]:
        """The call of each record, its metadata, and every address of a recording."""
        for model, call in (
            (CallExecution, ""),
            (CallExecutionSnapshot, "call_execution__"),
        ):
            of_org = {f"{call}test_execution__run_test__organization_id": org_id}
            rows = (
                model._base_manager.filter(**of_org, **conditions)
                .order_by()
                .values_list(
                    f"{call}id",
                    f"{call}call_metadata",
                    _ProviderTracks("provider_call_data"),
                    "recording_url",
                    "stereo_recording_url",
                )
            )
            for call_id, metadata, tracks, *urls in rows.iterator(
                chunk_size=_FILES_BATCH_SIZE
            ):
                named = {url for url in (*urls, *(tracks or ())) if url}
                if model is CallExecution:
                    named |= {
                        f"s3://{UPLOAD_BUCKET_NAME}/{key}"
                        for key in _recorded_alk_artifact_keys(metadata)
                        | _hosted_track_keys(metadata)
                    }
                yield call_id, metadata, {url for url in named if isinstance(url, str)}

    found = RecordingFiles(org_id, days)
    targets: set[tuple[str, str]] = set()
    unproven: set[tuple[str, str]] = set()
    not_ours: set[str] = set()
    cutoff = timezone.now() - timedelta(days=days)
    for call_id, metadata, urls in recordings(deleted=True, created_at__lt=cutoff):
        for url in urls:
            target = storage_target_from_recording_url(url)
            if target is None:
                if is_own_storage_url(url, UPLOAD_BUCKET_NAME):
                    unproven.add(("", url))
                else:
                    not_ours.add(url)
            elif (
                (
                    is_owned_recording_object_key(
                        target[1],
                        org_id=org_id,
                        call_id=call_id,
                        call_metadata=metadata,
                    )
                    and not (
                        len(target[1].split("/")) == 5
                        and target[1].startswith("call-recordings/")
                        and target[1].split("/")[1] != org_id
                    )
                )
                or (
                    # Under a project of the organization, or under the call alone.
                    str(call_id) in target[1].split("/")
                    and own_storage_key_organization(target[1]) == org_id
                )
            ):
                targets.add(target)
            else:
                unproven.add(target)
    found.not_ours = len(not_ours)
    unproven -= targets
    if not targets and not unproven:
        return found

    used: set[tuple[str, str]] = set()
    for _call_id, _metadata, urls in recordings(deleted=False):
        for url in urls:
            target = storage_target_from_recording_url(url)
            if target in targets or target in unproven:
                used.add(target)
    found.still_used = len(used)
    found.unproven = len(unproven - used)

    for bucket, key in sorted(targets - used):
        size = storage.size(bucket, key)
        if size is None:
            found.unread += 1
        elif size:
            found.files += 1
            found.size_bytes += size
    return found


def _live_view_turns() -> Expired:
    from simulate.services.live_view_retention import count_expired_live_view_turns

    return count_expired_live_view_turns()


class Command(BaseCommand):
    help = "Show what the nightly retention jobs would delete. Deletes nothing."

    def add_arguments(self, parser):
        parser.add_argument(
            "--json", action="store_true", help="One JSON object for each line"
        )
        parser.add_argument(
            "--recording-files",
            action="store_true",
            help="Also count the stored files of hidden recordings and their size",
        )

    def handle(self, *args, **options):
        with transaction.atomic():
            recordings = self._report(options)
            transaction.set_rollback(True)
        # Outside the transaction: the storage can take long to answer.
        if options["recording_files"]:
            self._report_files(recordings, options)

    def _report_files(self, recordings: list[Expired], options) -> None:
        storage = _Storage()
        columns = "{:<38}{:>6}{:>10}{:>14}{:>10}{:>12}{:>10}{:>10}"
        if not options["json"]:
            self._line(
                "Stored files of recordings that are hidden and older than the days. No "
                "job takes them, and nothing was deleted now. Traces, evaluations and "
                "exports that name such a file were not looked at, nor were files that "
                "only an earlier attempt of a call names. Videos and screenshots are "
                "left out."
            )
            self._line(
                columns.format(
                    "organization",
                    "days",
                    "files",
                    "GB",
                    "unread",
                    "still used",
                    "unproven",
                    "not ours",
                )
            )
        total = RecordingFiles("", 0)
        failed: set[str] = set()
        for expired in recordings:
            org_id = expired.organization_id
            try:
                found = _hidden_recording_files(org_id, expired.days, storage)
            except Exception:  # noqa: BLE001 - the other organizations are still shown
                logger.exception("retention_recording_files_unread", org_id=org_id)
                failed.add(org_id)
                if options["json"]:
                    self._line(
                        json.dumps(
                            {
                                "organization_id": org_id,
                                "data": "hidden_recording_files",
                                "unread": True,
                            }
                        )
                    )
                continue
            if expired.hidden == 0 and found == RecordingFiles(org_id, expired.days):
                continue
            total.files += found.files
            total.size_bytes += found.size_bytes
            total.unread += found.unread
            total.unproven += found.unproven
            if options["json"]:
                self._line(
                    json.dumps({"data": "hidden_recording_files", **asdict(found)})
                )
            else:
                self._line(
                    columns.format(
                        org_id,
                        found.days,
                        found.files,
                        f"{found.size_bytes / _GB:.3f}",
                        found.unread,
                        found.still_used,
                        found.unproven,
                        found.not_ours,
                    )
                )
        if options["json"]:
            return
        at_least = "AT LEAST " if total.unread or total.unproven or failed else ""
        self._line(
            f"{at_least}{total.files} files, {total.size_bytes / _GB:.3f} GB."
            + (
                f" The storage did not answer for {total.unread} more."
                if total.unread
                else ""
            )
            + (
                f" The names of {total.unproven} more in our storage do not say whose "
                "they are."
                if total.unproven
                else ""
            )
        )
        if failed:
            self._line(
                "The files of these organizations could not be counted: "
                + ", ".join(sorted(failed))
            )

    def _report(self, options) -> list[Expired]:
        """Returns the lines of recordings. Also those without a hidden address: a job
        that empties the addresses of a call leaves its separate tracks."""
        recordings: list[Expired] = []
        failed: set[str] = set()
        windows = 0
        total = 0
        given_up = 0
        promised_more: set[str] = set()
        saved_fewer: set[str] = set()
        if not options["json"]:
            self._line(
                "This report changed nothing. It stands for the nightly jobs "
                "agentcc-log-retention, org-data-retention-enforcement and "
                "prune-old-live-view-events, and on Cloud for retention-soft-delete."
            )
            self._line(
                f"RETENTION_DELETES_DATA {_STATES[settings.RETENTION_DELETES_DATA]}"
            )
            self._line(
                self._row(
                    "organization",
                    "data",
                    "days",
                    "rows",
                    "oldest",
                    "hidden",
                    "contract",
                )
            )
        for expired in _all_expired(failed):
            windows += 1
            if expired.data == "simulation_recordings":
                recordings.append(expired)
            promised = None
            are_saved = False
            try:
                promised = _promised_days(expired)
                are_saved = promised is not None and _are_saved(expired)
            except Exception:  # noqa: BLE001 - the other organizations are still shown
                logger.exception(
                    "retention_contract_unread", org_id=expired.organization_id
                )
                failed.add(expired.organization_id)
            if promised is not None:
                fewer = saved_fewer if are_saved else promised_more
                fewer.add(expired.organization_id)
            elif expired.rows == 0 and expired.hidden == 0:
                continue
            total += expired.rows or 0
            given_up += expired.rows is None
            self._show(expired, promised, are_saved, options)
        turns = _live_view_turns()
        windows += 1
        if turns.rows != 0:
            total += turns.rows or 0
            given_up += turns.rows is None
            self._show(turns, None, False, options)
        if options["json"]:
            for org_id in sorted(failed):
                self._line(json.dumps({"organization_id": org_id, "unread": True}))
            return recordings
        if given_up:
            self._line(
                f"AT LEAST {total} rows would go. {given_up} of {windows} counts were "
                "given up, so the real number is larger."
            )
        else:
            self._line(f"{total} rows would go, found in {windows} counts.")
        self._line(
            "An Insight report goes by the age of the text it read itself. A younger one "
            "keeps the names and descriptions of its categories, also those that an "
            "older report found. Texts that were copied into an expired report or "
            "Instant eval stay in the database: they are hidden, not removed."
        )
        if promised_more:
            self._line(
                "DO NOT TURN THE DELETION ON. The contract of these organizations "
                'promises more days (last column, "contract") than the jobs go by: '
                + ", ".join(sorted(promised_more))
            )
        if saved_fewer:
            self._line(
                "For these organizations fewer days are saved than their contract "
                "promises. The saved days hold: " + ", ".join(sorted(saved_fewer))
            )
        if failed:
            self._line(
                "For these organizations some days cannot be read. What is not listed "
                "above would stay: " + ", ".join(sorted(failed))
            )
        return recordings

    def _show(self, expired: Expired, promised, are_saved: bool, options) -> None:
        oldest = expired.oldest.date().isoformat() if expired.oldest else None
        if options["json"]:
            self._line(
                json.dumps(
                    {
                        **asdict(expired),
                        "oldest": oldest,
                        "contract_days": promised,
                        "days_are_saved": are_saved,
                    }
                )
            )
            return
        self._line(
            self._row(
                expired.organization_id,
                expired.data,
                expired.days,
                "too many to count" if expired.rows is None else expired.rows,
                oldest or "-",
                "?" if expired.hidden is None else expired.hidden,
                promised or "",
            )
        )

    def _line(self, text: str) -> None:
        self.stdout.write(text)

    @staticmethod
    def _row(org, data, days, rows, oldest, hidden, contract) -> str:
        return (
            f"{org:<38}{data:<24}{days!s:>6}{rows!s:>20}  {oldest:<12}{hidden!s:>10}"
            f"{contract!s:>10}"
        ).rstrip()
