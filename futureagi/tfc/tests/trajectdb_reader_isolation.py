"""Prevent ``span_reader.get_reader`` monkeypatches from leaking into modules
lazily imported during a test.

``pytest.ini`` loads this module as a plugin
(``-p tfc.tests.trajectdb_reader_isolation``).

Tests patch ``tracer.services.trajectdb.span_reader.get_reader`` to intercept
function-local imports. When such a test triggers the first import of a module
that binds the name at its top (``from ...span_reader import get_reader``, for
example ``tracer.views.dataset`` through the lazily loaded URL conf), that module
keeps the fake after ``monkeypatch`` or ``mock.patch`` has restored the original.

So the module notes what was imported before a patch, and on restore rebinds the
modules imported since whose ``get_reader`` *is* one of the fakes. Unrelated
bindings and patches of ``<module>.get_reader`` itself are left alone.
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
    modules_before: set[str], fakes: list[object], real: Any
) -> list[str]:
    """Rebind ``get_reader`` in modules first imported while it was patched."""
    repaired: list[str] = []
    for name in set(sys.modules) - modules_before:
        module = sys.modules.get(name)
        if not isinstance(module, types.ModuleType):
            continue
        # Not getattr: a module's ``__getattr__`` may import or raise.
        namespace = object.__getattribute__(module, "__dict__")
        if any(namespace.get("get_reader") is fake for fake in fakes):
            namespace["get_reader"] = real
            repaired.append(name)
    return repaired


class _TrackedReaderModule(types.ModuleType):
    """``span_reader`` with a ``get_reader`` whose patches are followed."""

    def __setattr__(self, name: str, value: Any) -> None:
        global _MODULES_BEFORE_PATCH
        if name != "get_reader" or _ORIGINAL_GET_READER is None:
            super().__setattr__(name, value)
            return
        fakes: list[object] = []
        modules_before: set[str] | None = None
        with _LOCK:
            super().__setattr__(name, value)
            if value is not _ORIGINAL_GET_READER:
                if not _SEEN_FAKES:
                    _MODULES_BEFORE_PATCH = set(sys.modules)
                _SEEN_FAKES.append(value)
            elif _SEEN_FAKES:
                fakes, modules_before = list(_SEEN_FAKES), _MODULES_BEFORE_PATCH
                _SEEN_FAKES.clear()
                _MODULES_BEFORE_PATCH = None
        if fakes and modules_before is not None:
            _repair_leaked_bindings(modules_before, fakes, _ORIGINAL_GET_READER)


def install() -> None:
    """Keep the real ``get_reader`` and start following its patches, once."""
    global _ORIGINAL_GET_READER
    from tracer.services.trajectdb import span_reader

    with _LOCK:
        if _ORIGINAL_GET_READER is None:
            _ORIGINAL_GET_READER = span_reader.get_reader
        if not isinstance(span_reader, _TrackedReaderModule):
            span_reader.__class__ = _TrackedReaderModule


@pytest.fixture(autouse=True, scope="session")
def _trajectdb_reader_isolation() -> None:
    """Session-scoped, so Django is configured before the reader is imported."""
    install()
