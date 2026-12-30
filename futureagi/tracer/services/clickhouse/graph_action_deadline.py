"""Alias of ``tracer.services.read_deadlines.graph_action_deadline``.

The same module object, not a copy: old and new importers share one set of
classes. Deleted with this package.
"""

import sys

from tracer.services.read_deadlines import graph_action_deadline as _module
from tracer.services.read_deadlines.graph_action_deadline import *  # noqa: F403

sys.modules[__name__] = _module
