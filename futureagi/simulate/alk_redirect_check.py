"""Build-time check that installed ALK HTTP/Vapi wrappers disable redirects.

Stdlib-only so it runs directly inside ``/opt/alk-venv/bin/python`` during
image builds without importing backend dependencies, and is imported directly
by unit tests so the Dockerfile check and tests share one definition.
"""

from __future__ import annotations

import ast
import importlib
import inspect
from typing import Any

_REDIRECT_KWARGS: frozenset[str] = frozenset({"follow_redirects", "allow_redirects"})
_HTTPX_CLIENT_NAMES: frozenset[str] = frozenset({"Client", "AsyncClient"})
_VAPI_CLIENT_VERBS: frozenset[str] = frozenset(
    {
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "head",
        "options",
        "stream",
        "send",
        "request",
    }
)


def _is_false_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _has_follow_redirects_false(call: ast.Call) -> bool:
    return any(
        kw.arg == "follow_redirects" and _is_false_constant(kw.value)
        for kw in call.keywords
    )


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _reject_non_false_redirect_kwargs(tree: ast.AST, module_label: str) -> None:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.keyword)
            and node.arg in _REDIRECT_KWARGS
            and not _is_false_constant(node.value)
        ):
            raise SystemExit(
                f"{module_label} must not pass {node.arg} with a non-False value"
            )


def check_http_wrapper_source(source: str) -> None:
    """Validate ``fi.simulate.agent.wrappers.http`` AST redirect invariants."""
    tree = ast.parse(source)
    _reject_non_false_redirect_kwargs(tree, "http wrapper")

    client_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) in _HTTPX_CLIENT_NAMES
    ]
    if not client_calls or not all(
        _has_follow_redirects_false(call) for call in client_calls
    ):
        raise SystemExit(
            "http wrapper Client/AsyncClient calls must set follow_redirects=False"
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "urlopen":
            raise SystemExit(
                "http wrapper must not call urlopen directly; use build_opener(_NoRedirect())"
            )

    opener_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) == "build_opener"
    ]
    if not opener_calls or not all(
        any(
            isinstance(arg, ast.Call) and _call_name(arg) == "_NoRedirect"
            for arg in call.args
        )
        for call in opener_calls
    ):
        raise SystemExit("http wrapper build_opener calls must include _NoRedirect()")


def check_no_redirect_handler(http_module: Any) -> None:
    """Validate ``_NoRedirect().redirect_request(...)`` returns ``None``."""
    handler_cls = getattr(http_module, "_NoRedirect", None)
    if handler_cls is None:
        raise SystemExit("http wrapper must define _NoRedirect")
    result = handler_cls().redirect_request(
        None, None, 302, "", {}, "https://example.invalid"
    )
    if result is not None:
        raise SystemExit("_NoRedirect.redirect_request must return None")


def check_vapi_endpoint_source(source: str) -> None:
    """Validate ``fi.simulate.endpoints.vapi`` AST redirect invariants."""
    tree = ast.parse(source)
    _reject_non_false_redirect_kwargs(tree, "vapi endpoint")

    vapi_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _VAPI_CLIENT_VERBS
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "_client"
    ]
    if not vapi_calls or not all(
        _has_follow_redirects_false(call) for call in vapi_calls
    ):
        raise SystemExit("vapi _client calls must set follow_redirects=False")


def verify_installed_alk() -> None:
    """Run all build-time redirect checks against the installed ``fi`` package."""
    http_mod = importlib.import_module("fi.simulate.agent.wrappers.http")
    vapi_mod = importlib.import_module("fi.simulate.endpoints.vapi")

    check_http_wrapper_source(inspect.getsource(http_mod))
    check_no_redirect_handler(http_mod)
    check_vapi_endpoint_source(inspect.getsource(vapi_mod))


if __name__ == "__main__":
    verify_installed_alk()
