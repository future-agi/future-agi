"""Generic in-process execution of generated MCP tools through Django APIs."""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import UUID

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.http.request import validate_host
from django.urls import Resolver404, get_resolver, resolve
from jsonschema.exceptions import ValidationError
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.authentication import APIKeyAuthentication, workspace_write_denied
from mcp_server.generated_registry import GeneratedTool
from mcp_server.request_headers import validate_header_mapping
from mcp_server.response_limits import ResponseTooLargeError, bounded_response
from mcp_server.usage_helpers import is_redacted_param, redact_params
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
    workspace_context,
)


def ensure_urlconf_loaded() -> None:
    """Import the URLconf while no request workspace is in scope.

    The first route resolution in a process imports every view module, and
    class-level querysets such as ``queryset = Model.objects.all()`` are built
    during that import. Django's HTTP path clears the workspace context before
    resolving; the MCP path binds the caller's workspace first, so a cold worker
    whose first request is an MCP call would pin those querysets to one tenant.
    """
    if get_current_workspace() is not None:
        raise RuntimeError("URLconf must be loaded before a workspace is bound")
    # Accessing the patterns imports the root URLconf and every included module.
    _ = get_resolver().url_patterns


def load_urlconf_outside_workspace() -> None:
    """Load the URLconf with any bound workspace temporarily cleared.

    In-process callers such as Falcon bind the caller's workspace before each
    tool call, so they cannot use ``ensure_urlconf_loaded`` directly.
    """
    saved = (get_current_workspace(), get_current_organization(), get_current_user())
    if saved[0] is None:
        ensure_urlconf_loaded()
        return
    clear_workspace_context()
    try:
        ensure_urlconf_loaded()
    finally:
        set_workspace_context(workspace=saved[0], organization=saved[1], user=saved[2])


def _internal_host() -> str:
    """A host the deployment accepts, for the requests the executor builds.

    ``APIRequestFactory`` defaults to the host ``testserver``. Building an
    absolute URL (as DRF pagination does for ``next`` and ``previous``) checks
    the host against ``ALLOWED_HOSTS``, so a deployment that restricts it
    refused the request with ``DisallowedHost``. Use the host of the public
    URL (``BASE_URL``) when ``ALLOWED_HOSTS`` accepts it, else the first
    configured host; a wildcard or an empty list falls back to ``localhost``.
    """
    allowed = list(settings.ALLOWED_HOSTS)
    if not allowed and settings.DEBUG:
        allowed = [".localhost", "127.0.0.1", "[::1]"]
    candidates = []
    try:
        public_host = urlsplit(str(getattr(settings, "BASE_URL", "") or "")).hostname
    except ValueError:
        public_host = None
    if public_host:
        candidates.append(f"[{public_host}]" if ":" in public_host else public_host)
    candidates += [
        host.lstrip(".")
        for host in allowed
        if host and host != "*" and host.lstrip(".")
    ]
    candidates.append("localhost")
    for candidate in candidates:
        if validate_host(candidate, allowed):
            return candidate
    return "localhost"


_PAGE_LINK_KEYS = ("next", "previous")


def _is_page_link(value: Any) -> bool:
    return value is None or (
        isinstance(value, str) and value.startswith(("http://", "https://"))
    )


# The link parameters that move between pages. Everything else a link carries
# is the call's own arguments, which are kept as the caller sent them.
_PAGE_POSITION_PARAMS = ("page", "cursor", "offset")
_PAGE_SIZE_PARAMS = ("limit", "page_size")


def _schema_type(schema: dict[str, Any]) -> str | None:
    kind = schema.get("type")
    if kind is None:
        for branch in (*schema.get("anyOf", ()), *schema.get("oneOf", ())):
            branch_type = branch.get("type") if isinstance(branch, dict) else None
            if branch_type not in (None, "null"):
                kind = branch_type
                break
    if isinstance(kind, list):
        kind = next((item for item in kind if item != "null"), None)
    return kind if isinstance(kind, str) else None


def _coerce_query_value(value: str, schema: dict[str, Any]) -> Any:
    """A query-string value as the type the tool schema declares.

    Raises ``ValueError`` for a value that is not of that type.
    """
    kind = _schema_type(schema)
    if kind == "integer":
        return int(value)
    if kind == "number":
        try:
            return int(value)
        except ValueError:
            return float(value)
    if kind == "boolean":
        lowered = value.lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
        raise ValueError(value)
    return value


