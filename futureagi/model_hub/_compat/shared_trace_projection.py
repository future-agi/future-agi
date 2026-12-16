"""Fallback shared trace projection helpers until tracer.utils.shared_trace_projection lands."""  # noqa: FORMAT

# noqa: I001
from __future__ import annotations


def _policy_mode(project=None, *args, **kwargs) -> str:
    try:
        from tracer.utils.shared_trace_projection import _policy_mode as _fn

        return _fn(project, *args, **kwargs)
    except ImportError:
        return "full"


def _scrubbed_pair(value, *args, **kwargs):
    try:
        from tracer.utils.shared_trace_projection import _scrubbed_pair as _fn

        return _fn(value, *args, **kwargs)
    except ImportError:
        return value
