"""Generic in-process execution of generated MCP tools through Django APIs."""

from __future__ import annotations

import inspect
import json
from contextlib import nullcontext
from dataclasses import dataclass
from itertools import islice
from typing import Any, cast
from urllib.parse import quote, unquote, urlencode
from uuid import UUID

from asgiref.sync import async_to_sync, sync_to_async
from django.urls import Resolver404, get_resolver, resolve
from jsonschema.exceptions import ValidationError
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.authentication import APIKeyAuthentication, workspace_write_denied
from mcp_server.generated_registry import GeneratedTool, registry
from mcp_server.request_headers import validate_header_mapping
from mcp_server.response_limits import ResponseTooLargeError, bounded_response
from mcp_server.usage_helpers import is_redacted_param, redact_params
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    get_current_user,
    get_current_workspace,
    no_workspace_access_bound,
    restored_workspace_context,
    restores_workspace_context,
    set_workspace_context,
    workspace_context,
)
from tfc.routers import force_primary


def ensure_urlconf_loaded() -> None:
    """Import the URLconf while no request workspace is in scope.

    The first route resolution in a process imports every view module, and
    class-level querysets such as ``queryset = Model.objects.all()`` are built
    during that import. Django's HTTP path clears the workspace context before
    resolving; the MCP path binds the caller's workspace first, so a cold worker
    whose first request is an MCP call would pin those querysets to one tenant.
    A context marked ``no_workspace_access`` would pin them to no rows.
    """
    if get_current_workspace() is not None or no_workspace_access_bound():
        raise RuntimeError("URLconf must be loaded before a workspace is bound")
    # Accessing the patterns imports the root URLconf and every included module.
    _ = get_resolver().url_patterns


def load_urlconf_outside_workspace() -> None:
    """Load the URLconf with any bound workspace temporarily cleared.

    In-process callers such as Falcon bind the caller's workspace before each
    tool call, so they cannot use ``ensure_urlconf_loaded`` directly.
    """
    saved = (
        get_current_workspace(),
        get_current_organization(),
        get_current_user(),
        no_workspace_access_bound(),
    )
    if saved[0] is None and not saved[3]:
        ensure_urlconf_loaded()
        return
    clear_workspace_context()
    try:
        ensure_urlconf_loaded()
    finally:
        set_workspace_context(
            workspace=saved[0],
            organization=saved[1],
            user=saved[2],
            no_workspace_access=saved[3],
        )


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
        self.public_message = message if status_code < 500 else "Tool execution failed"
        self.data = data


def _verification_read(tool: GeneratedTool) -> str:
    if tool.name == "amend_environment_scenarios":
        return "list_harness_scenarios and review_environment_drafts"
    # Prefer the most specific catalog read on the same resource or collection.
    reads = (
        read
        for read in registry.list_by_groups([tool.group])
        if read.annotations["readOnlyHint"]
        and tool.request["path"].startswith(read.request["path"])
    )
    read = max(reads, key=lambda item: len(item.request["path"]), default=None)
    if read and read.name == "list_environment_versions":
        return f"the versions API (GET {read.request['path']})"
    return read.name if read else "a matching read-only tool from tools/list"


def _receipt_fields(data: dict, *keys: str) -> dict[str, Any]:
    return {
        key: value
        for key in keys
        if key in data
        and ((value := data[key]) is None or isinstance(value, str | int | float))
        and len(str(value)) <= 200
    }


def _receipt_counts(rows: Any) -> dict | None:
    if not isinstance(rows, list) or not rows:
        return None
    counts: dict[str, Any] = {}
    for row in rows:
        outcome = row.get("outcome") if isinstance(row, dict) else None
        if outcome not in ("applied", "queued", "refused"):
            return None
        group = counts.setdefault(outcome, {"count": 0, "codes": {}})
        group["count"] += 1
        codes = group["codes"]
        code = row.get("code")
        if code is None or (isinstance(code, str) and not code.strip()):
            bucket = "unspecified"
        elif (
            not isinstance(code, str)
            or len(code) > 64
            or (code not in codes and len(codes) >= 16)
        ):
            bucket = "other"
        else:
            bucket = code
        codes[bucket] = codes.get(bucket, 0) + 1
    return counts


