"""Fallback hard_erase helpers for management command compatibility."""  # noqa: FORMAT

# noqa: I001
from __future__ import annotations


def authorized_scope(*args, **kwargs):
    try:
        from accounts.services.hard_erase import authorized_scope as _fn
    except ImportError:
        from model_hub._compat.hard_erase import authorized_scope as _fn
    return _fn(*args, **kwargs)


def locked_preflight(*args, **kwargs):
    try:
        from accounts.services.hard_erase import locked_preflight as _fn
    except ImportError:
        from model_hub._compat.hard_erase import locked_preflight as _fn
    return _fn(*args, **kwargs)


def issuance_entry(*args, **kwargs):
    try:
        from accounts.services.hard_erase_issuance_entry import issuance_entry as _fn
    except ImportError:
        from model_hub._compat.hard_erase import issuance_entry as _fn
    return _fn(*args, **kwargs)
