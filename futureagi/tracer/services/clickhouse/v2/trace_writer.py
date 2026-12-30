"""Old name of ``tracer.services.trajectdb.writers.traces`` for callers not moved
yet: ``views/trace.py`` and ``model_hub/services/automation_actions.py``.

Nothing here writes to ClickHouse.
"""

from tracer.services.trajectdb.writers.traces import (
    store_traces_on_commit as mirror_traces_on_commit,
)

__all__ = ["mirror_traces_on_commit"]
