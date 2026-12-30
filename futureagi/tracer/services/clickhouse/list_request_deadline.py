"""Alias of ``tracer.services.read_deadlines.list_request_deadline``.

The same module object, not a copy: old and new importers share one set of
classes. Deleted with this package.
"""

import sys

from tracer.services.read_deadlines import list_request_deadline as _module
from tracer.services.read_deadlines.list_request_deadline import *  # noqa: F403

sys.modules[__name__] = _module
