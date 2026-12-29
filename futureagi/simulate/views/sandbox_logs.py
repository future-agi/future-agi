"""HTTP views and shared helpers for reading and downloading normalized sandbox logs."""

from __future__ import annotations

import re
from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from django.http import HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.models import AgentDefinition, AgentScan, AgentVersion
from simulate.selectors.held_back import coding_agent_reader
from simulate.serializers.sandbox_logs import (
    SandboxLogQuerySerializer,
    SandboxLogResponseSerializer,
)
from simulate.services.sandbox_logs import (
    DEFAULT_LOG_LIMIT,
    MAX_DOWNLOAD_LINES,
    SandboxLogFilters,
    build_job_sandbox_logs,
    build_scan_sandbox_logs,
    build_trial_sandbox_logs,
    build_unavailable_sandbox_logs,
    build_version_preflight_sandbox_logs,
    render_sandbox_log_json,
    render_sandbox_log_text,
    resolve_call_job,
    resolve_execution_host,
)
from simulate.views.run_results_v3 import _call_for_request, _execution_for_request
from simulate.views.scoping import request_read_scope
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    ApiErrorWithDetailsResponseSerializer,
)

_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _not_found_response(message: str) -> Response:
    return Response(
        build_error_envelope(message, status_code=status.HTTP_404_NOT_FOUND),
        status=status.HTTP_404_NOT_FOUND,
    )