def _link_arguments(
    tool: GeneratedTool,
    link: str,
    arguments: dict[str, Any] | None,
    *,
    previous: bool,
) -> dict[str, Any] | None:
    """The complete tool arguments that select the page a link points to.

    They are the call's own arguments, as the caller sent them (path
    parameters, filters and body fields keep their types), with only the page
    position and page size taken from the link and typed by the tool schema.
    Returns None when the tool has no argument that selects a page, because
    arguments that return the same page again would only make a caller loop.
    """
    properties = tool.input_schema.get("properties", {})
    found: dict[str, Any] = {}
    for name, value in parse_qsl(urlsplit(link).query, keep_blank_values=False):
        if name not in (*_PAGE_POSITION_PARAMS, *_PAGE_SIZE_PARAMS):
            continue
        if name not in properties:
            continue
        try:
            found[name] = _coerce_query_value(value, properties[name])
        except ValueError:
            continue
    # DRF leaves the position out of the link to the first page.
    if previous:
        if "page" in properties and "page" not in found:
            found["page"] = 1
        if "offset" in properties and "offset" not in found:
            found["offset"] = 0
    if not any(name in found for name in _PAGE_POSITION_PARAMS):
        return None
    return {**(arguments or {}), **found}


def _mcp_pagination(
    tool: GeneratedTool, data: Any, arguments: dict[str, Any] | None = None
) -> Any:
    """Give a paginated result page arguments instead of absolute URLs.

    A DRF page carries ``next`` and ``previous`` links built from the internal
    request, which an MCP client cannot follow. They are replaced by
    ``has_more`` and, when there is another page, ``next_arguments`` (and
    ``previous_arguments``): the call's arguments with the ones that select
    that page. A tool with no such argument reports ``has_more`` and
    ``more_results_unreachable`` instead.
    """
    if not isinstance(data, dict):
        return data
    targets = [data]
    if isinstance(data.get("result"), dict):
        targets.append(data["result"])
    for target in targets:
        if (
            not isinstance(target.get("results"), list)
            or not all(key in target for key in _PAGE_LINK_KEYS)
            or not all(_is_page_link(target[key]) for key in _PAGE_LINK_KEYS)
        ):
            continue
        next_link = target.pop("next")
        previous_link = target.pop("previous")
        target["has_more"] = next_link is not None
        if next_link is not None:
            next_arguments = _link_arguments(
                tool, next_link, arguments, previous=False
            )
            if next_arguments is None:
                # The tool has no argument that reaches the next page.
                target["more_results_unreachable"] = True
            else:
                target["next_arguments"] = next_arguments
        if previous_link is not None:
            previous_arguments = _link_arguments(
                tool, previous_link, arguments, previous=True
            )
            if previous_arguments is not None:
                target["previous_arguments"] = previous_arguments
    return data


_NAME_ONLY_VALIDATORS = frozenset(
    {"required", "additionalProperties", "dependentRequired", "dependencies"}
)


def _argument_error(exc: ValidationError) -> str:
    path = [str(part) for part in exc.absolute_path]
    if exc.validator in _NAME_ONLY_VALIDATORS or not (
        any(is_redacted_param(part) for part in path)
        or redact_params(exc.instance) != exc.instance
    ):
        return str(exc.message)
    return f"{'.'.join(path) or 'arguments'} failed the {exc.validator} check"


class APIExecutionError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 500, data: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.data = data


@dataclass(frozen=True)
class MCPRequestContext:
    """The tenant an MCP credential authenticated as.

    ``organization`` and ``workspace`` are what the caller was granted at
    authentication time; the executor refuses to run a tool anywhere else.
    ``api_key`` is the ``OrgApiKey`` row when the caller used key auth, so the
    Django request resolves the tenant exactly as the REST API would for it.
    ``oauth_scopes`` is the set of tool groups an OAuth access token was granted;
    ``None`` means the caller did not authenticate with an OAuth token.
    """

    user: Any
    organization: Any
    workspace: Any
    api_key: Any = None
    oauth_scopes: frozenset[str] | None = None


