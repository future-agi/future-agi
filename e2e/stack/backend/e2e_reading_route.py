"""E2E-image-only reading direct-route fixture and structured route-log capture.

Absent from the release backend image. Provides two test-only seams on the
distributed E2E stack without altering product code:

1. Per-customer-organization override for ``sandbox_ephemeral_key._resolve_platform_org_id``
   so a test org can bind to its own freshly provisioned platform org (minting
   real temporary keys on ``agentcc-gateway``) or force the no-key backend-route
   launch path, leaving every other E2E organization untouched.
2. Allowlisted non-secret recording in Redis of ``agent_reading_model_route_selected``,
   ``reading_model_used_backend_route``, and ``/simulate/api/agent-reading-model/``
   request counts so E2E flows can assert route behavior across ``worker-reading``
   and ``backend`` containers.
"""

from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, ClassVar

from asgiref.sync import sync_to_async
from django.core.cache import cache
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

OVERRIDE_KEY_PREFIX = "e2e:reading_route_override:"
LAUNCH_LOGS_KEY_PREFIX = "e2e:reading_route_launch_logs:"
BACKEND_LOGS_KEY_PREFIX = "e2e:reading_route_backend_logs:"
BACKEND_CALLS_KEY_PREFIX = "e2e:reading_route_backend_calls:"
RECORD_TTL_SECONDS = 600
MAX_RECORDS_PER_KEY = 200

_override_platform_org: ContextVar[str | None] = ContextVar(
    "_e2e_reading_route_platform_org", default=None
)
_current_launch_org: ContextVar[str | None] = ContextVar(
    "_e2e_reading_route_launch_org", default=None
)
_hooks_lock = threading.Lock()
_hooks_installed = False
_fallback_store_lock = threading.Lock()
_logger = logging.getLogger(__name__)


def _override_cache_key(customer_org_id: str) -> str:
    return f"{OVERRIDE_KEY_PREFIX}{customer_org_id}"


def _launch_logs_key(organization_id: str, sandbox_id: str) -> str:
    return f"{LAUNCH_LOGS_KEY_PREFIX}{organization_id}:{sandbox_id}"


def _backend_logs_key(organization_id: str) -> str:
    return f"{BACKEND_LOGS_KEY_PREFIX}{organization_id}"


def _backend_calls_key(organization_id: str) -> str:
    return f"{BACKEND_CALLS_KEY_PREFIX}{organization_id}"


def _redis_client_and_key(cache_key: str) -> tuple[Any, str] | None:
    """Return ``(raw_redis_client, full_key)`` when django-redis backs ``cache``."""
    client_wrapper = getattr(cache, "client", None)
    get_client = getattr(client_wrapper, "get_client", None)
    make_key = getattr(cache, "make_key", None)
    if not callable(get_client) or not callable(make_key):
        return None
    try:
        raw = get_client(write=True)
    except Exception:  # noqa: BLE001 - fall back to cache get/set in unit tests
        return None
    if not hasattr(raw, "rpush") or not hasattr(raw, "lrange"):
        return None
    return raw, make_key(cache_key)


def _append_record(cache_key: str, item: dict[str, Any]) -> None:
    encoded = json.dumps(item, separators=(",", ":"))
    redis_pair = _redis_client_and_key(cache_key)
    if redis_pair is not None:
        raw, full_key = redis_pair
        try:
            pipe = raw.pipeline()
            pipe.rpush(full_key, encoded)
            pipe.ltrim(full_key, -MAX_RECORDS_PER_KEY, -1)
            pipe.expire(full_key, RECORD_TTL_SECONDS)
            pipe.execute()
            return
        except Exception:  # noqa: BLE001 - best-effort E2E capture
            _logger.debug(
                "e2e reading_route redis append failed; falling back to cache"
            )
    with _fallback_store_lock:
        try:
            current = cache.get(cache_key)
            records = list(current) if isinstance(current, list) else []
            records.append(item)
            if len(records) > MAX_RECORDS_PER_KEY:
                records = records[-MAX_RECORDS_PER_KEY:]
            cache.set(cache_key, records, RECORD_TTL_SECONDS)
        except Exception:  # noqa: BLE001 - best-effort E2E capture never masks responses
            _logger.debug("e2e reading_route fallback cache append failed")