def _oversized_cancel_receipt(
    tool: GeneratedTool,
    data: dict[str, Any],
    receipt: dict[str, Any],
    meta: dict[str, Any],
    status: int,
) -> dict[str, Any]:
    job = data.get("job")
    if isinstance(job, dict):
        job_fields = _receipt_fields(job, "job_id", "run_id")
        if job_fields:
            receipt["job"] = job_fields
    job_status = data.get("status")
    status_fields = (
        _receipt_fields(job_status, "state", "cancel_status")
        if isinstance(job_status, dict)
        else {}
    )
    if status_fields:
        receipt["status"] = status_fields
    state = status_fields.get("state")
    cancel_state = status_fields.get("cancel_status")
    if 200 <= status < 300 and isinstance(state, str) and state:
        if state == "canceled" and cancel_state not in (
            "cleanup_failed",
            "unconfirmed",
        ):
            message = "Build cancellation completed."
        elif state == "canceled":
            message = (
                f"Build canceled; cleanup status is {cancel_state}. "
                f"Check {_verification_read(tool)} for details."
            )
        elif cancel_state == "confirmed":
            message = "Build cancellation completed."
        elif isinstance(cancel_state, str) and cancel_state:
            message = (
                "Build cancellation requested; check "
                f"{_verification_read(tool)} for cleanup status."
            )
        else:
            message = (
                "Response exceeded the MCP size limit. Use the API for full content."
            )
        meta["message"] = message
        return receipt
    raise APIExecutionError(
        "Response exceeded the MCP size limit. The write may or may not have "
        f"applied. Check {_verification_read(tool)} before retrying; use the "
        "API if the full resource exceeds the MCP limit.",
        status_code=413,
        data=receipt,
    )


