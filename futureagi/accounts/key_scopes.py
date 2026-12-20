"""API key scope primitives (library module).

A key carries one scope. ``full`` (the default, and every key made before
scopes existed) acts as the person who made it. ``observe:read`` reads the
public Observe query API and nothing else.

A narrower scope is refused everywhere by default when auth wiring is active:
a view admits it only by listing ``RequiresKeyScope(<scope>)`` in its
``permission_classes``, and then only for reads (GET/HEAD/OPTIONS). Callers in
``accounts.authentication`` invoke ``refuse_scoped_key_request`` once the org
API key scope field and issuance flow are wired in. Session and JWT callers are
never affected.
"""

from __future__ import annotations

from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission

SCOPE_FULL = "full"
SCOPE_OBSERVE_READ = "observe:read"
# Opt-in only: never a default, never implied by ``full``, never added to an
# existing key. A key holds it only when made or edited to hold it explicitly,
# and it admits nothing but the routes that list ``RequiresOptInKeyScope`` for it.
SCOPE_EVALUATIONS_RUN = "evaluations:run"

KEY_SCOPE_CHOICES = [
    (SCOPE_FULL, "Full access"),
    (SCOPE_OBSERVE_READ, "Read-only (Observe)"),
    (SCOPE_EVALUATIONS_RUN, "Run evaluations (version evaluations API)"),
]
KEY_SCOPES = frozenset(value for value, _ in KEY_SCOPE_CHOICES)

SCOPE_HELP_TEXT = (
    "What the key may do. 'full' (default) acts as the person who made it;"
    " 'observe:read' only reads traces, runs and threads through the public"
    " Observe query API and is refused by every other call; 'evaluations:run'"
    " only calls the version evaluations API and is refused by every other call."
)

REFUSED_CODE = "api_key_scope_refused"
REFUSED_DETAIL = "This API key is read-only and cannot make this call."


OPT_IN_SCOPES = frozenset({SCOPE_EVALUATIONS_RUN})


class _KeyScopePermission(BasePermission):
    """Base of every ``RequiresKeyScope(...)`` class; ``scopes`` names the admitted narrow scopes."""

    scopes: frozenset = frozenset()
    message = REFUSED_DETAIL
    code = REFUSED_CODE

    def has_permission(self, request, view):
        key = getattr(request, "org_api_key", None)
        if key is None:
            return True  # Session and JWT callers: unchanged.
        scope = getattr(key, "scope", None) or SCOPE_FULL
        if scope == SCOPE_FULL:
            return True
        return scope in self.scopes and request.method in SAFE_METHODS


def RequiresKeyScope(*scopes: str) -> type[BasePermission]:  # noqa: N802 - reads as a permission class
    """A DRF permission class admitting API keys whose scope is ``full`` or one of ``scopes``.

    A narrow scope only ever reads: unsafe methods are refused for it.
    """
    unknown = set(scopes) - KEY_SCOPES
    if unknown:
        raise ValueError(f"Unknown API key scope: {sorted(unknown)}")
    if set(scopes) & OPT_IN_SCOPES:
        raise ValueError("An opt-in scope is admitted only by RequiresOptInKeyScope")
    admitted = frozenset(scopes) - {SCOPE_FULL}
    return type(
        f"RequiresKeyScope[{','.join(sorted(admitted)) or SCOPE_FULL}]",
        (_KeyScopePermission,),
        {"scopes": admitted},
    )


class _OptInKeyScopePermission(_KeyScopePermission):
    """Admits an API key holding exactly one opt-in scope, for every method.

    Session and JWT callers are refused too, and so is a ``full`` key: the
    scope is never implied by another.
    """

    message = "This call needs an API key that holds the evaluations:run scope."
    code = "scope"

    def has_permission(self, request, view):
        key = getattr(request, "org_api_key", None)
        return (
            key is not None
            and (getattr(key, "scope", None) or SCOPE_FULL) in self.scopes
        )


def RequiresOptInKeyScope(scope: str) -> type[BasePermission]:  # noqa: N802 - reads as a permission class
    """A DRF permission class admitting only API keys that explicitly hold ``scope``."""
    if scope not in OPT_IN_SCOPES:
        raise ValueError(f"Not an opt-in API key scope: {scope!r}")
    return type(
        f"RequiresOptInKeyScope[{scope}]",
        (_OptInKeyScopePermission,),
        {"scopes": frozenset({scope})},
    )


def admits_opt_in_scope(permission_classes, scope: str) -> bool:
    """Whether ``permission_classes`` declares the opt-in ``scope``."""
    return any(
        isinstance(cls, type)
        and issubclass(cls, _OptInKeyScopePermission)
        and scope in cls.scopes
        for cls in permission_classes or ()
    )


def admits_scope(permission_classes, scope: str) -> bool:
    """Whether ``permission_classes`` declares ``scope`` through ``RequiresKeyScope``."""
    return any(
        isinstance(cls, type)
        and issubclass(cls, _KeyScopePermission)
        and scope in cls.scopes
        for cls in permission_classes or ()
    )


def _view_permission_classes(request):
    """The resolved route's permission classes, including per-action overrides."""
    match = getattr(request, "resolver_match", None)
    func = getattr(match, "func", None)
    cls = getattr(func, "cls", None) or getattr(func, "view_class", None)
    if cls is None:
        return ()
    initkwargs = getattr(func, "initkwargs", None) or {}
    return initkwargs.get("permission_classes", getattr(cls, "permission_classes", ()))


def refuse_scoped_key_request(request, org_api_key) -> None:
    """Raise 403 unless this key's scope may make this call.

    Fails closed: a narrow scope is refused without a resolved route (callers
    that turn a key into a session or token pass none), on a route that does
    not declare the scope, on any write, and for a scope this build does not
    know.
    """
    scope = getattr(org_api_key, "scope", None) or SCOPE_FULL
    if scope == SCOPE_FULL:
        return
    if scope in KEY_SCOPES and request is not None:
        classes = _view_permission_classes(request)
        if scope in OPT_IN_SCOPES:
            if admits_opt_in_scope(classes, scope):
                return
        elif getattr(request, "method", None) in SAFE_METHODS and admits_scope(
            classes, scope
        ):
            return
    raise PermissionDenied(REFUSED_DETAIL, code=REFUSED_CODE)