class DjangoAPIExecutor:
    """Map generated arguments to a Django route and execute its DRF view.

    Targets come exclusively from the reviewed generated manifest. The MCP
    caller cannot provide an arbitrary URL or HTTP method.
    """

    def __init__(self) -> None:
        self._request_factory = APIRequestFactory()

    async def execute(
        self,
        tool: GeneratedTool,
        arguments: dict[str, Any],
        context: MCPRequestContext,
    ) -> Any:
        return await sync_to_async(self.execute_sync, thread_sensitive=True)(
            tool, arguments, context
        )

    def execute_sync(
        self,
        tool: GeneratedTool,
        arguments: dict[str, Any],
        context: MCPRequestContext,
    ) -> Any:
        try:
            tool.validator.validate(arguments)
        except ValidationError as exc:
            raise APIExecutionError(
                f"Invalid tool arguments: {_argument_error(exc)}", status_code=400
            ) from exc
        method = tool.request["method"].upper()
        parameter_map = tool.request["parameters"]
        path = self._render_path(
            tool.request["path"], parameter_map.get("path", []), arguments
        )
        query = {
            name: arguments[name]
            for name in parameter_map.get("query", [])
            if name in arguments and arguments[name] is not None
        }
        body = {
            name: arguments[name]
            for name in parameter_map.get("body", [])
            if name in arguments
        }
        request_path = path
        if query:
            request_path = f"{path}?{urlencode(query, doseq=True)}"

        request_kwargs: dict[str, Any] = {
            "SERVER_NAME": _internal_host(),
            "HTTP_X_ORGANIZATION_ID": str(context.organization.id),
            "HTTP_X_WORKSPACE_ID": (
                str(context.workspace.id) if context.workspace is not None else ""
            ),
        }
        for name, header in parameter_map.get("headers", {}).items():
            if arguments.get(name) is not None:
                request_kwargs["HTTP_" + header.upper().replace("-", "_")] = str(
                    arguments[name]
                )
        try:
            for name in validate_header_mapping(parameter_map.get("header", [])):
                if name in arguments:
                    value = arguments[name]
                    UUID(value)
                    request_kwargs["HTTP_" + name.upper().replace("-", "_")] = value
        except (ValueError, TypeError, AttributeError) as exc:
            raise APIExecutionError(
                "Invalid caller header mapping or UUID.", status_code=400
            ) from exc
        if body:
            request = self._request_factory.generic(
                method,
                request_path,
                data=json.dumps(body),
                content_type="application/json",
                **request_kwargs,
            )
        else:
            request = self._request_factory.generic(
                method,
                request_path,
                **request_kwargs,
            )
        try:
            match = resolve(path)
        except Resolver404 as exc:
            raise APIExecutionError(
                f"Generated API route no longer resolves: {method} {path}"
            ) from exc
        request.resolver_match = match
        request.mcp_response = True
        # The tool groups an OAuth token was granted (None for any other credential):
        # a view reads less for a token that holds only a coding agent's tools.
        cast(Any, request).mcp_oauth_scopes = context.oauth_scopes

        # Reuse the existing workspace membership and write-access checks, then
        # inject the already authenticated MCP user for normal DRF permissions.
        if context.api_key is not None:
            cast(Any, request).org_api_key = context.api_key
        try:
            self._require_tenant_access(context)
            authentication = APIKeyAuthentication()
            authentication._set_workspace_context(request, context.user)
            self._require_authenticated_tenant(request, context)
            # Some legacy GET APIs create a workbench draft. Their catalog
            # write classification must not bypass Django's write-role check.
            if (
                method in {"GET", "HEAD", "OPTIONS"}
                and not tool.annotations["readOnlyHint"]
                and request.workspace
                and not authentication._can_write_to_workspace(
                    context.user, request.workspace
                )
            ):
                raise workspace_write_denied(request)
        except APIException as exc:
            raise APIExecutionError(
                str(exc.detail), status_code=exc.status_code, data=exc.detail
            ) from exc
        force_authenticate(request, user=context.user)

        with workspace_context(
            workspace=request.workspace,
            organization=request.organization,
            user=context.user,
        ):
            response = match.func(request, *match.args, **match.kwargs)
            if inspect.isawaitable(response):

                async def await_response():
                    return await response

                response = async_to_sync(await_response)()

        result = self._normalize_response(tool, response, arguments)
        try:
            return bounded_response(result)
        except ResponseTooLargeError as exc:
            if not tool.annotations["readOnlyHint"]:
                # The API has already committed this write. Preserve its receipt
                # so clients do not retry a successful mutation after a size error.
                receipt: dict[str, Any] = {
                    "_mcp": {
                        "truncated": True,
                        "message": (
                            "The operation succeeded. Its response exceeded the MCP size limit; "
                            "use the API to retrieve the full resource."
                        ),
                    }
                }
                if isinstance(result, dict):
                    for key, value in result.items():
                        if (
                            (key == "id" or key.endswith("_id") or key == "status")
                            and (
                                value is None
                                or isinstance(value, str | int | float | bool)
                            )
                            and len(str(value)) <= 200
                        ):
                            receipt[key] = value
                return receipt
            raise APIExecutionError(str(exc), status_code=413) from exc

    @staticmethod
    def _require_tenant_access(context: MCPRequestContext) -> None:
        """Re-check the credential's tenant against current memberships.

        Authentication happened moments ago, but the membership or workspace it
        relied on may since have been revoked or deactivated. Checking here,
        before Django's resolution runs, also avoids its side effects (such as
        auto-joining the user to the default workspace) for a denied caller.
        """
        if not context.user.can_access_organization(context.organization):
            raise PermissionDenied("Access denied to this organization")
        workspace = context.workspace
        if workspace is None:
            return
        if (
            not workspace.is_active
            or workspace.organization_id != context.organization.id
            or not context.user.can_access_workspace(workspace)
        ):
            raise PermissionDenied("Access denied to this workspace")

    @staticmethod
    def _require_authenticated_tenant(request, context: MCPRequestContext) -> None:
        """Refuse to execute anywhere other than the authenticated tenant.

        ``APIKeyAuthentication._set_workspace_context`` is written for browser
        sessions: when the requested organization or workspace is unavailable
        it quietly falls back to whatever the user can still reach. For an MCP
        credential that fallback would run the tool in a different tenant than
        the one the caller was granted, so treat any drift as a denial.
        """
        organization = getattr(request, "organization", None)
        if organization is None or organization.id != context.organization.id:
            raise PermissionDenied("Access denied to this organization")
        if context.workspace is None:
            return
        workspace = getattr(request, "workspace", None)
        if workspace is None or workspace.id != context.workspace.id:
            raise PermissionDenied("Access denied to this workspace")

    @staticmethod
    def _render_path(
        path_template: str, path_parameters: list[str], arguments: dict[str, Any]
    ) -> str:
        path = path_template
        for name in path_parameters:
            # An empty value would drop a path segment and reach another route, or none.
            if name not in arguments or not str(arguments[name] or "").strip():
                raise APIExecutionError(
                    f"Missing required path parameter: {name}", status_code=400
                )
            path = path.replace(f"{{{name}}}", quote(str(arguments[name]), safe=""))
        if "{" in path or "}" in path:
            raise APIExecutionError(
                f"Unable to resolve generated API path: {path_template}",
                status_code=400,
            )
        return path

    @staticmethod
    def _normalize_response(
        tool: GeneratedTool, response: Any, arguments: dict[str, Any] | None = None
    ) -> Any:
        if isinstance(response, Response):
            data = response.data
            status_code = response.status_code
        else:
            status_code = getattr(response, "status_code", 500)
            try:
                data = json.loads(response.content)
            except (AttributeError, TypeError, ValueError):  # Not JSON, or not text.
                data = getattr(response, "content", None)
                # A text body, such as an Epoch candidate's git patch, is the
                # result itself: return its text, not the bytes' repr.
                if isinstance(data, bytes) and response.get(
                    "Content-Type", ""
                ).startswith("text/"):
                    data = data.decode(response.charset, errors="replace")

        if status_code >= 400:
            message = "Django API request failed"
            if isinstance(data, dict):
                message = (
                    data.get("message")
                    or data.get("detail")
                    or data.get("error")
                    or message
                )
            raise APIExecutionError(str(message), status_code=status_code, data=data)

        unwrap = tool.response.get("unwrap")
        if unwrap and isinstance(data, dict) and unwrap in data:
            data = data[unwrap]
        for dotted in tool.response.get("omit", []):
            *parents, leaf = dotted.split(".")
            target = data
            for key in parents:
                target = target.get(key) if isinstance(target, dict) else None
            if isinstance(target, dict):
                target.pop(leaf, None)
        return _mcp_pagination(tool, data, arguments)


executor = DjangoAPIExecutor()
