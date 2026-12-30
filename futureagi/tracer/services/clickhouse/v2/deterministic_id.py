"""Alias of ``tracer.services.trajectdb.deterministic_id``.

The same module object, not a copy, so the frozen id formula has one home.
Deleted with this package.
"""

import sys

from tracer.services.trajectdb import deterministic_id as _module
from tracer.services.trajectdb.deterministic_id import *  # noqa: F403

sys.modules[__name__] = _module
