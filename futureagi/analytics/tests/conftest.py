import pytest


@pytest.fixture(autouse=True)
def hosted_service_mode(monkeypatch):
    """These tests describe the hosted service: POSTHOG_API_KEY alone decides.

    A test process has no cloud deployment settings, so it would otherwise
    take the self-hosted path (analytics/self_hosted.py), which
    test_self_hosted_posthog.py covers. Trackers built during the test, and
    the shared one built at import, both see the hosted service.
    """
    import analytics.posthog_util as posthog_util
    import tfc.deployment_telemetry.config as telemetry_config

    monkeypatch.setattr(telemetry_config, "is_self_hosted_deployment", lambda: False)
    monkeypatch.setattr(posthog_util.posthog_tracker, "self_hosted", False)


@pytest.fixture(autouse=True)
def _fresh_product_event_profiles():
    """Each test starts with no event-written profiles remembered, so the
    shared tracker's per-process cache does not leak between tests."""
    from analytics.product_events import product_event_tracker

    product_event_tracker.reset_profile_cache()
    yield
    product_event_tracker.reset_profile_cache()
