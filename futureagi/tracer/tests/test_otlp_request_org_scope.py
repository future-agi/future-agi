"""Cross-organization scope tests for OTLP and Langfuse ingestion views."""

from types import SimpleNamespace
from unittest.mock import patch

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from rest_framework import status

from tracer.views.http_otlp import OTLPTraceHTTPView
from tracer.views.langfuse_ingestion import LangfuseIngestionView
from tracer.views.otlp import OTLPTraceView


def _minimal_otlp_payload() -> bytes:
    req = ExportTraceServiceRequest()
    rs = req.resource_spans.add()
    ss = rs.scope_spans.add()
    span = ss.spans.add()
    span.name = "probe"
    span.trace_id = bytes.fromhex("01" * 16)
    span.span_id = bytes.fromhex("02" * 8)
    return req.SerializeToString()


def test_otlp_trace_view_uses_request_org_instead_of_user_org():
    bound_org = SimpleNamespace(id="org-bound")
    legacy_org = SimpleNamespace(id="org-legacy")
    body = _minimal_otlp_payload()
    request = SimpleNamespace(
        organization=bound_org,
        user=SimpleNamespace(id="user-1", organization=legacy_org),
        headers={"Content-Type": "application/x-protobuf"},
        content_type="application/x-protobuf",
        META={"CONTENT_TYPE": "application/x-protobuf"},
        body=body,
    )
    with (
        patch.dict("sys.modules", {"ee.usage.services.rate_limiter": None}),
        patch(
            "tracer.views.otlp.payload_storage.store",
            return_value="payload-key",
        ),
        patch(
            "tracer.views.otlp.bulk_create_observation_span_task.apply_async"
        ) as enqueue,
        patch(
            "tracer.utils.gateway_zdr.strip_gateway_spans_from_otlp_payload",
            side_effect=lambda payload, org_id: (payload, 1, 0),
        ) as strip_zdr,
    ):
        response = OTLPTraceView().post(request)

    assert response.status_code == status.HTTP_200_OK
    assert strip_zdr.call_args.args[1] == "org-bound"
    assert enqueue.call_args.kwargs["args"][1] == "org-bound"


def test_otlp_trace_view_refuses_when_request_org_is_missing():
    legacy_org = SimpleNamespace(id="org-legacy")
    request = SimpleNamespace(
        user=SimpleNamespace(id="user-1", organization=legacy_org),
        headers={"Content-Type": "application/x-protobuf"},
        content_type="application/x-protobuf",
        META={"CONTENT_TYPE": "application/x-protobuf"},
        body=_minimal_otlp_payload(),
    )
    response = OTLPTraceView().post(request)
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_otlp_trace_http_view_uses_request_org_and_refuses_unset():
    bound_org = SimpleNamespace(id="org-bound")
    legacy_org = SimpleNamespace(id="org-legacy")

    # Missing request.organization must fail closed (403) even when user.organization is set.
    missing_req = SimpleNamespace(
        user=SimpleNamespace(id="user-1", organization=legacy_org),
        data={"resourceSpans": []},
    )
    refused = OTLPTraceHTTPView().post(missing_req)
    assert refused.status_code == status.HTTP_403_FORBIDDEN

    # Bound request.organization wins over user.organization.
    bound_req = SimpleNamespace(
        organization=bound_org,
        user=SimpleNamespace(id="user-1", organization=legacy_org),
        data={"resourceSpans": []},
    )
    with (
        patch(
            "tracer.views.http_otlp.payload_storage.store",
            return_value="payload-key",
        ),
        patch(
            "tracer.views.http_otlp.bulk_create_observation_span_task.apply_async"
        ) as enqueue,
        patch(
            "tracer.utils.gateway_zdr.strip_gateway_spans_from_otlp_payload",
            side_effect=lambda payload, org_id: (payload, 1, 0),
        ) as strip_zdr,
    ):
        ok = OTLPTraceHTTPView().post(bound_req)

    assert ok.status_code == status.HTTP_200_OK
    assert strip_zdr.call_args.args[1] == "org-bound"
    assert enqueue.call_args.kwargs["args"][1] == "org-bound"


def test_langfuse_ingestion_view_refuses_when_request_org_is_unset():
    legacy_org = SimpleNamespace(id="org-legacy")
    request = SimpleNamespace(
        user=SimpleNamespace(id="user-1", organization=legacy_org),
        validated_data={"batch": [{"id": "evt-1", "type": "trace-create", "body": {}}]},
        data={"batch": [{"id": "evt-1", "type": "trace-create", "body": {}}]},
    )
    view = LangfuseIngestionView()
    response = view.post.__wrapped__(view, request)
    assert response.status_code == status.HTTP_403_FORBIDDEN
