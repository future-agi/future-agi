from types import SimpleNamespace

from django.core.cache import cache
from structlog.testing import capture_logs

from accounts.services import two_factor_challenge
from accounts.services.two_factor_challenge import (
    ACCOUNT_LIMITS,
    create_challenge,
    validate_challenge,
)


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
    cache.clear()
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
