"""Alias of ``tracer.services.read_deadlines.list_cursor``.

The same module object, not a copy: old and new importers share one
``ListCursorError`` and one cursor version. Deleted with this package.
"""

import sys

from tracer.services.read_deadlines import list_cursor as _module
from tracer.services.read_deadlines.list_cursor import *  # noqa: F403

sys.modules[__name__] = _module
