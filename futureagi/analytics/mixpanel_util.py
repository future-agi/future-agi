"""Compatibility names for the server-side product-event tracker.

Server-side product events no longer go to Mixpanel (TH-11673): they are sent
to PostHog by analytics.product_events, under the same event names and
properties. The Mixpanel client and its MIX_PANEL_TOKEN setting are gone.
These names stay for code that still imports them from here.
"""

from analytics.product_events import ProductEventTracker, product_event_tracker

MixpanelTracker = ProductEventTracker
mixpanel_tracker = product_event_tracker

__all__ = ["MixpanelTracker", "mixpanel_tracker"]
