"""A fix's check runs neither meet an organization's eval limits nor count towards them."""

from datetime import UTC, datetime, timedelta

import pytest
from django.db import DatabaseError
from django.utils import timezone

from ee.usage.deployment import DeploymentMode
from ee.usage.models.usage import APICallLog, APICallType, RateLimit
from ee.usage.utils.usage_entries import (
    check_if_api_call_is_rate_limited,
    create_organization_subscription_if_not_exists,
)
from tfc.constants.api_calls import (
    DATASET_EVALUATION_SOURCE,
    FIX_CHECK_RUN_EVAL_SOURCE,
    APICallStatusChoices,
    APICallTypeChoices,
)

pytestmark = pytest.mark.django_db

# Limited on its own, and limited together with the other eval calls.
CALL_TYPES = [
    APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
    APICallTypeChoices.DATASET_EVALUATION.value,
]


@pytest.fixture(params=CALL_TYPES)
def call_type(request, organization, monkeypatch):
    """A call type the organization may use once in a minute."""
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    subscription = create_organization_subscription_if_not_exists(organization)
    for name in CALL_TYPES:
        one, _ = APICallType.objects.get_or_create(name=name)
        RateLimit.objects.update_or_create(
            api_call_type=one,
            subscription_tier=subscription.subscription_tier,
            organization=None,
            defaults={
                "minute_limit": 1,
                "hour_limit": 100,
                "day_limit": 100,
                "month_limit": 100,
            },
        )
    return APICallType.objects.get(name=request.param)


def _logged(organization, call_type, source):
    return APICallLog.objects.create(
        organization=organization,
        api_call_type=call_type,
        cost=0,
        status=APICallStatusChoices.SUCCESS.value,
        source=source,
    )


def _limited(organization, call_type, source):
    return check_if_api_call_is_rate_limited(organization, call_type.name, source)[0]


def test_an_organization_at_its_limit_is_limited(organization, call_type):
    _logged(organization, call_type, "simulate")

    assert _limited(organization, call_type, "simulate") is True


def test_soft_deleting_a_log_preserves_the_limit_and_reset(organization, call_type):
    RateLimit.objects.filter(api_call_type=call_type).update(minute_limit=2)
    first = _logged(organization, call_type, "simulate")
    assert _limited(organization, call_type, "simulate") is False

    _logged(organization, call_type, "simulate")
    limited, config = check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    )
    assert limited is True
    assert config["reset_at"] == (first.created_at + timedelta(minutes=1)).isoformat()

    updated = APICallLog.objects.filter(pk=first.pk).update(
        deleted=True, deleted_at=timezone.now()
    )
    assert updated == 1
    after_deletion = check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    )
    assert after_deletion == (True, config)


def test_unset_minute_limit_still_checks_hourly_window(organization, call_type):
    RateLimit.objects.filter(api_call_type=call_type).update(
        minute_limit=None, hour_limit=1
    )
    _logged(organization, call_type, "simulate")

    limited, config = check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    )

    assert limited is True
    assert isinstance(config.pop("reset_at"), str)
    assert config == {
        "api_call_type": call_type.name,
        "time": "hourly",
        "title": " ".join(call_type.name.split("_")),
        "duration": "hour",
        "window": "hour",
        "limit": 1,
    }


@pytest.mark.parametrize(
    ("unset_window", "reached_window", "expected_time"),
    [("hour", "day", "daily"), ("day", "month", "monthly")],
)
def test_unset_window_still_checks_later_window(
    organization, call_type, unset_window, reached_window, expected_time
):
    limits = {"minute_limit": 2, "hour_limit": 2, "day_limit": 2, "month_limit": 2}
    limits[f"{unset_window}_limit"] = None
    limits[f"{reached_window}_limit"] = 1
    RateLimit.objects.filter(api_call_type=call_type).update(**limits)
    _logged(organization, call_type, "simulate")

    limited, config = check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    )

    assert limited is True
    assert config["time"] == expected_time
    assert config["limit"] == 1


def test_all_unset_windows_allow_call(organization, call_type):
    RateLimit.objects.filter(api_call_type=call_type).update(
        minute_limit=None, hour_limit=None, day_limit=None, month_limit=None
    )
    _logged(organization, call_type, "simulate")

    assert check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    ) == (
        False,
        {},
    )


