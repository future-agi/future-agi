from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from structlog.testing import capture_logs

from accounts.services import two_factor_challenge
from accounts.services.two_factor_challenge import (
    ACCOUNT_LIMITS,
    create_challenge,
    validate_challenge,
)


@contextmanager
def _isolated_cache():
    cache.clear()
    try:
        yield
    finally:
        cache.clear()


@pytest.fixture(autouse=True)
def _empty_cache():
    with _isolated_cache():
        yield


def test_hashed_user_id_is_deterministic_and_hides_raw_id():
    raw_id = "11111111-2222-3333-4444-555555555555"
    other_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    digest = two_factor_challenge.hashed_user_id(raw_id)
    assert len(digest) == 16
    assert digest == two_factor_challenge.hashed_user_id(raw_id)
    assert digest != two_factor_challenge.hashed_user_id(other_id)
    assert raw_id not in digest
    assert two_factor_challenge.hashed_user_id(None) == ""
    assert two_factor_challenge.hashed_user_id("") == ""


def test_validate_challenge_account_rate_limit_logs_hashed_user_id():
    raw_user_id = "99999999-8888-7777-6666-555555555555"
    user = SimpleNamespace(id=raw_user_id, email="member@example.com")
    challenge_id = create_challenge(user, ["totp"])
    limit, window = ACCOUNT_LIMITS[0]

    # Seed the account rate counter right at the threshold so the next attempt triggers the warning.
    cache.set(f"2fa_rate:{raw_user_id}:{window}", limit, timeout=window)

    with capture_logs() as logs:
        result = validate_challenge(challenge_id, count_attempt=True)

    assert result is None
    rate_limit_logs = [e for e in logs if e.get("event") == "2fa_account_rate_limited"]
    assert len(rate_limit_logs) == 1
    entry = rate_limit_logs[0]
    assert "user_id" not in entry
    assert entry["user_id_hash"] == two_factor_challenge.hashed_user_id(raw_user_id)
    assert raw_user_id not in str(entry)


def test_isolated_cache_clears_2fa_keys_on_entry_and_exit():
    stale_key = "2fa_challenge:stale"
    cache.set(stale_key, "stale")
    created_keys: list[str] = []

    with _isolated_cache():
        assert cache.get(stale_key) is None
        raw_user_id = "77777777-6666-5555-4444-333333333333"
        user = SimpleNamespace(id=raw_user_id, email="member@example.com")
        challenge_id = create_challenge(user, ["totp"])
        assert validate_challenge(challenge_id, count_attempt=True) is not None
        created_keys = [
            f"2fa_challenge:{challenge_id}",
            f"2fa_challenge_attempts:{challenge_id}",
        ]
        for _, window in ACCOUNT_LIMITS:
            created_keys.append(f"2fa_rate:{user.id}:{window}")
        assert all(cache.get(key) is not None for key in created_keys)

    assert all(cache.get(key) is None for key in created_keys)

    exception_key = "2fa_challenge:exception"
    with pytest.raises(RuntimeError):
        with _isolated_cache():
            cache.set(exception_key, "present")
            raise RuntimeError("exercise cache teardown")
    assert cache.get(exception_key) is None