def refuse_coding_agent_logs(request: Any) -> Response | None:
    """Coding agents (API keys or restricted MCP OAuth sign-ins) may never read raw
    sandbox logs (held-back leak prevention)."""
    if coding_agent_reader(request) is not None:
        return Response(
            build_error_envelope(
                "Coding agents cannot read raw sandbox logs.",
                status_code=status.HTTP_403_FORBIDDEN,
                code="sandbox_logs_forbidden",
            ),
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def safe_download_filename(stem: str, extension: str) -> str:
    """Sanitize a download filename so ``Content-Disposition`` can never be injected."""
    cleaned = _UNSAFE_FILENAME_CHARS.sub("-", str(stem or "")).strip(".-")
    cleaned = cleaned[:80] or "sandbox-logs"
    clean_ext = _UNSAFE_FILENAME_CHARS.sub("", str(extension or "log"))[:12] or "log"
    return f"{cleaned}.{clean_ext}"


def _optional_non_negative_int(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val >= 0 else None


def _optional_bool(raw: Any) -> bool | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    lowered = str(raw).strip().lower()
    if lowered in {"1", "true", "yes"}:
        return True
    if lowered in {"0", "false", "no"}:
        return False
    return None


def filters_from_request(request: Any) -> tuple[SandboxLogFilters, str | None]:
    query = getattr(request, "validated_query_data", None) or {}
    raw_params = getattr(request, "query_params", {}) or {}
    download = query.get("download") or None
    explicit_limit = "limit" in raw_params
    limit = (
        int(query.get("limit") or DEFAULT_LOG_LIMIT)
        if explicit_limit or not download
        else MAX_DOWNLOAD_LINES
    )
    after_sequence = _optional_non_negative_int(
        query.get("after_sequence")
        if "after_sequence" in query
        else raw_params.get("after_sequence")
    )
    before_sequence = _optional_non_negative_int(
        query.get("before_sequence")
        if "before_sequence" in query
        else raw_params.get("before_sequence")
    )
    tail = _optional_bool(
        query.get("tail") if "tail" in query else raw_params.get("tail")
    )
    if download:
        tail = False
    filters = SandboxLogFilters(
        attempt=query.get("attempt"),
        levels=frozenset(query.get("level") or ()),
        sources=frozenset(query.get("source") or ()),
        q=str(query.get("q") or "").strip(),
        world=str(query.get("world") or "").strip(),
        trial_key=str(query.get("trial_key") or "").strip(),
        limit=limit,
        cursor=int(query.get("cursor") or 0),
        after_sequence=after_sequence,
        before_sequence=before_sequence,
        tail=tail,
    )
    return filters, download


def sandbox_log_response(
    request: Any,
    payload: dict[str, Any],
    *,
    download: str | None = None,
    filename_stem: str = "sandbox-logs",
) -> HttpResponse | Response:
    """Return JSON Response, bounded plain-text attachment, or bounded JSON attachment."""
    serialized = SandboxLogResponseSerializer(payload).data
    if download == "text":
        body = render_sandbox_log_text(serialized)
        filename = safe_download_filename(filename_stem, "log")
        response = HttpResponse(body, content_type="text/plain; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response
    if download == "json":
        query = getattr(request, "validated_query_data", None) or {}
        cursor = int(query.get("cursor") or 0)
        body = render_sandbox_log_json(serialized, cursor=cursor)
        filename = safe_download_filename(filename_stem, "json")
        response = HttpResponse(body, content_type="application/json; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response
    return Response(serialized)


class RunSandboxLogsV3View(APIView):
    """GET /simulate/v3/test-executions/<test_execution_id>/sandbox-logs/."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=SandboxLogQuerySerializer,
        responses={
            200: SandboxLogResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
        operation_id="simulate_v3_test_execution_sandbox_logs",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        refused = refuse_coding_agent_logs(request)
        if refused is not None:
            return refused
        execution = _execution_for_request(request, test_execution_id)
        try:
            job = execution.hosted_harness_job
        except ObjectDoesNotExist:
            job = None
        if job is not None and (job.deleted or job.verify_of_id is not None):
            return _not_found_response("Sandbox logs not found")
        filters, download = filters_from_request(request)
        if job is None:
            payload = build_unavailable_sandbox_logs(
                scope="run",
                title=str(
                    getattr(execution.run_test, "name", "")
                    or f"Run {str(execution.id)[:8]}"
                ),
                reason="no_sandbox_job",
                host=resolve_execution_host(execution),
            )
        else:
            from simulate.services.harness_failure_attribution import viewer_audience

            payload = build_job_sandbox_logs(
                job, scope="run", filters=filters, audience=viewer_audience(request)
            )
        return sandbox_log_response(
            request,
            payload,
            download=download,
            filename_stem=f"run-{execution.id}",
        )


class CallSandboxLogsV3View(APIView):
    """GET /simulate/v3/call-executions/<call_execution_id>/sandbox-logs/."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=SandboxLogQuerySerializer,
        responses={
            200: SandboxLogResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
        operation_id="simulate_v3_call_execution_sandbox_logs",
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        refused = refuse_coding_agent_logs(request)
        if refused is not None:
            return refused
        call = _call_for_request(request, call_execution_id)
        job = resolve_call_job(call)
        if job is not None and (job.deleted or job.verify_of_id is not None):
            return _not_found_response("Sandbox logs not found")
        filters, download = filters_from_request(request)
        payload = build_trial_sandbox_logs(call, filters=filters)
        return sandbox_log_response(
            request,
            payload,
            download=download,
            filename_stem=f"trial-{call.id}",
        )


class AgentScanLogsView(APIView):
    """GET /simulate/agents/scan/<scan_id>/logs/."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=SandboxLogQuerySerializer,
        responses={
            200: SandboxLogResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
        operation_id="simulate_agent_scan_logs",
    )
    def get(self, request, scan_id, *args, **kwargs):
        refused = refuse_coding_agent_logs(request)
        if refused is not None:
            return refused
        scope = request_read_scope(request)
        if scope is None:
            return _not_found_response("Scan not found")
        organization, in_workspace = scope
        scan = AgentScan.no_workspace_objects.filter(
            in_workspace,
            id=scan_id,
            organization=organization,
        ).first()
        if scan is None:
            return _not_found_response("Scan not found")
        filters, download = filters_from_request(request)
        payload = build_scan_sandbox_logs(scan, filters=filters)
        return sandbox_log_response(
            request,
            payload,
            download=download,
            filename_stem=f"scan-{scan.id}",
        )


class AgentVersionPreflightLogsView(APIView):
    """GET /simulate/agent-definitions/<agent_id>/versions/<version_id>/logs/."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=SandboxLogQuerySerializer,
        responses={
            200: SandboxLogResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
        operation_id="simulate_agent_version_preflight_logs",
    )
    def get(self, request, agent_id, version_id, *args, **kwargs):
        refused = refuse_coding_agent_logs(request)
        if refused is not None:
            return refused
        scope = request_read_scope(request, model=AgentDefinition)
        if scope is None:
            return _not_found_response("Agent definition not found")
        organization, in_workspace = scope
        agent = AgentDefinition.no_workspace_objects.filter(
            in_workspace,
            id=agent_id,
            organization=organization,
            deleted=False,
        ).first()
        if agent is None:
            return _not_found_response("Agent definition not found")
        version = AgentVersion.no_workspace_objects.filter(
            id=version_id,
            agent_definition=agent,
            deleted=False,
        ).first()
        if version is None:
            return _not_found_response("Agent version not found")
        filters, download = filters_from_request(request)
        payload = build_version_preflight_sandbox_logs(version, filters=filters)
        return sandbox_log_response(
            request,
            payload,
            download=download,
            filename_stem=f"agent-version-{version.id}",
        )
