import pytest


@pytest.fixture(autouse=True)
def _clear_telemetry_opt_out(monkeypatch):
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.delenv("FUTURE_AGI_ANALYTICS", raising=False)
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)


@pytest.fixture(autouse=True)
def _fresh_product_event_profiles():
    """Each test starts with no event-written profiles remembered, so the
    shared tracker's per-process cache does not leak between tests."""
    from analytics.product_events import product_event_tracker

    product_event_tracker.reset_profile_cache()
    yield
    product_event_tracker.reset_profile_cache()