def _oversized_write_receipt(tool: GeneratedTool, result: Any, status: int) -> dict:
    data: dict[str, Any] = result if isinstance(result, dict) else {}
    ids = (k for k in data if isinstance(k, str) and len(k) <= 64 and k.endswith("_id"))
    receipt = _receipt_fields(data, "id", "status", "state", *islice(ids, 8))
    meta: dict[str, Any] = {"truncated": True, "http_status": status}
    receipt["_mcp"] = meta
    if tool.name == "cancel_environment_build":
        return _oversized_cancel_receipt(tool, data, receipt, meta, status)
    counts = _receipt_counts(data.get("receipts"))
    if counts is not None:
        receipt["receipt_counts"] = counts
        if "draft" in data:
            draft = data["draft"]
            receipt["draft"] = (
                _receipt_fields(draft, "id", "revision")
                if isinstance(draft, dict)
                else None
            )
            meta["target"] = "draft"
        elif tool.name == "amend_environment_scenarios" and (
            "applied" in counts or "queued" in counts
        ):
            meta["target"] = "environment"

    if status == 202:
        validation = data.get("validation")
        if isinstance(validation, dict):
            receipt["validation"] = _receipt_fields(validation, "state", "job_id")
        message = "Request accepted; completion is not confirmed."
    elif counts is not None:
        message = "Per-change outcomes are summarized by reason code."
    elif status == 201 and "receipts" not in data:
        message = "Resource creation succeeded."
    elif status == 200 and tool.name == "get_prompt_template" and receipt.get("id"):
        message = "The prompt template was opened."
    elif (
        200 <= status < 300
        and status != 207
        and "receipts" not in data
        and tool.name != "amend_environment_scenarios"
    ):
        message = "Response exceeded the MCP size limit. Use the API for full content."
    else:
        raise APIExecutionError(
            "Response exceeded the MCP size limit. The write may or may not have "
            f"applied. Check {_verification_read(tool)} before retrying; use the "
            "API if the full resource exceeds the MCP limit.",
            status_code=413,
            data=receipt,
        )
    meta["message"] = message
    return receipt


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
        # On cancellation, sync_to_async can copy the worker's context back
        # before execute_sync leaves the view and restores its bindings.
        with restored_workspace_context(
            workspace=get_current_workspace(),
            organization=get_current_organization(),
            user=get_current_user(),
            no_workspace_access=no_workspace_access_bound(),
        ):
            return await sync_to_async(self.execute_sync, thread_sensitive=True)(
                tool, arguments, context
            )

    @restores_workspace_context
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
        annotation_detail = tool.name == "get_annotation_item_detail"
        if annotation_detail and (
            context.organization is None or context.workspace is None
        ):
            raise APIExecutionError("Access denied to this workspace", status_code=403)
        read_detail = (
            annotation_detail
            and method == "GET"
            and arguments.get("reserve", False) is False
        )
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
            "HTTP_X_ORGANIZATION_ID": str(context.organization.id),
        }
        if context.workspace is not None:
            request_kwargs["HTTP_X_WORKSPACE_ID"] = str(context.workspace.id)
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
        # Match encoded segments first, then give the view their original text.
        # A slash in a value is data, not a separator selecting another route.
        match.kwargs = {
            name: unquote(value) if isinstance(value, str) else value
            for name, value in match.kwargs.items()
        }
        request.resolver_match = match
        request.mcp_response = True
        # The tool groups an OAuth token was granted (None for any other credential):
        # a view reads less for a token that holds only a coding agent's tools.
        cast(Any, request).mcp_oauth_scopes = context.oauth_scopes

        # Tools that bind runs to an API key must fail closed when called without one
        # (e.g. OAuth or browser-session bearer callers).
        if tool.requires_api_key and context.api_key is None:
            raise APIExecutionError(
                "RL tools require API key authentication; OAuth and browser-session bearer tokens are not accepted.",
                status_code=403,
            )

        # Reuse the existing workspace membership and write-access checks, then
        # inject the already authenticated MCP user for normal DRF permissions.
        if context.api_key is not None:
            cast(Any, request).org_api_key = context.api_key
        try:
            with force_primary() if context.api_key is not None else nullcontext():
                self._require_tenant_access(context)
                authentication = APIKeyAuthentication()
                authentication._set_workspace_context(request, context.user)
                self._require_authenticated_tenant(request, context)
                # Some legacy GET APIs create a workbench draft. Django's
                # write-role check applies to them whatever their catalog
                # write classification says.
                if (
                    method in {"GET", "HEAD", "OPTIONS"}
                    and not tool.annotations["readOnlyHint"]
                    # This view checks write access itself, only where it would
                    # create the first draft, so viewers can open saved templates.
                    and tool.name != "get_prompt_template"
                    and request.workspace
                    and not authentication._can_write_to_workspace(
                        context.user, request.workspace
                    )
                    and not (
                        read_detail
                        and self._is_queue_member_for_item(context, arguments)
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

        result = self._normalize_response(tool, response)
        try:
            return bounded_response(result)
        except ResponseTooLargeError as exc:
            # Opening a prompt template writes only when this call created its
            # first draft; opening any existing version is a read.
            opened_without_insert = (
                tool.name == "get_prompt_template"
                and getattr(response, "created_first_draft", False) is not True
            )
            if (
                not tool.annotations["readOnlyHint"]
                and not read_detail
                and not opened_without_insert
            ):
                return _oversized_write_receipt(tool, result, response.status_code)
            raise APIExecutionError(str(exc), status_code=413) from exc

    @staticmethod
    def _is_queue_member_for_item(context, arguments) -> bool:
        """Allow a queue member's read to proceed to the view's item checks."""
        from model_hub.models.annotation_queues import QueueItem

        try:
            item_id = UUID(arguments["id"])
        except ValueError:
            return False
        return QueueItem.objects.filter(
            pk=item_id,
            organization=context.organization,
            workspace=context.workspace,
            queue_id=arguments["queue_id"],
            queue__organization=context.organization,
            queue__workspace=context.workspace,
            queue__deleted=False,
            queue__queue_annotators__user=context.user,
            queue__queue_annotators__deleted=False,
        ).exists()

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
        """Require the resolved context to match the one granted to this tool."""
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
    def _normalize_response(tool: GeneratedTool, response: Any) -> Any:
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
            _omit_path(data, dotted.split("."))
        return data


def _omit_path(target: Any, parts: list[str]) -> None:
    if isinstance(target, list):
        for item in target:
            _omit_path(item, parts)
        return
    if not isinstance(target, dict) or not parts:
        return
    head, *rest = parts
    if not rest:
        target.pop(head, None)
    elif head in target:
        _omit_path(target[head], rest)


executor = DjangoAPIExecutor()