def _read_records(cache_key: str) -> list[dict[str, Any]]:
    redis_pair = _redis_client_and_key(cache_key)
    if redis_pair is not None:
        raw, full_key = redis_pair
        try:
            items = raw.lrange(full_key, 0, -1)
            out: list[dict[str, Any]] = []
            for raw_item in items:
                text = (
                    raw_item.decode("utf-8", errors="replace")
                    if isinstance(raw_item, bytes)
                    else str(raw_item)
                )
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    out.append(parsed)
            return out
        except Exception:  # noqa: BLE001 - fall back to cache.get
            _logger.debug("e2e reading_route redis read failed; falling back to cache")
    stored = cache.get(cache_key)
    if isinstance(stored, list):
        return [item for item in stored if isinstance(item, dict)]
    return []


class _CapturingLogger:
    def __init__(self, wrapped: Any, on_info) -> None:
        self._wrapped = wrapped
        self._on_info = on_info

    def info(self, event: Any = None, *args: Any, **kw: Any) -> Any:
        try:
            if isinstance(event, str):
                self._on_info(event, kw)
        except Exception:  # noqa: BLE001 - E2E capture never interferes with logging
            _logger.debug("e2e reading_route log capture failed")
        return self._wrapped.info(event, *args, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


def _capture_launch_log(event: str, kw: dict[str, Any]) -> None:
    if event != "agent_reading_model_route_selected":
        return
    sandbox_id = str(kw.get("sandbox_id") or "").strip()
    org_id = str(kw.get("organization_id") or _current_launch_org.get() or "").strip()
    if not sandbox_id or not org_id:
        return
    _append_record(
        _launch_logs_key(org_id, sandbox_id),
        {
            "event": event,
            "route": str(kw.get("route") or ""),
            "reason": str(kw.get("reason") or ""),
            "sandbox_id": sandbox_id,
            "organization_id": org_id,
            "run_id": str(kw.get("run_id") or ""),
            "reading": str(kw.get("reading") or ""),
        },
    )


def _capture_backend_route_log(event: str, kw: dict[str, Any]) -> None:
    if event != "reading_model_used_backend_route":
        return
    organization_id = str(kw.get("organization_id") or "").strip()
    if not organization_id:
        return
    _append_record(
        _backend_logs_key(organization_id),
        {
            "event": event,
            "detail": str(kw.get("detail") or ""),
            "label": str(kw.get("label") or ""),
            "organization_id": organization_id,
            "model": str(kw.get("model") or ""),
            "endpoint": str(kw.get("endpoint") or ""),
        },
    )


def install_e2e_reading_route_hooks() -> None:
    """Install idempotent E2E-only hooks on sandbox key resolution, logs, and model view."""
    global _hooks_installed
    if _hooks_installed:
        return
    with _hooks_lock:
        if _hooks_installed:
            return
        from simulate.services import agent_reading_sandbox, sandbox_ephemeral_key
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.views import reading_model

        orig_resolve_org = sandbox_ephemeral_key._resolve_platform_org_id
        orig_issue_key = sandbox_ephemeral_key.issue_platform_sandbox_key

        def _e2e_resolve_platform_org_id() -> str | None:
            override = _override_platform_org.get()
            if override is not None:
                return override or None
            return orig_resolve_org()

        def _e2e_issue_platform_sandbox_key(*args: Any, **kwargs: Any):
            customer_org = kwargs.get("customer_organization_id")
            override = (
                cache.get(_override_cache_key(str(customer_org)))
                if customer_org
                else None
            )
            if not isinstance(override, dict):
                return orig_issue_key(*args, **kwargs)
            resolved = (
                ""
                if override.get("disable_direct_key")
                else str(override.get("platform_org_id") or "").strip()
            )
            token = _override_platform_org.set(resolved)
            try:
                return orig_issue_key(*args, **kwargs)
            finally:
                _override_platform_org.reset(token)

        sandbox_ephemeral_key._resolve_platform_org_id = _e2e_resolve_platform_org_id
        sandbox_ephemeral_key.issue_platform_sandbox_key = (
            _e2e_issue_platform_sandbox_key
        )
        agent_reading_sandbox.issue_platform_sandbox_key = (
            _e2e_issue_platform_sandbox_key
        )

        orig_sandbox = agent_reading_sandbox._sandbox

        @contextmanager
        def _e2e_sandbox(*args: Any, **kwargs: Any):
            org = kwargs.get("organization_id")
            token = _current_launch_org.set(str(org).strip() if org else None)
            try:
                with orig_sandbox(*args, **kwargs) as ready:
                    yield ready
            finally:
                _current_launch_org.reset(token)

        agent_reading_sandbox._sandbox = _e2e_sandbox

        agent_reading_sandbox.logger = _CapturingLogger(
            agent_reading_sandbox.logger, _capture_launch_log
        )
        reading_model.logger = _CapturingLogger(
            reading_model.logger, _capture_backend_route_log
        )

        orig_post = reading_model.AgentReadingModelView.post

        async def _e2e_post(self, request, endpoint: str):
            grant = getattr(request, "auth", None)
            status_code = 500
            error_code = ""
            try:
                response = await orig_post(self, request, endpoint)
                status_code = int(getattr(response, "status_code", 200))
                return response
            except HostedHarnessError as exc:
                status_code = int(exc.status_code)
                error_code = str(exc.code or "")
                raise
            finally:
                org_id = str(getattr(grant, "organization_id", "") or "").strip()
                if org_id:
                    await sync_to_async(_append_record, thread_sensitive=False)(
                        _backend_calls_key(org_id),
                        {
                            "label": str(getattr(grant, "label", "") or ""),
                            "organization_id": org_id,
                            "endpoint": str(endpoint or ""),
                            "status": status_code,
                            "error": error_code,
                        },
                    )

        reading_model.AgentReadingModelView.post = _e2e_post
        _hooks_installed = True


class E2EReadingRouteOverrideRequest(serializers.Serializer):
    platform_org_id = serializers.UUIDField(required=False, allow_null=True)
    disable_direct_key = serializers.BooleanField(required=False, default=False)
    reset = serializers.BooleanField(required=False, default=False)


class E2EReadingRouteOverrideView(APIView):
    permission_classes: ClassVar[list[type]] = [IsAuthenticated]

    def post(self, request):
        serializer = E2EReadingRouteOverrideRequest(data=request.data)
        serializer.is_valid(raise_exception=True)
        organization = (
            getattr(request, "organization", None) or request.user.organization
        )
        org_id = str(organization.id)
        data = serializer.validated_data
        if data.get("reset"):
            cache.delete(_override_cache_key(org_id))
            return Response({"organization_id": org_id, "reset": True})
        platform_org = data.get("platform_org_id")
        record = {
            "platform_org_id": str(platform_org) if platform_org is not None else None,
            "disable_direct_key": bool(data.get("disable_direct_key")),
        }
        cache.set(_override_cache_key(org_id), record, RECORD_TTL_SECONDS)
        return Response({"organization_id": org_id, **record})


class E2EReadingRouteLogsView(APIView):
    permission_classes: ClassVar[list[type]] = [IsAuthenticated]

    def get(self, request):
        organization = (
            getattr(request, "organization", None) or request.user.organization
        )
        org_id = str(organization.id)
        sandbox_id = str(request.query_params.get("sandbox_id") or "").strip()
        scan_id = str(request.query_params.get("scan_id") or "").strip()
        launch_logs = (
            _read_records(_launch_logs_key(org_id, sandbox_id)) if sandbox_id else []
        )
        backend_logs = _read_records(_backend_logs_key(org_id))
        backend_calls = _read_records(_backend_calls_key(org_id))
        if scan_id:
            needle = f"futureagi.agent_scan={scan_id}"
            backend_logs = [
                item for item in backend_logs if needle in str(item.get("label") or "")
            ]
            backend_calls = [
                item for item in backend_calls if needle in str(item.get("label") or "")
            ]
        return Response(
            {
                "launchLogs": launch_logs,
                "backendRouteLogs": backend_logs,
                "backendModelCalls": backend_calls,
            }
        )
