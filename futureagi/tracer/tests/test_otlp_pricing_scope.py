"""Verify the authenticated scope at standard OTLP admission and resolution."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from rest_framework.test import APIRequestFactory, force_authenticate

from tracer.views.otlp import OTLPTraceView


@pytest.mark.parametrize(
    "scope,status",
    [
        ("authorized", 200),
        ("wrong_workspace", 403),
        ("no_org", 403),
        ("no_workspace", 403),
    ],
)
def test_standard_otlp_enqueues_only_the_authenticated_scope(scope, status):
    proto = ExportTraceServiceRequest()
    proto.resource_spans.add().scope_spans.add().spans.add(name="test")
    request = APIRequestFactory().post(
        "/v1/traces", proto.SerializeToString(), content_type="application/x-protobuf"
    )
    legacy = SimpleNamespace(id="profile-org")
    auth_org = SimpleNamespace(id="request-org")
    user = SimpleNamespace(id="user", organization=legacy, is_authenticated=True)
    force_authenticate(request, user=user)
    request.organization = None if scope == "no_org" else auth_org
    workspace_org = legacy if scope == "wrong_workspace" else auth_org
    request.workspace = (
        None
        if scope == "no_workspace"
        else SimpleNamespace(id="workspace", organization_id=workspace_org.id)
    )
    with (
        patch("tracer.views.otlp.payload_storage") as store,
        patch(
            "tracer.views.otlp.bulk_create_observation_span_task.apply_async"
        ) as enqueue,
        patch.dict("sys.modules", {"ee.usage.services.rate_limiter": None}),
    ):
        store.store.return_value = "key"
        assert OTLPTraceView.as_view()(request).status_code == status
        if status == 200:
            enqueue.assert_called_once_with(
                args=["key", "request-org", "user", "workspace", "json"],
                queue="trace_ingestion",
            )
        else:
            store.store.assert_not_called()
            enqueue.assert_not_called()
