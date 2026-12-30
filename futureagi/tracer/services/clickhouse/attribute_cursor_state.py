"""Alias of ``tracer.services.read_deadlines.attribute_cursor_state``.

The same module object, not a copy: old and new importers share one
``AttributeCursorStateError``. Deleted with this package.
"""

import sys

from tracer.services.read_deadlines import attribute_cursor_state as _module
from tracer.services.read_deadlines.attribute_cursor_state import *  # noqa: F403

sys.modules[__name__] = _module
