"""Every robust after-commit hook has a name for Django's error log.

``transaction.on_commit(func, robust=True)`` promises that an error in ``func``
is logged and goes no further. Django 5.2 names the hook in that log line with
``func.__qualname__``, which a ``functools.partial`` and other callable objects
do not have. The log line then raised in place of the hook: the request failed
after its data was committed, and the hooks after that one never ran.

So a robust hook without a ``__qualname__`` gets one when it is registered: the
name of the step inside a partial, or the name of the object's type. The name
is never ``repr(func)``, which shows the arguments of a partial. Django 6.1 logs
that ``repr`` for a hook without a name, so this stays useful there.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial, wraps
from threading import Lock
from typing import Any

_MARK = "_tfc_names_commit_hooks"
_LOCK = Lock()


def _qualname(func: Any) -> str | None:
    try:
        name = func.__qualname__
        return name if isinstance(name, str) else None
    except Exception:  # noqa: BLE001 - naming a hook never fails the caller
        return None


def _step_name(func: Any) -> str:
    step = func
    try:
        while isinstance(step, partial):
            step = step.func
    except Exception:  # noqa: BLE001 - an object may refuse even its class
        return type(step).__qualname__
    return _qualname(step) or type(step).__qualname__


def _takes_name(func: Any, name: str) -> bool:
    try:
        func.__qualname__ = name
    except Exception:  # noqa: BLE001 - the caller wraps such an object
        return False
    return _qualname(func) is not None


def named_hook(func: Callable[[], Any]) -> Callable[[], Any]:
    """``func`` itself, with a ``__qualname__``. An object that takes no
    attribute is wrapped in a function that has the name."""
    if _qualname(func) is not None:
        return func
    name = _step_name(func)
    if _takes_name(func, name):
        return func

    def hook() -> Any:
        return func()

    hook.__qualname__ = name
    return hook


def _naming(on_commit: Any) -> Any:
    @wraps(on_commit)
    def run(self: Any, func: Any, robust: bool = False) -> Any:
        if robust and callable(func):
            func = named_hook(func)
        return on_commit(self, func, robust)

    setattr(run, _MARK, True)
    return run


def install_commit_hook_names() -> bool:
    """Wrap ``on_commit`` of Django's database connections once (idempotent)."""
    from django.db.backends.base.base import BaseDatabaseWrapper

    method = "on_commit"
    with _LOCK:
        current = getattr(BaseDatabaseWrapper, method)
        if not getattr(current, _MARK, False):
            setattr(BaseDatabaseWrapper, method, _naming(current))
    return True
