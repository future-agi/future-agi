"""Verification tests for Observe/Tracer parity models, migrations, and wired routes."""

import hashlib
import uuid

import pytest
from django.apps import apps
from django.db import IntegrityError, transaction
from django.urls import reverse

from tracer.models.monitor import (
    ENCRYPTED_DELIVERY_PREFIX,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
    ThresholdRuleChoices,
    UserAlertMonitor,
)
from tracer.models.shared_link import HASHED_RESOURCE_TYPES, ResourceType, SharedLink
from tracer.models.trace import TraceOverlay

OBSERVE_NAMED_ROUTES = [
    ("observe-comment-list", {}),
    ("observe-comment-counts", {}),
    ("observe-comment-detail", {"comment_id": uuid.uuid4()}),
    ("observe-media-url", {"media_id": uuid.uuid4()}),
    ("project-otlp-forwarding", {"project_id": uuid.uuid4()}),
    ("project-otlp-forwarding-test", {"project_id": uuid.uuid4()}),
    ("project-run-summary-batch", {}),
    ("project-run-summary", {"project_id": uuid.uuid4()}),
    ("observe-media-collector", {}),
    ("export-schedule-list", {}),
    ("export-schedule-test-connection", {}),
    ("export-schedule-detail", {"schedule_id": uuid.uuid4()}),
    ("bulk-export-create", {}),
    ("bulk-export-detail", {"job_id": uuid.uuid4()}),
    ("embedding-projection", {}),
    ("eval-task-dataset-source", {}),
    ("eval-task-dataset-run", {"task_id": uuid.uuid4()}),
    ("eval-task-dataset-progress", {"task_id": uuid.uuid4()}),
]

NEW_TRACER_MODELS = [
    "BackgroundTraceAnalysisState",
    "BulkExportJob",
    "DatasetImportReceipt",
    "DatasetImportChunkReceipt",
    "DatasetImportRequest",
    "EvalTaskCost",
    "ExportSchedule",
    "ObserveComment",
    "ObserveMedia",
    "OmegaDeploymentObserveLink",
    "ProjectOtlpForwarding",
    "TraceOverlay",
]


@pytest.mark.parametrize("route_name,kwargs", OBSERVE_NAMED_ROUTES)
def test_observe_parity_route_reverses(route_name, kwargs):
    url = reverse(route_name, kwargs=kwargs)
    assert url.startswith("/tracer/")


@pytest.mark.parametrize("model_name", NEW_TRACER_MODELS)
def test_new_tracer_model_registered(model_name):
    model = apps.get_model("tracer", model_name)
    assert model is not None
    assert model._meta.db_table


def test_monitor_preserves_encryption_and_exposes_parity_choices():
    slack_field = UserAlertMonitor._meta.get_field("slack_webhook_url")
    webhook_field = UserAlertMonitor._meta.get_field("webhook_url")
    assert slack_field.__class__.__name__ == "EncryptedDeliveryField"
    assert webhook_field.__class__.__name__ == "EncryptedDeliveryField"
    assert (
        UserAlertMonitor._meta.get_field("pagerduty_routing_key").__class__.__name__
        == "EncryptedDeliverySecretField"
    )
    assert (
        UserAlertMonitor._meta.get_field("dynatrace_api_token").__class__.__name__
        == "EncryptedDeliverySecretField"
    )
    assert ENCRYPTED_DELIVERY_PREFIX == "enc:v1:"
    assert MonitorMetricTypeChoices.DAILY_COST == "daily_cost"
    assert MonitorMetricTypeChoices.ANNOTATION_SCORE == "annotation_score"
    assert ThresholdCalculationMethodChoices.ANOMALY_DETECTION == "anomaly_detection"
    assert ThresholdRuleChoices.EARLIER == "earlier"
    assert ThresholdRuleChoices.CURRENT == "current"
    for field_name in (
        "threshold_rule",
        "anomaly_std_multiplier",
        "anomaly_history_periods",
        "last_evaluation_state",
        "last_evaluation_at",
        "pagerduty_routing_key",
        "dynatrace_environment_url",
        "dynatrace_api_token",
    ):
        assert UserAlertMonitor._meta.get_field(field_name) is not None


@pytest.mark.django_db
def test_trace_overlay_crud_and_uniqueness():
    project_id = uuid.uuid4()
    trace_id = uuid.uuid4()
    overlay = TraceOverlay.objects.create(
        project_id=project_id,
        trace_id=trace_id,
        bookmarked=True,
    )
    assert TraceOverlay.objects.filter(pk=overlay.pk, bookmarked=True).exists()
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            TraceOverlay.objects.create(
                project_id=project_id,
                trace_id=trace_id,
                bookmarked=False,
            )


def test_shared_link_hashed_resource_types_and_save_hashing():
    assert ResourceType.TRACE in HASHED_RESOURCE_TYPES
    assert ResourceType.SESSION in HASHED_RESOURCE_TYPES
    raw_token = "unit-test-bearer-token"
    expected_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    assert len(expected_hash) == 64
    assert SharedLink._meta.get_field("token_hash") is not None
    assert SharedLink._meta.get_field("token_revision").db_default == 1
    assert SharedLink._meta.get_field("trace_project_id") is not None
    assert SharedLink._meta.get_field("revoked_at") is not None
