"""Platform feature budgets: which windows a request draws on and what a refusal says."""

import uuid
from types import SimpleNamespace

from django.test import override_settings

from model_hub.throttles import (
    ORGANIZATION,
    USER,
    PlatformFeatureThrottled,
    QuickTestThrottle,
    SmartFilterThrottle,
)


def _request(user_id, organization_id):
    user = SimpleNamespace(pk=user_id, is_authenticated=True)
    organization = SimpleNamespace(pk=organization_id) if organization_id else None
    return SimpleNamespace(user=user, organization=organization)


def test_feature_budgets_are_per_organization_and_per_user_within_it():
    user_id, organization_id = uuid.uuid4(), uuid.uuid4()
    throttle = SmartFilterThrottle()
    with override_settings(
        SMART_FILTER_ORG_THROTTLE_RATE="5/min",
        SMART_FILTER_USER_THROTTLE_RATE="2/min",
    ):
        windows = throttle.windows(_request(user_id, organization_id), view=None)
    assert throttle.budgets == [ORGANIZATION, USER]
    assert [(w.limit, w.seconds) for w in windows] == [(5, 60), (2, 60)]
    assert str(organization_id) in windows[0].key
    assert str(user_id) in windows[1].key
    other = SmartFilterThrottle().windows(_request(user_id, uuid.uuid4()), None)
    assert {w.key for w in windows}.isdisjoint({w.key for w in other})


def test_an_anonymous_caller_draws_on_no_budget():
    anonymous = SimpleNamespace(
        user=SimpleNamespace(pk=None, is_authenticated=False), organization=None
    )
    assert SmartFilterThrottle().windows(anonymous, None) is None


def test_a_refusal_names_the_budget_that_ran_out_and_the_wait():
    throttle = SmartFilterThrottle()
    throttle.windows(_request(uuid.uuid4(), uuid.uuid4()), None)
    assert throttle.refusal(3.0) is None
    throttle.refused_by = 1
    refusal = throttle.refusal(1.2)
    assert isinstance(refusal, PlatformFeatureThrottled)
    assert refusal.status_code == 429
    assert refusal.wait == 2
    assert "2 seconds" in str(refusal.detail)


def test_quick_test_budgets_are_per_user_and_per_dataset():
    user_id, dataset_id = uuid.uuid4(), uuid.uuid4()
    throttle = QuickTestThrottle()
    view = SimpleNamespace(kwargs={"dataset_id": dataset_id})
    with override_settings(
        QUICK_TEST_USER_THROTTLE_RATE="3/hour",
        QUICK_TEST_DATASET_THROTTLE_RATE="4/hour",
    ):
        windows = throttle.windows(_request(user_id, None), view)
    assert throttle.budgets == [USER, QuickTestThrottle.DATASET]
    assert [(w.limit, w.seconds) for w in windows] == [(3, 3600), (4, 3600)]
    assert str(dataset_id) in windows[1].key
    throttle.refused_by = 1
    refusal = throttle.refusal(1)
    assert str(refusal.detail) == (
        "This dataset has tried too many rows. Try again in 1 second."
    )
