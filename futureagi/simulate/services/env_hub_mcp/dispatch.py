"""Never-leak in-process dispatcher from MCP tools to `EnvHubPublic*View` classes.

Every read-only Hub MCP tool that reads catalog/environment/task data executes
against Atharva's existing `EnvHubPublic*View` classes through a fixed route
allowlist keyed strictly by tool name. Callers can never specify a URL path,
HTTP method, or arbitrary route.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from django.urls import Resolver404, resolve
from rest_framework.test import APIRequestFactory

from omega_hub import semver
from simulate.services.env_hub_mcp.contracts import ToolError, ToolErrorCode
from simulate.views.env_hub import (
    EnvHubPublicAPIView,
    EnvHubPublicEnvironmentDetailView,
    EnvHubPublicEnvironmentListView,
    EnvHubPublicEnvironmentReplaysView,
    EnvHubPublicEnvironmentTasksView,
)

__all__ = [
    "PUBLIC_REF_PATTERN",
    "PUBLIC_REF_RE",
    "SEMVER_PATTERN",
    "SEMVER_RE",
    "dispatch_public_read",
    "parse_public_ref",
    "validate_semver",
]

# Strict `@handle/name` pattern matching Hub publisher/entry naming rules.
# Uses `\Z` (not `$`) so trailing newlines are rejected.
PUBLIC_REF_PATTERN: Final[str] = r"^@[a-z][a-z0-9-]{1,38}/[a-z][a-z0-9-]{2,39}$"
PUBLIC_REF_RE: Final[re.Pattern[str]] = re.compile(
    r"^@([a-z][a-z0-9-]{1,38})/([a-z][a-z0-9-]{2,39})\Z",
    re.ASCII,
)

SEMVER_PATTERN: Final[str] = rf"^{semver.PATTERN}$"
SEMVER_RE: Final[re.Pattern[str]] = re.compile(rf"^{semver.PATTERN}\Z", re.ASCII)

_INTERNAL_HOST: Final[str] = "localhost"
_REQUEST_FACTORY = APIRequestFactory()


@dataclass(frozen=True)
class _AllowedPublicRoute:
    path_template: str
    expected_slashes: int
    view_cls: type[EnvHubPublicAPIView]
    url_name: str
    requires_ref: bool


# Fixed route allowlist keyed strictly by MCP tool name.
_ALLOWED_ROUTES: Final[Mapping[str, _AllowedPublicRoute]] = {
    "search_environments": _AllowedPublicRoute(
        path_template="/simulate/api/hub/public/environments/",
        expected_slashes=6,
        view_cls=EnvHubPublicEnvironmentListView,
        url_name="simulate:env-hub-public-environments",
        requires_ref=False,
    ),
    "get_environment": _AllowedPublicRoute(
        path_template="/simulate/api/hub/public/environments/{handle}/{name}/",
        expected_slashes=8,
        view_cls=EnvHubPublicEnvironmentDetailView,
        url_name="simulate:env-hub-public-environment-detail",
        requires_ref=True,
    ),
    "list_environment_tasks": _AllowedPublicRoute(
        path_template="/simulate/api/hub/public/environments/{handle}/{name}/tasks/",
        expected_slashes=9,
        view_cls=EnvHubPublicEnvironmentTasksView,
        url_name="simulate:env-hub-public-environment-tasks",
        requires_ref=True,
    ),
    "get_environment_task": _AllowedPublicRoute(
        path_template="/simulate/api/hub/public/environments/{handle}/{name}/tasks/",
        expected_slashes=9,
        view_cls=EnvHubPublicEnvironmentTasksView,
        url_name="simulate:env-hub-public-environment-tasks",
        requires_ref=True,
    ),
    "get_environment_quickstart": _AllowedPublicRoute(
        path_template="/simulate/api/hub/public/environments/{handle}/{name}/",
        expected_slashes=8,
        view_cls=EnvHubPublicEnvironmentDetailView,
        url_name="simulate:env-hub-public-environment-detail",
        requires_ref=True,
    ),
    "list_environment_replays": _AllowedPublicRoute(
        path_template="/simulate/api/hub/public/environments/{handle}/{name}/replays/",
        expected_slashes=9,
        view_cls=EnvHubPublicEnvironmentReplaysView,
        url_name="simulate:env-hub-public-environment-replays",
        requires_ref=True,
    ),
}


def parse_public_ref(ref: Any) -> tuple[str, str]:
    """Validate an `@handle/name` reference and return `(handle, name)`."""
    if not isinstance(ref, str):
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            "ref must be a string matching '@handle/name'.",
        )
    match = PUBLIC_REF_RE.fullmatch(ref)
    if match is None:
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            "Invalid environment ref; expected '@handle/name' with lowercase letters, digits, and hyphens.",
        )
    return match.group(1), match.group(2)


def validate_semver(version: Any) -> str | None:
    """Validate an optional strict `MAJOR.MINOR.PATCH` semver string."""
    if version is None:
        return None
    if not isinstance(version, str) or SEMVER_RE.fullmatch(version) is None:
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            "Invalid version; expected strict MAJOR.MINOR.PATCH semver.",
        )
    return version


def _encode_query_params(
    params: Mapping[str, Any] | None,
) -> dict[str, str]:
    if not params:
        return {}
    encoded: dict[str, str] = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            encoded[key] = "true" if value else "false"
        else:
            encoded[key] = str(value)
    return encoded


def _sanitize_validation_message(data: Any) -> str:
    if isinstance(data, Mapping):
        for key, value in data.items():
            if isinstance(value, list) and value:
                return f"{key}: {value[0]}"
            if isinstance(value, str) and value:
                return f"{key}: {value}"
    return "Invalid query parameters."


def dispatch_public_read(
    tool_name: str,
    *,
    ref: str | None = None,
    version: str | None = None,
    query_params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute an allowlisted read against the corresponding `EnvHubPublic*View`.

    Validates `ref` and `version` before path construction, verifies Django URL
    resolution and exact path segment count, and maps 404/410 responses to typed
    `ToolError` exceptions without ever leaking private fields.
    """
    route = _ALLOWED_ROUTES.get(tool_name)
    if route is None:
        raise ToolError(
            ToolErrorCode.INTERNAL_ERROR,
            f"Tool '{tool_name}' is not bound to an allowlisted public route.",
        )

    expected_kwargs: dict[str, str] = {}
    if route.requires_ref:
        handle, name = parse_public_ref(ref)
        path = route.path_template.format(handle=handle, name=name)
        expected_kwargs = {"handle": handle, "name": name}
    else:
        if ref is not None:
            raise ToolError(
                ToolErrorCode.INVALID_ARGUMENT,
                f"Tool '{tool_name}' does not accept a ref parameter.",
            )
        path = route.path_template

    merged_query: dict[str, Any] = dict(query_params or {})
    validated_version = validate_semver(version)
    if validated_version is not None:
        merged_query["version"] = validated_version

    encoded_query = _encode_query_params(merged_query)
    request = _REQUEST_FACTORY.get(
        path,
        data=encoded_query,
        SERVER_NAME=_INTERNAL_HOST,
    )

    resolved_path = request.path_info
    if (
        resolved_path != path
        or resolved_path.count("/") != route.expected_slashes
    ):
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            "Resolved path failed segment integrity verification.",
        )

    try:
        match = resolve(resolved_path)
    except Resolver404 as exc:
        raise ToolError(
            ToolErrorCode.INTERNAL_ERROR,
            "Public Environment Hub route could not be resolved.",
        ) from exc

    matched_view_cls = getattr(match.func, "view_class", None)
    if (
        match.view_name != route.url_name
        or matched_view_cls is not route.view_cls
        or dict(match.kwargs) != expected_kwargs
    ):
        raise ToolError(
            ToolErrorCode.INTERNAL_ERROR,
            "Resolved public Environment Hub route did not match allowlist.",
        )

    request.resolver_match = match

    # The outer HubMcpView already enforces HubMcpAnonThrottle, so internal
    # in-process dispatch runs with throttle_classes=[] (matching DjangoAPIExecutor).
    view = route.view_cls.as_view(throttle_classes=[])
    response = view(request, **match.kwargs)

    status_code = response.status_code
    data = getattr(response, "data", None)

    if status_code == 200:
        if not isinstance(data, Mapping):
            raise ToolError(
                ToolErrorCode.INTERNAL_ERROR,
                "Unexpected response shape from public Environment Hub view.",
            )
        return dict(data)

    if status_code == 404:
        raise ToolError(
            ToolErrorCode.NOT_FOUND,
            "Environment or version not found.",
        )

    if status_code == 410:
        # Surface only the public moderation category, never any private notes.
        raw_category = (
            data.get("category") if isinstance(data, Mapping) else None
        )
        raw_status = data.get("status") if isinstance(data, Mapping) else None
        category = (
            raw_category
            if isinstance(raw_category, str) and raw_category
            else (
                raw_status
                if isinstance(raw_status, str) and raw_status
                else "unavailable"
            )
        )
        raise ToolError(
            ToolErrorCode.ENV_UNAVAILABLE,
            "Environment is unavailable.",
            details={"category": category},
        )

    if status_code == 400:
        raise ToolError(
            ToolErrorCode.INVALID_ARGUMENT,
            _sanitize_validation_message(data),
        )

    raise ToolError(
        ToolErrorCode.INTERNAL_ERROR,
        "Public Environment Hub read failed.",
    )
