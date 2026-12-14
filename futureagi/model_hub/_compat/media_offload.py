"""Fallback media offload helper until tracer.utils.media_offload lands."""  # noqa: FORMAT

# noqa: I001
from __future__ import annotations


def resolve_media(value, *args, **kwargs):
    try:
        from tracer.utils.media_offload import resolve_media as _resolve

        return _resolve(value, *args, **kwargs)
    except ImportError:
        return value
