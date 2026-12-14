import pytest


@pytest.fixture(autouse=True)
def _clear_telemetry_opt_out(monkeypatch):
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.delenv("FUTURE_AGI_ANALYTICS", raising=False)
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)
