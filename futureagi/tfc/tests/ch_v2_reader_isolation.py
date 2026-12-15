"""Prevent ``tracer.services.clickhouse.v2.get_reader`` monkeypatches from
leaking into modules lazily imported during a test.

``pytest.ini`` loads this module as a plugin (``-p tfc.tests.ch_v2_reader_isolation``).

Tests patch ``tracer.services.clickhouse.v2.get_reader`` to intercept
function-local imports. When such a test triggers the first lazy import of a
module doing top-level ``from tracer.services.clickhouse.v2 import get_reader``
(for example, Django URLconf lazily importing ``tracer.views.dataset`` on an
xdist worker), that module binds the fake permanently even after
``monkeypatch`` or ``mock.patch`` restores ``v2.get_reader``.

Snapshotting ``sys.modules`` on patch entry and rebinding only newly imported
modules whose ``get_reader`` matches a patched fake by identity (``is``)
eliminates order-dependent worker leaks without touching unrelated bindings or
direct per-module ``patch("<mod>.get_reader")`` overrides.
"""

from __future__ import annotations

import sys
import threading
import types
from typing import Any

import pytest

_LOCK = threading.Lock()
_ORIGINAL_GET_READER: Any = None
_SEEN_FAKES: list[object] = []
_MODULES_BEFORE_PATCH: set[str] | None = None


def _repair_leaked_bindings(
    modules_before: set[str],
    fakes: list[object],
    real: Any,
) -> list[str]:
    """Rebind ``get_reader`` on modules first imported while ``v2.get_reader`` was patched."""
    repaired: list[str] = []
    for mod_name in set(sys.modules) - modules_before:
        mod = sys.modules.get(mod_name)
        if not isinstance(mod, types.ModuleType):
            continue
        mod_dict = object.__getattribute__(mod, "__dict__")
        if "get_reader" not in mod_dict:
            continue
        bound = mod_dict["get_reader"]
        if any(bound is fake for fake in fakes):
            mod_dict["get_reader"] = real
            repaired.append(mod_name)
    return repaired


class _TrackedChV2Module(types.ModuleType):
    """Module subclass that repairs leaked ``get_reader`` bindings on restore."""

    def __setattr__(self, name: str, value: Any) -> None:
        global _MODULES_BEFORE_PATCH
        if name != "get_reader" or _ORIGINAL_GET_READER is None:
            super().__setattr__(name, value)
            return
        real = _ORIGINAL_GET_READER
        fakes_to_repair: list[object] = []
        modules_before: set[str] | None = None
        with _LOCK:
            super().__setattr__(name, value)
            if value is real:
                if _SEEN_FAKES:
                    fakes_to_repair = list(_SEEN_FAKES)
                    modules_before = _MODULES_BEFORE_PATCH
                    _SEEN_FAKES.clear()
                    _MODULES_BEFORE_PATCH = None
            else:
                if not _SEEN_FAKES:
                    _MODULES_BEFORE_PATCH = set(sys.modules)
                _SEEN_FAKES.append(value)
        if fakes_to_repair and modules_before is not None:
            _repair_leaked_bindings(modules_before, fakes_to_repair, real)


def install() -> None:
    """Capture the real ``v2.get_reader`` once and install the patch tracker."""
    global _ORIGINAL_GET_READER
    import tracer.services.clickhouse.v2 as ch_v2

    with _LOCK:
        if _ORIGINAL_GET_READER is None:
            _ORIGINAL_GET_READER = ch_v2.get_reader
        if not isinstance(ch_v2, _TrackedChV2Module):
            ch_v2.__class__ = _TrackedChV2Module


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("numprocesses", None) and not hasattr(config, "workerinput"):
        return
    install()
