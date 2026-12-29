"""Which compared groups (``scope.compare``) a saved report keeps when it is
run again or edited with a scope that names none.

A scope that sends ``compare`` is used as sent, and an empty one is left as
it is. Otherwise the saved split is kept while the project can still see its
prompt version, and the saved date groups only when the run's days cover
both of them.
"""

from __future__ import annotations

import copy
from datetime import datetime

from tracer.services import insights_split


def keep_compare(
    scope: dict, saved: dict, days: tuple[datetime, datetime] | None, project
) -> dict:
    """``scope`` with the saved scope's compare when it still applies, as a
    new dict. ``days`` is the [start, end] the run reads, or None."""
    from ee.agenthub.insights import contrast

    scope = dict(scope or {})
    if not scope or "compare" in scope:
        return scope
    compared = contrast.compare_of(saved)
    if compared is None:
        return scope
    stored = saved["compare"]
    if "split" in compared:
        if insights_split.candidate(project, compared["split"]) is None:
            return scope
    else:
        if days is None:
            return scope
        start, end = days
        for name in contrast.GROUPS:
            window = contrast._window(stored[name])
            if window is None or not (start <= window[0] and window[1] <= end):
                return scope
    scope["compare"] = copy.deepcopy(stored)
    return scope
