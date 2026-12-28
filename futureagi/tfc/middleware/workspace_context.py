import inspect
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from weakref import ref

from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin

logger = logging.getLogger(__name__)

# Sentinel object used to distinguish "not passed" from an explicit None.
_UNSET = object()

# ContextVar-based storage for workspace context — works in both sync and async.
# Each request/coroutine gets its own isolated copy automatically.
_current_workspace: ContextVar = ContextVar("current_workspace", default=None)
_current_organization: ContextVar = ContextVar("current_organization", default=None)
_current_user: ContextVar = ContextVar("current_user", default=None)
# The request's ``no_workspace_access`` mark (tfc.utils.base_viewset), bound by
# authentication for the HTTP request it marked: a caller below organization
# Admin with no usable workspace. While no workspace is bound, the model
# managers then answer no workspace-owned rows. Tasks, jobs and management
# commands never set it.
_no_workspace_access: ContextVar = ContextVar("no_workspace_access", default=False)


_membership_request: ContextVar = ContextVar("membership_request", default=None)


def bind_membership_memo(request, user):
    request._membership_user = user
    request._organization_memberships = {}
    _membership_request.set(ref(request))


def membership_memo(user):
    reference = _membership_request.get()
    request = reference() if reference is not None else None
    if request is not None and request._membership_user is user:
        return request._organization_memberships
    return None


def get_current_workspace():
    """Return the workspace for the current request, or None."""
    return _current_workspace.get()


def workspace_scope_is_empty() -> bool:
    """Whether the current context intentionally excludes workspace-scoped rows."""
    return no_workspace_access_bound() and get_current_workspace() is None


def no_workspace_access_bound():
    """Whether the current context carries the ``no_workspace_access`` mark.

    True only inside an HTTP request that authentication marked: the caller is
    below organization Admin and has no usable workspace, so it reads no
    workspace-owned rows. A workspace bound on top (``workspace_context``)
    still reads that workspace. False in tasks, jobs, management commands and
    every other request.
    """
    return _no_workspace_access.get() is True


def get_current_organization():
    """Return the organization for the current request, or None."""
    return _current_organization.get()


def get_current_user():
    """Return the user for the current request, or None."""
    return _current_user.get()


def set_workspace_context(
    *,
    workspace=_UNSET,
    organization=_UNSET,
    user=_UNSET,
    no_workspace_access=_UNSET,
    require_workspace=_UNSET,
):
    """Set the per-request context.

    Called by ``APIKeyAuthentication._set_workspace_context`` after the
    request is authenticated so that model-layer code (managers, signals,
    fields) can access the workspace without needing a ``request`` object.

    Only fields that are explicitly passed are updated; omitted fields
    retain their current value.  Pass ``None`` explicitly to clear a field.
    ``no_workspace_access`` (see ``no_workspace_access_bound``) is passed by
    authentication for the HTTP request it binds, True only when it marked it.
    """
    if workspace is not _UNSET:
        _current_workspace.set(workspace)
    if organization is not _UNSET:
        _current_organization.set(organization)
    if user is not _UNSET:
        _current_user.set(user)
    if no_workspace_access is _UNSET and require_workspace is not _UNSET:
        no_workspace_access = require_workspace
    if no_workspace_access is not _UNSET:
        _no_workspace_access.set(no_workspace_access is True)


def clear_workspace_context():
    """Remove all per-request context."""
    _membership_request.set(None)
    _current_workspace.set(None)
    _current_organization.set(None)
    _current_user.set(None)
    _no_workspace_access.set(False)


@contextmanager
def restored_workspace_context(
    *,
    workspace=_UNSET,
    organization=_UNSET,
    user=_UNSET,
    no_workspace_access=_UNSET,
):
    """Temporarily bind the supplied fields, restoring their prior bindings on exit."""
    tokens = []
    try:
        for var, value in (
            (_current_workspace, workspace),
            (_current_organization, organization),
            (_current_user, user),
            (_no_workspace_access, no_workspace_access),
        ):
            if value is not _UNSET:
                tokens.append(var.set(value))
        yield
    finally:
        for token in reversed(tokens):
            token.var.reset(token)


def restores_workspace_context(func):
    """Restore the caller's context after a synchronous function sets its own."""

    # Calling these returns before the body runs, so the restore would happen
    # first and the body would later run with the caller's context changed.
    if (
        inspect.iscoroutinefunction(func)
        or inspect.isasyncgenfunction(func)
        or inspect.isgeneratorfunction(func)
    ):
        raise TypeError(
            "restores_workspace_context supports synchronous functions only; "
            f"{getattr(func, '__qualname__', func)!r} is a coroutine or generator function"
        )

    @wraps(func)
    def wrapper(*args, **kwargs):
        with restored_workspace_context(
            workspace=_current_workspace.get(),
            organization=_current_organization.get(),
            user=_current_user.get(),
            no_workspace_access=_no_workspace_access.get(),
        ):
            return func(*args, **kwargs)

    return wrapper


@contextmanager
def workspace_context(workspace, organization=None, user=None):
    """Context manager for background tasks, threads, and any non-request code.

    Guarantees cleanup even if the task raises an exception.
    Logs a warning if overwriting an existing context (likely a bug).

    Usage::

        workspace = Workspace.objects.get(id=workspace_id, organization_id=org_id)
        with workspace_context(workspace, organization=workspace.organization):
            # all .objects queries are scoped to this workspace
            data = Dataset.objects.all()

    For threads / multiprocessing — call this inside the target function,
    NOT in the parent. contextvars do NOT propagate to child threads.
    """
    old_workspace = _current_workspace.get()
    if old_workspace and old_workspace != workspace:
        logger.warning(
            "workspace_context overwriting existing context: %s -> %s",
            old_workspace.id if hasattr(old_workspace, "id") else old_workspace,
            workspace.id if hasattr(workspace, "id") else workspace,
        )

    no_workspace_access = _no_workspace_access.get()
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        yield
    finally:
        clear_workspace_context()
        # A marked request still reads no workspace rows after the block.
        # Outside such a request this is False, as the clear leaves it.
        _no_workspace_access.set(no_workspace_access)


class WorkspaceContextMiddleware(MiddlewareMixin):
    def process_request(self, request):
        """Start every request from an empty model-manager scope.

        Authentication binds the authorized workspace later in the request.
        Clearing here is intentionally redundant with ``process_response``:
        ASGI workers may reuse a sync execution context after a cancelled or
        otherwise incomplete request, and an inherited workspace would make
        explicit request-scoped ORM queries silently return no rows.
        """
        clear_workspace_context()

    def process_response(self, request, response):
        clear_workspace_context()
        mark = getattr(request, "_close_mcp_key_read", None)
        if mark is not None:
            try:
                mark()
            except Exception as exc:  # noqa: BLE001 - withhold data on any closing failure
                logger.error("mcp_key_closing_read_mark_failed: %s", type(exc).__name__)
                return JsonResponse(
                    {
                        "status": False,
                        "type": "service_unavailable",
                        "code": "read_accounting_unavailable",
                        "detail": "Full-access read accounting is unavailable.",
                    },
                    status=503,
                )
            # No streaming body that could return held-back cases reaches here for the
            # key: the view refused it first (accounts.permissions.RefusesMcpKey), or the
            # trainer authenticator did, and the rest are allow-listed
            # (MCP_KEY_STREAMING_ALLOWED).
        return response

    def process_exception(self, request, exception):
        clear_workspace_context()
