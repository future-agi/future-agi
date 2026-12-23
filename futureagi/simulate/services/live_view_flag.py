"""Single rollout switch for Simulation Live View (`simulate.liveView`)."""

from __future__ import annotations

from django.conf import settings

from simulate.constants.live_view import SIMULATE_LIVE_VIEW_CAPABILITY_ID


def live_view_enabled(org=None) -> bool:
    """Return whether Simulation Live View is enabled for this deployment or org."""
    if getattr(settings, "SIMULATE_LIVE_VIEW_ENABLED", False):
        return True
    allowed_orgs: frozenset[str] = getattr(
        settings, "SIMULATE_LIVE_VIEW_ORG_IDS", frozenset()
    )
    if org is not None and allowed_orgs:
        org_id = getattr(org, "id", org)
        if org_id is not None and str(org_id) in allowed_orgs:
            return True
    return False


__all__ = ["SIMULATE_LIVE_VIEW_CAPABILITY_ID", "live_view_enabled"]
