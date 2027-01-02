"""Generic in-process execution of generated MCP tools through Django APIs."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import islice
from typing import Any, cast
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import UUID

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.http import StreamingHttpResponse
from django.http.request import validate_host
from django.urls import Resolver404, get_resolver, resolve
from jsonschema.exceptions import ValidationError, best_match
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.authentication import APIKeyAuthentication, workspace_write_denied
from accounts.permissions import RefusesSupportSession
from mcp_server.earlier_inputs import (
    earlier_inputs_notice,
    with_earlier_inputs,
    with_notice,
)
from mcp_server.generated_registry import GeneratedTool, registry
from mcp_server.request_headers import validate_header_mapping
from mcp_server.response_limits import (
    ResponseTooLargeError,
    bounded_response,
    shortened_response,
)
from mcp_server.usage_helpers import (
    ARGUMENT_ERROR_PREFIX,
    is_redacted_param,
    redact_params,
)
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
    if (
        get_current_workspace() is not None
        or get_current_organization() is not None
        or no_workspace_access_bound()
    ):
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
    # An organization bound on its own also scopes workspace-scoped and opted-in
    # models (``tenant_organization_field``), so it is cleared too.
    if saved[0] is None and saved[1] is None and not saved[3]:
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
            next_arguments = _link_arguments(tool, next_link, arguments, previous=False)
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


# A caller in this process may take an answer in a form of its own, for the calls it makes
# while this is set. Such a form sees to its own size and raises ResponseTooLargeError.
RESULT_SHAPE: ContextVar[Callable[[Any], Any] | None] = ContextVar(
    "mcp_result_shape", default=None
)

_MAX_ARGUMENT_ERRORS = 10
_NAME_ONLY_VALIDATORS = frozenset(
    {"required", "additionalProperties", "dependentRequired", "dependencies"}
)


def argument_errors(tool: GeneratedTool, arguments: dict[str, Any]) -> list[str]:
    """Everything that is wrong with the arguments, each with its place and, where a field
    is missing, what belongs there. One call is enough to correct them all."""
    found = []
    for error in islice(tool.validator.iter_errors(arguments), _MAX_ARGUMENT_ERRORS):
        # Of several alternatives the one that fits best says what is wrong.
        error = best_match([error]) or error
        text = _argument_error(tool, error)
        place = ".".join(str(part) for part in error.absolute_path)
        if error.validator == "required" and isinstance(error.schema, dict):
            missing = next(
                (n for n in error.validator_value if f"{n!r} is a required" in text), ""
            )
            known = (error.schema.get("properties") or {}).get(missing)
            if form := _form_of(known, tool.input_schema):
                text += f" ({form})"
        if place and not text.startswith(place):
            text = f"{place}: {text}"
        found.append(text if len(text) <= 400 else f"{text[:399]}\u2026")
    return list(dict.fromkeys(found))


def _form_of(schema: Any, root: dict[str, Any]) -> str:
    """ "string", or "one of: text, json"."""
    if not isinstance(schema, dict):
        return ""
    if name := str(schema.get("$ref", "")).rpartition("/")[2]:
        schema = (root.get("definitions") or root.get("$defs") or {}).get(name) or {}
    if isinstance(allowed := schema.get("enum"), list):
        return f"one of: {', '.join(map(str, allowed[:20]))}"
    return str(schema.get("type") or "")


def _argument_error(tool: GeneratedTool, exc: ValidationError) -> str:
    path = [str(part) for part in exc.absolute_path]
    if (
        exc.validator == "additionalProperties"
        and exc.validator_value is False
        and isinstance(exc.schema, dict)
        and "patternProperties" not in exc.schema
    ):
        # Often an input that the tool offered before, sent by an older client.
        known = list(exc.schema.get("properties", {}))
        unknown = [str(name) for name in exc.instance if name not in known]
        what = "input" if len(unknown) == 1 else "inputs"
        use = f"The inputs are: {', '.join(known)}." if known else "It takes none."
        where = ".".join([tool.name, *path])
        return (
            f"{where} has no {what} {', '.join(unknown)}. "
            f"Leave {'it' if len(unknown) == 1 else 'them'} out. {use}"
        )
    # The message quotes the value it refuses, except where it only names inputs.
    if exc.validator in _NAME_ONLY_VALIDATORS or not (
        isinstance(exc.instance, (dict, list))
        or any(is_redacted_param(part) for part in path)
        or redact_params(exc.instance) != exc.instance
    ):
        return str(exc.message)
    message = f"{'.'.join(path) or 'arguments'} failed the {exc.validator} check"
    if exc.validator == "type":
        wanted = exc.validator_value
        wanted = [wanted] if isinstance(wanted, str) else list(wanted)
        message += f": it must be of type {' or '.join(wanted)}"
        if "string" in wanted and isinstance(exc.instance, (dict, list)):
            message += "; send it as JSON text"
    return message


class APIExecutionError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 500, data: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.public_message = message if status_code < 500 else "Tool execution failed"
        self.data = data


def _unresolved_path_error(
    tool: GeneratedTool,
    path_parameters: list[str],
    arguments: dict[str, Any],
    method: str,
    resolved_path: str,
) -> APIExecutionError:
    """Say which argument is wrong when a path value matches no route.

    Routes take a UUID (or one of a few fixed words) where the generated schema
    says only "string", so a name or a label such as ``v3`` gets here. That is the
    caller's mistake to correct, not a server error.
    """
    if not path_parameters or not tool.is_available():
        return APIExecutionError(
            f"Generated API route no longer resolves: {method} {resolved_path}"
        )
    wrong = []
    for name in path_parameters:
        try:
            UUID(str(arguments[name]))
        except ValueError:
            wrong.append(name)
    names = ", ".join(wrong or path_parameters)
    return APIExecutionError(
        f"{ARGUMENT_ERROR_PREFIX}{names} must be an ID (a UUID), not a name or a "
        "label. Get the ID from the matching list tool.",
        status_code=400,
        data={"code": "INVALID_ID", "arguments": wrong or list(path_parameters)},
    )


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
    ``pre_split_scopes`` is ``True`` for a token of a sign-in from before the
    online evaluation writes had a group of their own.
    ``support_session`` is ``True`` when the caller is acting through a session
    started by support rather than the user's own sign-in.
    """

    user: Any
    organization: Any
    workspace: Any
    api_key: Any = None
    oauth_scopes: frozenset[str] | None = None
    pre_split_scopes: bool = False
    support_session: bool = False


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
        *,
        check_only: bool = False,
    ) -> Any:
        """Run the tool. ``check_only`` ends before the handler is called: it raises what
        the arguments and the rights of the caller would end it with, and does nothing."""
        if (
            context is not None
            and context.support_session
            and not tool.annotations.get("readOnlyHint")
        ):
            raise APIExecutionError(
                RefusesSupportSession.message,
                status_code=403,
                data={
                    "code": "support_session",
                    "detail": RefusesSupportSession.message,
                },
            )
        earlier = None
        try:
            tool.validator.validate(arguments)
        except ValidationError as exc:
            # The in-app agent always has the present inputs. Only a caller from
            # outside can hold a call that is older than the server.
            if context is not None and (
                context.api_key is not None or context.oauth_scopes is not None
            ):
                earlier = with_earlier_inputs(tool, arguments)
            if earlier is None:
                raise APIExecutionError(
                    f"{ARGUMENT_ERROR_PREFIX}{_argument_error(tool, exc)}",
                    status_code=400,
                ) from exc
        if earlier is not None:
            # Outside the handler: the text of a validation error holds every
            # argument, and would be logged with any failure of the view.
            return with_notice(
                self.execute_sync(earlier, arguments, context, check_only=check_only),
                earlier_inputs_notice(tool, arguments),
            )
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
            "SERVER_NAME": _internal_host(),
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
        if context.organization is not None and not check_only:
            try:
                from ee.usage.middleware.rate_limit import check_org_api_rate_limit
            except ImportError:
                denied = None
            else:
                denied = check_org_api_rate_limit(request, context.organization)
            if denied is not None:
                raise APIExecutionError(
                    denied.reason or "Rate limit exceeded",
                    status_code=429,
                    data={
                        "code": "RATE_LIMITED",
                        "retry_after": denied.retry_after,
                    },
                )
        resolved_path = request.path_info
        # Resolve the decoded path the request gate inspects, while rejecting
        # any parameter value that decodes into extra path segments.
        if resolved_path.count("/") != path.count("/"):
            raise APIExecutionError(
                f"Invalid path parameter for route: {method} {tool.request['path']}",
                status_code=400,
            )
        try:
            match = resolve(resolved_path)
        except Resolver404 as exc:
            raise _unresolved_path_error(
                tool, parameter_map.get("path", []), arguments, method, resolved_path
            ) from exc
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
            with force_primary():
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
                    raise workspace_write_denied(
                        request, context.user, request.workspace
                    )
        except APIException as exc:
            raise APIExecutionError(
                str(exc.detail), status_code=exc.status_code, data=exc.detail
            ) from exc

        from accounts.middleware.require_2fa import enforce_org_2fa_for_request

        try:
            enforce_org_2fa_for_request(
                context.user,
                request.organization,
                request=request,
                api_key=context.api_key,
            )
        except APIException as exc:
            raise APIExecutionError(
                "2FA required", status_code=exc.status_code, data=exc.detail
            ) from exc
        force_authenticate(request, user=context.user)
        if check_only:
            return None

        mark = None
        if (
            context.oauth_scopes is not None
            or getattr(context.api_key, "type", None) == "mcp"
        ):
            from mcp_server.held_back import agent_read_marker

            try:
                mark = agent_read_marker(context, tool.name, arguments)
            except APIException as exc:
                raise APIExecutionError(
                    str(exc.detail), status_code=exc.status_code, data=exc.detail
                ) from exc
            if mark is not None:
                mark()

        try:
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
                _refuse_streaming_response(response)

            result = self._normalize_response(tool, response, arguments)
        finally:
            # Include scenarios created while the handler could read. If this
            # commit fails, propagate the error rather than return the result.
            if mark is not None:
                mark()
        shape = RESULT_SHAPE.get()
        try:
            if shape is not None:
                return shape(result)
            return bounded_response(
                result, whole_text=tool.response.get("whole_text") is True
            )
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
            if shape is not None:
                # Whoever asked for this form asks again for fewer rows.
                raise APIExecutionError(str(exc), status_code=413) from exc
            try:
                return shortened_response(
                    result,
                    arguments=arguments,
                    parameters=tool.input_schema.get("properties", {}),
                )
            except ResponseTooLargeError:
                raise APIExecutionError(str(exc), status_code=413) from exc

    @staticmethod
    def _is_queue_member_for_item(context, arguments) -> bool:
        """Allow a queue member's read to proceed to the view's item checks."""
        from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
        from tfc.utils.base_model import workspace_scope_q

        if (
            context.organization is None
            or context.workspace is None
            or context.workspace.organization_id != context.organization.id
        ):
            return False
        try:
            item_id = UUID(str(arguments["id"]))
            queue_id = UUID(str(arguments["queue_id"]))
        except (KeyError, TypeError, ValueError):
            return False
        visible_queues = AnnotationQueue.no_workspace_objects.filter(
            workspace_scope_q(AnnotationQueue, context.workspace),
            pk=queue_id,
            organization=context.organization,
            deleted=False,
            queue_annotators__user=context.user,
            queue_annotators__deleted=False,
        )
        return QueueItem.no_workspace_objects.filter(
            workspace_scope_q(QueueItem, context.workspace),
            pk=item_id,
            organization=context.organization,
            queue_id__in=visible_queues.values("id"),
            deleted=False,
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
    def _normalize_response(
        tool: GeneratedTool, response: Any, arguments: dict[str, Any] | None = None
    ) -> Any:
        _refuse_streaming_response(response)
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
        return _mcp_pagination(tool, data, arguments)


def _refuse_streaming_response(response: Any) -> None:
    """Refuse streaming HTTP responses at runtime inside MCP tool execution."""
    if isinstance(response, StreamingHttpResponse) or (
        getattr(response, "streaming", False) is True
    ):
        close = getattr(response, "close", None)
        if callable(close):
            close()
        raise APIExecutionError(
            "Streaming responses are not supported through MCP tool execution.",
            status_code=406,
        )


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
