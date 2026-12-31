"""Self-hosted deployments skip Cloud plan API rate limits; Cloud keeps them."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import override_settings

from ee.usage.deployment import DeploymentMode, _detect_mode
from ee.usage.models.usage import (
    APICallLog,
    APICallType,
    OrganizationSubscription,
    PlanChoices,
    Pricing,
    RateLimit,
)
from ee.usage.utils import usage_entries
from ee.usage.utils.usage_entries import (
    check_if_api_call_is_rate_limited,
    create_organization_subscription_if_not_exists,
    log_and_deduct_cost_for_api_request,
    log_api_call,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

CALL_TYPES = [
    APICallTypeChoices.DATASET_RUN_PROMPT.value,
    APICallTypeChoices.DATASET_EVALUATION.value,
    APICallTypeChoices.TURING_LARGE_EVALUATOR.value,
]
FREE_MINUTE_LIMIT = 50
CALLS_OVER_LIMIT = 60


@pytest.fixture(autouse=True)
def _clear_deployment_mode_cache():
    _detect_mode.cache_clear()
    try:
        yield
    finally:
        _detect_mode.cache_clear()


@pytest.fixture
def free_plan_limits_exceeded(organization):
    """Seed free-tier 50/min caps and 60 recent successful calls per type."""
    subscription = create_organization_subscription_if_not_exists(organization)
    OrganizationSubscription.objects.filter(pk=subscription.pk).update(
        plan=PlanChoices.FREE.value
    )
    for name in CALL_TYPES:
        call_type, _ = APICallType.objects.get_or_create(name=name)
        RateLimit.objects.update_or_create(
            api_call_type=call_type,
            subscription_tier=subscription.subscription_tier,
            organization=None,
            defaults={
                "minute_limit": FREE_MINUTE_LIMIT,
                "hour_limit": 300,
                "day_limit": 1000,
                "month_limit": 3000,
            },
        )
        APICallLog.objects.bulk_create(
            [
                APICallLog(
                    organization=organization,
                    api_call_type=call_type,
                    cost=0,
                    status=APICallStatusChoices.SUCCESS.value,
                    source="dataset",
                )
                for _ in range(CALLS_OVER_LIMIT)
            ]
        )
    return subscription


@pytest.mark.parametrize("call_type", CALL_TYPES)
@override_settings(CLOUD_DEPLOYMENT="", CLOUD_DEPLOYMENT_SECRET="", EE_LICENSE_KEY="")
def test_self_hosted_oss_skips_cloud_rate_limits_with_zero_queries(
    organization, free_plan_limits_exceeded, django_assert_num_queries, call_type
):
    _detect_mode.cache_clear()
    assert DeploymentMode.get_mode() == "oss"
    assert DeploymentMode.is_cloud() is False

    with django_assert_num_queries(0):
        result = check_if_api_call_is_rate_limited(organization, call_type, "dataset")

    assert result == (False, {})


@pytest.mark.parametrize("call_type", CALL_TYPES)
@override_settings(
    CLOUD_DEPLOYMENT="",
    CLOUD_DEPLOYMENT_SECRET="",
    EE_LICENSE_KEY="eyJhbGciOiJSUzI1NiJ9.test",
)
def test_self_hosted_ee_skips_cloud_rate_limits_with_zero_queries(
    organization, free_plan_limits_exceeded, django_assert_num_queries, call_type
):
    _detect_mode.cache_clear()
    assert DeploymentMode.get_mode() == "ee"
    assert DeploymentMode.is_cloud() is False

    with django_assert_num_queries(0):
        result = check_if_api_call_is_rate_limited(organization, call_type, "dataset")

    assert result == (False, {})


@override_settings(
    CLOUD_DEPLOYMENT="US",
    CLOUD_DEPLOYMENT_SECRET="wrong-secret",
    EE_LICENSE_KEY="",
)
def test_invalid_cloud_secret_falls_back_to_self_hosted_and_skips_limits(
    organization, free_plan_limits_exceeded
):
    _detect_mode.cache_clear()
    assert DeploymentMode.get_mode() == "oss"

    assert check_if_api_call_is_rate_limited(
        organization, APICallTypeChoices.DATASET_RUN_PROMPT.value, "dataset"
    ) == (False, {})


@pytest.mark.parametrize(
    ("ee_license_key", "expected_mode"),
    [("", "oss"), ("eyJhbGciOiJSUzI1NiJ9.test", "ee")],
)
@pytest.mark.parametrize(
    ("call_type", "config"),
    [
        (APICallTypeChoices.DATASET_RUN_PROMPT.value, {}),
        (APICallTypeChoices.DATASET_EVALUATION.value, {"is_futureagi_eval": False}),
    ],
)
def test_self_hosted_log_and_deduct_allows_run_prompt_and_code_eval_past_free_cap(
    organization,
    free_plan_limits_exceeded,
    ee_license_key,
    expected_mode,
    call_type,
    config,
):
    with (
        override_settings(
            CLOUD_DEPLOYMENT="",
            CLOUD_DEPLOYMENT_SECRET="",
            EE_LICENSE_KEY=ee_license_key,
        ),
        patch.object(usage_entries, "call_websocket") as notify,
    ):
        _detect_mode.cache_clear()
        assert DeploymentMode.get_mode() == expected_mode

        row = log_and_deduct_cost_for_api_request(
            organization=organization,
            api_call_type=call_type,
            config=dict(config),
            source="dataset",
        )

    assert row is not None
    assert row.status == APICallStatusChoices.PROCESSING.value
    notify.assert_not_called()


@override_settings(CLOUD_DEPLOYMENT="", CLOUD_DEPLOYMENT_SECRET="", EE_LICENSE_KEY="")
def test_self_hosted_log_api_call_allows_calls_past_free_cap(
    organization, free_plan_limits_exceeded
):
    _detect_mode.cache_clear()
    assert DeploymentMode.is_cloud() is False

    with patch.object(usage_entries, "call_websocket") as notify:
        row = log_api_call(
            APICallTypeChoices.DATASET_RUN_PROMPT.value,
            organization,
            source="dataset",
        )

    assert row is not None
    assert row.status == APICallStatusChoices.PROCESSING.value
    notify.assert_not_called()


@pytest.mark.parametrize("call_type", CALL_TYPES)
@override_settings(CLOUD_DEPLOYMENT="US", EE_LICENSE_KEY="")
def test_cloud_free_plan_still_enforces_exact_rate_limits(
    organization, free_plan_limits_exceeded, call_type
):
    with patch("ee.usage.deployment._validate_cloud_secret", return_value=True):
        _detect_mode.cache_clear()
        assert DeploymentMode.get_mode() == "cloud"
        assert DeploymentMode.is_cloud() is True

        limited, config = check_if_api_call_is_rate_limited(
            organization, call_type, "dataset"
        )

    assert limited is True
    assert config["window"] == "minute"
    assert config["limit"] == FREE_MINUTE_LIMIT
    assert isinstance(config.get("reset_at"), str)


@override_settings(CLOUD_DEPLOYMENT="US", EE_LICENSE_KEY="")
def test_cloud_log_and_deduct_still_rate_limits_and_notifies_past_free_cap(
    organization, free_plan_limits_exceeded
):
    with (
        patch("ee.usage.deployment._validate_cloud_secret", return_value=True),
        patch.object(usage_entries, "call_websocket") as notify,
    ):
        _detect_mode.cache_clear()
        assert DeploymentMode.is_cloud() is True

        row = log_and_deduct_cost_for_api_request(
            organization=organization,
            api_call_type=APICallTypeChoices.DATASET_RUN_PROMPT.value,
            config={},
            source="dataset",
        )

    assert row is not None
    assert row.status == APICallStatusChoices.RATE_LIMITED.value
    notify.assert_called_once()


@override_settings(CLOUD_DEPLOYMENT="US", EE_LICENSE_KEY="")
def test_cloud_enterprise_plan_still_bypasses_rate_limits(
    organization, free_plan_limits_exceeded
):
    OrganizationSubscription.objects.filter(pk=free_plan_limits_exceeded.pk).update(
        plan=PlanChoices.ENTERPRISE.value
    )
    with patch("ee.usage.deployment._validate_cloud_secret", return_value=True):
        _detect_mode.cache_clear()
        assert DeploymentMode.is_cloud() is True

        result = check_if_api_call_is_rate_limited(
            organization, APICallTypeChoices.DATASET_RUN_PROMPT.value, "dataset"
        )

    assert result == (False, {})


@pytest.mark.parametrize(
    ("ee_license_key", "expected_mode"),
    [("", "oss"), ("eyJhbGciOiJSUzI1NiJ9.test", "ee")],
)
def test_self_hosted_billable_call_without_subscription_creates_row_and_logs(
    organization, django_assert_num_queries, ee_license_key, expected_mode
):
    OrganizationSubscription.all_objects.filter(organization=organization).delete()
    assert not OrganizationSubscription.objects.filter(
        organization=organization
    ).exists()
    call_type, _ = APICallType.objects.get_or_create(
        name=APICallTypeChoices.PROMPT_BENCH.value
    )
    Pricing.objects.get_or_create(
        api_call_type=call_type,
        organization=None,
        defaults={"price_per_call": Decimal("0.000005")},
    )

    with override_settings(
        CLOUD_DEPLOYMENT="",
        CLOUD_DEPLOYMENT_SECRET="",
        EE_LICENSE_KEY=ee_license_key,
    ):
        _detect_mode.cache_clear()
        assert DeploymentMode.get_mode() == expected_mode
        assert DeploymentMode.is_cloud() is False

        with django_assert_num_queries(0):
            result = check_if_api_call_is_rate_limited(
                organization,
                APICallTypeChoices.PROMPT_BENCH.value,
                "generate_variables",
            )
        assert result == (False, {})
        assert not OrganizationSubscription.objects.filter(
            organization=organization
        ).exists()

        row = log_and_deduct_cost_for_api_request(
            organization=organization,
            api_call_type=APICallTypeChoices.PROMPT_BENCH.value,
            config={"input_tokens": 16, "variable_count": 2},
            source="generate_variables",
        )

    assert row is not None
    assert row.status == APICallStatusChoices.PROCESSING.value
    assert row.api_call_type_id == call_type.id
    assert OrganizationSubscription.objects.filter(organization=organization).exists()
    assert APICallLog.objects.filter(
        pk=row.pk,
        organization=organization,
        source="generate_variables",
        status=APICallStatusChoices.PROCESSING.value,
    ).exists()


@override_settings(CLOUD_DEPLOYMENT="", CLOUD_DEPLOYMENT_SECRET="", EE_LICENSE_KEY="")
def test_self_hosted_generate_variables_succeeds_without_subscription_row(
    auth_client, organization, monkeypatch
):
    _detect_mode.cache_clear()
    assert DeploymentMode.is_cloud() is False
    OrganizationSubscription.all_objects.filter(organization=organization).delete()
    assert not OrganizationSubscription.objects.filter(
        organization=organization
    ).exists()
    call_type, _ = APICallType.objects.get_or_create(
        name=APICallTypeChoices.PROMPT_BENCH.value
    )
    Pricing.objects.get_or_create(
        api_call_type=call_type,
        organization=None,
        defaults={"price_per_call": Decimal("0.000005")},
    )

    class _FakeSeries(list):
        def tolist(self):
            return list(self)

    class _FakeFrame:
        columns = ["customer", "tone"]

        def __getitem__(self, column):
            return _FakeSeries(
                {
                    "customer": ["Ada", "Grace"],
                    "tone": ["warm", "direct"],
                }[column]
            )

    class _FakeSyntheticDataAgent:
        def generate_and_validate(self, payload):
            return _FakeFrame()

    monkeypatch.setattr(
        "model_hub.views.prompt_template.SyntheticDataAgent", _FakeSyntheticDataAgent
    )

    response = auth_client.post(
        "/model-hub/prompt-templates/generate-variables/",
        {
            "prompt_name": "Greeting",
            "prompt_instructions": ["Greet the customer"],
            "variable_names": ["customer", "tone"],
            "variable_count": 2,
            "generation_type": "prompt",
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    assert response.json()["result"]["variables"] == {
        "customer": ["Ada", "Grace"],
        "tone": ["warm", "direct"],
    }
    assert OrganizationSubscription.objects.filter(organization=organization).exists()
    assert APICallLog.objects.filter(
        organization=organization,
        api_call_type=call_type,
        source="generate_variables",
        status=APICallStatusChoices.PROCESSING.value,
    ).exists()
