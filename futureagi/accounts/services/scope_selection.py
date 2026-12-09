"""Resolve explicit request selectors without consulting user preferences."""

from uuid import UUID

from rest_framework.exceptions import PermissionDenied


def credential_organization_id(request):
    """None denotes an independent session, never a missing binding."""
    scope = getattr(request, "auth_scope", None)
    key = getattr(request, "org_api_key", None)
    bindings = []
    if scope is not None:
        bindings.append(getattr(scope, "org_id", None))
    if key is not None:
        bindings.append(getattr(key, "organization_id", None))
    if not bindings:
        return None
    try:
        ids = {UUID(str(value)) for value in bindings}
    except ValueError:
        ids = set()
    if len(ids) != 1:
        raise PermissionDenied("Invalid organization binding.")
    return ids.pop()


def selection_denied(request, kind):
    if getattr(request, "auth_scope", None) is not None:
        return PermissionDenied(
            "This session is bound to the organization that signed you in",
            code="saml_scope_conflict",
        )
    return PermissionDenied(
        f"Access denied to this {kind}", code="tenant_selection_unavailable"
    )


def explicit_scope_id(request, kind, *, bound_id=None, bound_route_only=False):
    """Every supplied UUID must agree; only omission allows a default.

    With ``bound_id`` a directory route's own target is read too, and the
    selection must be the bound one. With ``bound_route_only`` only a directory
    route's target must be the bound one: a header or query parameter naming
    another is returned, and the caller keeps its binding.
    """
    header = f"X-{kind.title()}-Id"
    param = f"{kind}_id"
    values = [request.headers[header]] if header in request.headers else []
    query = request.GET
    if param in query:
        items = query.getlist(param) if hasattr(query, "getlist") else [query[param]]
        if not items:
            raise selection_denied(request, kind)
        values.extend(items)
    routed = False
    if bound_id is not None:
        # Directory routes may identify their target independently of the header.
        match = getattr(request, "resolver_match", None)
        context = getattr(request, "parser_context", None) or {}
        for kwargs in (getattr(match, "kwargs", None), context.get("kwargs")):
            if kwargs and param in kwargs:
                values.append(kwargs[param])
                routed = True
    if not values:
        return None
    try:
        ids = {UUID(str(value)) for value in values}
    except ValueError:
        raise selection_denied(request, kind) from None
    if len(ids) != 1:
        raise selection_denied(request, kind)
    selected = ids.pop()
    if (
        bound_id is not None
        and selected != bound_id
        and (routed or not bound_route_only)
    ):
        raise selection_denied(request, kind)
    return selected
