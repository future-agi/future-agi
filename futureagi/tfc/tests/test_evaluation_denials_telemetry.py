"""Telemetry tests for evaluations refused with a 429 or for a usage limit."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tfc.tests import usage_refusal_fixtures
from tfc.utils import evaluation_denials
from tfc.utils.evaluation_denials import EvaluationRateLimited, raise_if_rate_limited

usage_refusals = usage_refusal_fixtures.usage_refusals


class _FakeCache:
    def __init__(self) -> None:
        self.store: dict[str, int] = {}
        self.timeouts: dict[str, int | None] = {}

    def add(self, key: str, value: int, timeout: int | None = None) -> bool:
        if key in self.store:
            return False
        self.store[key] = value
        self.timeouts[key] = timeout
        return True

    def incr(self, key: str, delta: int = 1) -> int:
        if key not in self.store:
            raise ValueError(f"Key {key!r} not found")
        self.store[key] += delta
        return self.store[key]


def _make_rate_limited_row(
    *,
    organization_id: str | None = "org-1",
    window: str = "month",
    limit: int = 1000,
    reset_at: str = "2026-05-01T00:00:00+00:00",
) -> SimpleNamespace:
    return SimpleNamespace(
        status="rate_limited",
        organization_id=organization_id,
        config={"window": window, "limit": limit, "reset_at": reset_at},
    )


def test_below_threshold_denials_do_not_warn() -> None:
    fake_cache = _FakeCache()
    row = _make_rate_limited_row()

    with (
        patch.object(evaluation_denials, "cache", fake_cache),
        patch.object(evaluation_denials, "SUSTAINED_RATE_LIMIT_THRESHOLD", 3),
        patch.object(evaluation_denials, "logger") as mock_logger,
    ):
        for _ in range(2):
            with pytest.raises(EvaluationRateLimited):
                raise_if_rate_limited(row)

    mock_logger.warning.assert_not_called()
    assert fake_cache.store["eval_rate_limit_denials:org-1:month"] == 2


def test_sustained_denials_emit_single_warning_per_cooldown() -> None:
    fake_cache = _FakeCache()
    row = _make_rate_limited_row()

    with (
        patch.object(evaluation_denials, "cache", fake_cache),
        patch.object(evaluation_denials, "SUSTAINED_RATE_LIMIT_THRESHOLD", 3),
        patch.object(evaluation_denials, "logger") as mock_logger,
    ):
        for _ in range(5):
            with pytest.raises(EvaluationRateLimited):
                raise_if_rate_limited(row)

    mock_logger.warning.assert_called_once_with(
        "evaluation_rate_limit_sustained",
        organization_id="org-1",
        window="month",
        limit=1000,
        reset_at="2026-05-01T00:00:00+00:00",
        denial_count=3,
        window_seconds=evaluation_denials.SUSTAINED_RATE_LIMIT_WINDOW_SECONDS,
    )
    assert fake_cache.store["eval_rate_limit_denials:org-1:month"] == 5
    assert (
        fake_cache.timeouts["eval_rate_limit_sustained_alert:org-1:month"]
        == evaluation_denials.SUSTAINED_RATE_LIMIT_ALERT_COOLDOWN_SECONDS
    )


def test_counters_are_isolated_by_organization_and_window() -> None:
    fake_cache = _FakeCache()
    org_a_month = _make_rate_limited_row(organization_id="org-a", window="month")
    org_b_month = _make_rate_limited_row(organization_id="org-b", window="month")
    org_a_day = _make_rate_limited_row(organization_id="org-a", window="day")

    with (
        patch.object(evaluation_denials, "cache", fake_cache),
        patch.object(evaluation_denials, "SUSTAINED_RATE_LIMIT_THRESHOLD", 2),
        patch.object(evaluation_denials, "logger") as mock_logger,
    ):
        for row in (org_a_month, org_b_month, org_a_day):
            with pytest.raises(EvaluationRateLimited):
                raise_if_rate_limited(row)
        mock_logger.warning.assert_not_called()

        with pytest.raises(EvaluationRateLimited):
            raise_if_rate_limited(org_a_month)

    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.kwargs["organization_id"] == "org-a"
    assert mock_logger.warning.call_args.kwargs["window"] == "month"


def test_organization_relation_fallback_extracts_id() -> None:
    fake_cache = _FakeCache()
    row = SimpleNamespace(
        status="rate_limited",
        organization=SimpleNamespace(id="org-rel-42"),
        config='{"window": "hour", "limit": 50}',
    )

    with (
        patch.object(evaluation_denials, "cache", fake_cache),
        patch.object(evaluation_denials, "SUSTAINED_RATE_LIMIT_THRESHOLD", 1),
        patch.object(evaluation_denials, "logger") as mock_logger,
    ):
        with pytest.raises(EvaluationRateLimited):
            raise_if_rate_limited(row)

    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.kwargs["organization_id"] == "org-rel-42"
    assert mock_logger.warning.call_args.kwargs["window"] == "hour"


def test_missing_org_or_cache_failure_still_raises_rate_limited() -> None:
    broken_cache = MagicMock()
    broken_cache.add.side_effect = RuntimeError("redis unavailable")

    row_without_org = SimpleNamespace(status="rate_limited", config={"window": "day"})
    row_with_org = _make_rate_limited_row()

    with (
        patch.object(evaluation_denials, "cache", broken_cache),
        patch.object(evaluation_denials, "logger") as mock_logger,
    ):
        with pytest.raises(EvaluationRateLimited):
            raise_if_rate_limited(row_without_org)
        with pytest.raises(EvaluationRateLimited):
            raise_if_rate_limited(row_with_org)

    mock_logger.warning.assert_not_called()


def test_cache_incr_race_recovers_cleanly() -> None:
    racy_cache = MagicMock()
    racy_cache.add.side_effect = [False, True, True]
    racy_cache.incr.side_effect = ValueError("key expired")

    with (
        patch.object(evaluation_denials, "cache", racy_cache),
        patch.object(evaluation_denials, "SUSTAINED_RATE_LIMIT_THRESHOLD", 1),
        patch.object(evaluation_denials, "logger") as mock_logger,
    ):
        with pytest.raises(EvaluationRateLimited):
            raise_if_rate_limited(_make_rate_limited_row())

    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.kwargs["denial_count"] == 1


def test_non_rate_limited_rows_do_not_increment_or_raise() -> None:
    fake_cache = _FakeCache()
    ok_row = SimpleNamespace(status="success", organization_id="org-1", config={})

    with (
        patch.object(evaluation_denials, "cache", fake_cache),
        patch.object(evaluation_denials, "logger") as mock_logger,
    ):
        raise_if_rate_limited(None)
        raise_if_rate_limited(ok_row)

    assert fake_cache.store == {}
    mock_logger.warning.assert_not_called()


def _refused(**fields) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            "allowed": False,
            "error_code": "BUDGET_PAUSED",
            "dimension": "ai_credits",
            "current_usage": 0,
            "limit": 0,
            "reason": "Usage paused by the budget 'A private name'",
            **fields,
        }
    )


def test_first_usage_refusal_warns_and_the_next_24_hours_are_quiet(
    usage_refusals,
) -> None:
    for _ in range(3):
        evaluation_denials.record_usage_limit_denial("org-1", _refused())

    usage_refusals.assert_one_warning("org-1", refusals=3)
    assert {call.kwargs["timeout"] for call in usage_refusals.cache.add.mock_calls} == {
        24 * 60 * 60
    }


def test_usage_refusal_warns_again_once_its_key_has_expired(usage_refusals) -> None:
    evaluation_denials.record_usage_limit_denial("org-1", _refused())
    usage_refusals.cache.clear()
    evaluation_denials.record_usage_limit_denial("org-1", _refused())

    assert usage_refusals.logger.warning.call_count == 2


def test_each_organization_code_and_dimension_has_its_own_warning(
    usage_refusals,
) -> None:
    refusals = [
        ("org-1", _refused()),
        ("org-2", _refused()),
        ("org-1", _refused(error_code="PAYMENT_REQUIRED")),
        ("org-1", _refused(dimension="eval_judge_runs")),
    ]
    for organization_id, check in refusals * 2:
        evaluation_denials.record_usage_limit_denial(organization_id, check)

    logged = [call.kwargs for call in usage_refusals.logger.warning.mock_calls]
    assert [
        (line["organization_id"], line["error_code"], line["dimension"])
        for line in logged
    ] == [(org, check.error_code, check.dimension) for org, check in refusals]


@pytest.mark.requires_ee
def test_a_paused_budget_is_logged_without_numbers_or_its_name(usage_refusals) -> None:
    from ee.usage.services import metering

    redis = MagicMock()
    redis.get.return_value = b"1"
    with (
        patch.object(metering, "get_redis", return_value=redis),
        patch.object(
            metering, "_budget_pause_words", return_value="Paused by 'A private name'"
        ),
    ):
        check = metering._budget_pause_refusal("org-1", "ai_credits")
    assert (check.error_code, check.current_usage, check.limit) == (
        "BUDGET_PAUSED",
        0,
        0,
    )

    evaluation_denials.record_usage_limit_denial("org-1", check)

    # Compares every field, so nothing else, the reason included, was logged.
    usage_refusals.assert_one_warning("org-1", current_usage=None, limit=None)


def test_a_free_limit_is_logged_with_its_numbers(usage_refusals) -> None:
    evaluation_denials.record_usage_limit_denial(
        "org-1",
        _refused(error_code="FREE_TIER_LIMIT", current_usage=2000.5, limit=2000),
    )

    usage_refusals.assert_one_warning(
        "org-1", "FREE_TIER_LIMIT", current_usage=2000.5, limit=2000
    )


@pytest.mark.parametrize("error_code", ["BUDGET_CHECK_UNAVAILABLE", "RATE_LIMITED"])
def test_refusals_reported_elsewhere_are_not_logged(usage_refusals, error_code) -> None:
    evaluation_denials.record_usage_limit_denial(
        "org-1", _refused(error_code=error_code)
    )

    usage_refusals.cache.add.assert_not_called()
    usage_refusals.logger.warning.assert_not_called()


def test_a_check_without_the_optional_fields_is_still_logged(usage_refusals) -> None:
    evaluation_denials.record_usage_limit_denial(
        "org-1", SimpleNamespace(allowed=False)
    )

    usage_refusals.assert_one_warning("org-1", "unknown", "unknown")


def test_a_failing_cache_or_logger_never_replaces_the_refusal(usage_refusals) -> None:
    usage_refusals.logger.warning.side_effect = RuntimeError("logging failed")
    evaluation_denials.record_usage_limit_denial("org-1", _refused())
    usage_refusals.logger.warning.assert_called_once()

    usage_refusals.logger.reset_mock(side_effect=True)
    usage_refusals.cache.add.side_effect = RuntimeError("redis unavailable")
    evaluation_denials.record_usage_limit_denial("org-2", _refused())
    usage_refusals.logger.warning.assert_not_called()


def test_an_unreadable_check_never_replaces_the_refusal(usage_refusals) -> None:
    class Unreadable:
        @property
        def error_code(self):
            raise RuntimeError("no code")

    evaluation_denials.record_usage_limit_denial("org-1", Unreadable())

    usage_refusals.logger.warning.assert_not_called()
