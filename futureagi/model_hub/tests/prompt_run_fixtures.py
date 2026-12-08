"""Opt-in isolation for the prompt-run contract test modules."""

from contextlib import ExitStack

import pytest
from django.core.cache import caches
from django.core.cache.backends.locmem import LocMemCache

from model_hub.utils.prompt_run_lease import PromptRunLease


@pytest.fixture(autouse=True)
def isolated_prompt_runs(settings, monkeypatch):
    settings.CACHES = {
        **settings.CACHES,
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "isolated-prompt-run-tests",
        },
    }
    acquired = []
    acquire = PromptRunLease.acquire

    def tracked_acquire(candidate):
        lease = acquire(candidate)
        if lease is not None:
            acquired.append(lease)
        return lease

    monkeypatch.setattr(PromptRunLease, "acquire", tracked_acquire)
    with ExitStack() as cleanup:
        cleanup.callback(caches["default"].clear)
        yield cleanup
        # A worker heartbeat still running here means its job never released
        # the lease: stop it with a bounded join, then fail the test so a lost
        # cleanup path is reported rather than hidden by this teardown.
        leaked = []
        for lease in acquired:
            thread = lease._thread
            if thread is not None and thread.is_alive():
                lease._stop.set()
                thread.join(timeout=5)
                leaked.append(lease.key)
                assert not thread.is_alive(), f"heartbeat for {lease.key} did not stop"
        assert not leaked, f"heartbeat still running at teardown: {leaked}"


@pytest.fixture
def age_prompt_cache(isolated_prompt_runs):
    """Move only this store's deadlines, never Django's process-wide clock."""
    backend = caches["default"]
    assert isinstance(backend, LocMemCache)

    def advance(seconds):
        with backend._lock:
            for key, expiry in backend._expire_info.items():
                if expiry is not None:
                    backend._expire_info[key] = expiry - seconds

    return advance
