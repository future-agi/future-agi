"""Response shapes for the public export-schedule API.

Every field is written out here. A schedule's stored destination and its
encrypted credentials are never passed through: only the provider, bucket and
prefix of a destination are read from it.
"""

from __future__ import annotations

from datetime import timedelta

from rest_framework import serializers

from tfc.utils.api_serializers import StrictInputSerializer
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.serializers.export_schedule import destination_type

INTERVAL_LENGTH = {"hourly": timedelta(hours=1), "daily": timedelta(days=1)}
RUN_HISTORY_LIMIT = 20
ERROR_CLASSES = ("timeout", "queue_expired", "failed")


def error_class(job: BulkExportJob) -> str | None:
    """A fixed class for a failed run. The run's error text is never returned."""
    if job.status != "failed":
        return None
    text = (job.error or "").lower()
    if "timed out" in text or "deadline" in text:
        return "timeout"
    if "queue" in text:
        return "queue_expired"
    return "failed"


class PublicExportDestinationSerializer(serializers.Serializer):
    provider = serializers.CharField()
    bucket = serializers.CharField(allow_null=True)
    prefix = serializers.CharField(allow_null=True)


class PublicExportScheduleRunSerializer(serializers.Serializer):
    started_at = serializers.DateTimeField(allow_null=True)
    finished_at = serializers.DateTimeField(allow_null=True)
    status = serializers.CharField()
    row_count = serializers.IntegerField()
    error_class = serializers.ChoiceField(choices=ERROR_CLASSES, allow_null=True)


class PublicExportScheduleSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    row_type = serializers.CharField()
    format = serializers.CharField()
    compression = serializers.CharField()
    cadence = serializers.CharField()
    enabled = serializers.BooleanField()
    destination = PublicExportDestinationSerializer()
    last_run_at = serializers.DateTimeField(allow_null=True)
    last_status = serializers.CharField(allow_null=True)
    next_run_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()


class PublicExportScheduleDetailSerializer(PublicExportScheduleSerializer):
    runs = PublicExportScheduleRunSerializer(many=True)


class PublicExportScheduleListSerializer(serializers.Serializer):
    results = PublicExportScheduleSerializer(many=True)


class PublicExportScheduleListQuerySerializer(StrictInputSerializer):
    pass


class PublicExportScheduleActionRequestSerializer(StrictInputSerializer):
    """Pause and resume take no body."""


def _destination(schedule: ExportSchedule) -> dict:
    stored = schedule.destination if isinstance(schedule.destination, dict) else {}
    return {
        "provider": str(destination_type(stored)),
        "bucket": stored.get("bucket"),
        "prefix": stored.get("prefix"),
    }


def schedule_payload(schedule: ExportSchedule, last_status: str | None) -> dict:
    next_run_at = None
    if schedule.enabled:
        anchor = schedule.last_run_at or schedule.created_at
        next_run_at = anchor + INTERVAL_LENGTH[schedule.interval]
    return {
        "id": schedule.id,
        "row_type": schedule.row_type,
        "format": schedule.format,
        "compression": schedule.compression,
        "cadence": schedule.interval,
        "enabled": schedule.enabled,
        "destination": _destination(schedule),
        "last_run_at": schedule.last_run_at,
        "last_status": last_status,
        "next_run_at": next_run_at,
        "created_at": schedule.created_at,
    }


def run_payload(job: BulkExportJob) -> dict:
    return {
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "status": job.status,
        "row_count": job.row_count,
        "error_class": error_class(job),
    }