def test_all_set_windows_under_limit_allow_call(organization, call_type):
    RateLimit.objects.filter(api_call_type=call_type).update(
        minute_limit=2, hour_limit=2, day_limit=2, month_limit=2
    )
    _logged(organization, call_type, "simulate")

    assert check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    ) == (
        False,
        {},
    )


def test_a_check_run_eval_passes_an_organization_at_its_limit(organization, call_type):
    _logged(organization, call_type, "simulate")

    assert _limited(organization, call_type, FIX_CHECK_RUN_EVAL_SOURCE) is False


def test_a_check_run_eval_does_not_use_the_limit_up(organization, call_type):
    _logged(organization, call_type, FIX_CHECK_RUN_EVAL_SOURCE)

    assert _limited(organization, call_type, "simulate") is False


def test_a_dataset_eval_preview_counts_towards_the_limit(organization, call_type):
    """The dataset eval previews record DATASET_EVALUATION_SOURCE whatever source
    their request names, so a preview uses the limit up and meets it."""
    _logged(organization, call_type, DATASET_EVALUATION_SOURCE)

    assert _limited(organization, call_type, DATASET_EVALUATION_SOURCE) is True
    assert _limited(organization, call_type, "simulate") is True


def test_reset_metadata_uses_latest_blocking_window(organization, call_type):
    RateLimit.objects.filter(api_call_type=call_type).update(
        minute_limit=1, hour_limit=2, day_limit=100, month_limit=100
    )
    now = timezone.now()
    minute_call = APICallLog.objects.create(
        organization=organization,
        api_call_type=call_type,
        cost=0,
        status=APICallStatusChoices.SUCCESS.value,
        source="simulate",
    )
    hour_call = APICallLog.objects.create(
        organization=organization,
        api_call_type=call_type,
        cost=0,
        status=APICallStatusChoices.SUCCESS.value,
        source="simulate",
    )
    APICallLog.objects.filter(pk=minute_call.pk).update(
        created_at=now - timedelta(seconds=50)
    )
    APICallLog.objects.filter(pk=hour_call.pk).update(
        created_at=now - timedelta(minutes=2)
    )

    limited, config = check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    )

    assert limited is True
    assert config["window"] == "hour"
    assert config["limit"] == 2
    reset_at = datetime.fromisoformat(config["reset_at"]).astimezone(UTC)
    assert reset_at > now + timedelta(minutes=55)
    assert reset_at < now + timedelta(hours=1, seconds=1)


def test_reset_lookup_failure_preserves_denial_without_guessing(
    organization, call_type, monkeypatch
):
    RateLimit.objects.filter(api_call_type=call_type).update(
        minute_limit=1, hour_limit=100, day_limit=100, month_limit=100
    )
    _logged(organization, call_type, "simulate")
    original_exclude = APICallLog.all_objects.exclude

    class ResetLookupFails:
        def __init__(self, queryset):
            self.queryset = queryset

        def filter(self, **kwargs):
            self.queryset = self.queryset.filter(**kwargs)
            return self

        def count(self):
            return self.queryset.count()

        def order_by(self, *args):
            raise DatabaseError("reset timestamp unavailable")

    monkeypatch.setattr(
        APICallLog.all_objects,
        "exclude",
        lambda **kwargs: ResetLookupFails(original_exclude(**kwargs)),
    )

    limited, config = check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    )

    assert limited is True
    assert config["window"] == "minute"
    assert config["limit"] == 1
    assert "reset_at" not in config


def test_reset_metadata_accounts_for_calls_above_limit(organization, call_type):
    RateLimit.objects.filter(api_call_type=call_type).update(
        minute_limit=1, hour_limit=100, day_limit=100, month_limit=100
    )
    now = timezone.now()
    call_rows = [
        APICallLog.objects.create(
            organization=organization,
            api_call_type=call_type,
            cost=0,
            status=APICallStatusChoices.SUCCESS.value,
            source="simulate",
        )
        for _ in (50, 40, 30)
    ]
    for row, seconds_ago in zip(call_rows, (50, 40, 30), strict=True):
        APICallLog.objects.filter(pk=row.pk).update(
            created_at=now - timedelta(seconds=seconds_ago)
        )

    limited, config = check_if_api_call_is_rate_limited(
        organization, call_type.name, "simulate"
    )

    assert limited is True
    reset_at = datetime.fromisoformat(config["reset_at"]).astimezone(UTC)
    # The newest of the three calls must age out before a fourth call fits.
    assert reset_at > now + timedelta(seconds=29)
    assert reset_at < now + timedelta(seconds=32)
