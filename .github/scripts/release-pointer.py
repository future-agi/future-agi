#!/usr/bin/env python3
"""Compatibility entry point forwarding to the composite action script."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_ACTION_SCRIPT = (
    Path(__file__).resolve().parents[1] / "actions" / "release-pointer" / "release-pointer.py"
)
_SPEC = importlib.util.spec_from_file_location("_release_pointer_action", _ACTION_SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MODULE
_SPEC.loader.exec_module(_MODULE)

for _name in dir(_MODULE):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_MODULE, _name)

if __name__ == "__main__":
    sys.exit(_MODULE.main())
