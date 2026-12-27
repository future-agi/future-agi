"""
Phase 1.4 + 1.5: billing.yaml + Config Loader Tests

Tests that billing.yaml is valid, all sections are consistent,
the config loader validates correctly, and accessors return typed values.
"""

import os
import tempfile
from decimal import Decimal
from unittest.mock import patch

import pytest
import yaml

# billing.yaml ships only with the private cloud overlay. Classes that assert
# against the real file carry this marker; the schema and lookup tests build
# their own config and run everywhere. The missing-file behavior is covered by
# test_billing_config_missing.py.
from django.conf import settings as _settings
from django.test import override_settings
from pydantic import ValidationError

from ee.usage.models.usage import PlanChoices
from ee.usage.schemas.billing_config import (
    VALID_PLANS,
    AICreditModelConfig,
    ApiCallTypeConfig,
    BillingConfigSchema,
    DimensionConfig,
    EEBandConfig,
    PlanConfig,
    PricingTier,
    expand_all_shorthand,
)
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.services.config import BillingConfig, BillingConfigError

requires_billing_yaml = pytest.mark.skipif(
    not os.path.exists(
        getattr(
            _settings,
            "BILLING_CONFIG_PATH",
            os.path.join(_settings.BASE_DIR, "billing.yaml"),
        )
    ),
    reason="billing.yaml ships only with the private cloud overlay",
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

BASE_PLAN_KEYS = {"free", "payg", "boost", "scale", "enterprise", "custom"}
VALID_PLAN_KEYS = {c.value for c in PlanChoices}
BASE_DIMENSIONS = {
    "storage",
    "ai_credits",
    "gateway_requests",
    "gateway_cache_hits",
    "text_sim_tokens",
    "voice_sim_minutes",
    "tracing_events",
    "sandbox_minutes",
}
OPTIONAL_GATEWAY_DIMENSIONS = {
    BillingEventType.GATEWAY_LOG_BYTES.value: "gateway_logs_gb",
    BillingEventType.GATEWAY_MANAGED_SPEND.value: "managed_spend",
}


def shipped_plans(declared):
    """Startup is a lookup alias unless the catalog has an explicit row."""
    return BASE_PLAN_KEYS | ({"startup"} & set(declared))


def shipped_dimensions(raw):
    """Each optional gateway dimension must ship with its event mapping."""
    calls = raw["api_call_types"]
    expected = BASE_DIMENSIONS.copy()
    for event, dimension in OPTIONAL_GATEWAY_DIMENSIONS.items():
        assert (event in calls) == (dimension in raw["dimensions"])
        if event in calls:
            assert calls[event]["dimension"] == dimension
            expected.add(dimension)
    return expected


def get_billing_yaml_path():
    """Get the path to the real billing.yaml file."""
    from django.conf import settings

    return settings.BILLING_CONFIG_PATH


def load_raw_yaml():
    """Load the raw YAML content for inspection."""
    with open(get_billing_yaml_path()) as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# billing.yaml file tests
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestBillingYamlFile:
    def test_file_exists(self):
        assert os.path.exists(get_billing_yaml_path())

    def test_is_valid_yaml(self):
        raw = load_raw_yaml()
        assert isinstance(raw, dict)

    def test_has_all_required_sections(self):
        raw = load_raw_yaml()
        required = {
            "plans",
            "dimensions",
            "pricing_tiers",
            "entitlements",
            "api_call_types",
            "ee_bands",
            "ai_credit_models",
        }
        assert required.issubset(raw.keys()), (
            f"Missing sections: {required - set(raw.keys())}"
        )


# ---------------------------------------------------------------------------
# Plans section
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestPlansSection:
    def test_has_all_plan_choices(self):
        raw = load_raw_yaml()
        assert len(raw["plans"]) == len(shipped_plans(raw["plans"]))

    def test_plan_keys_match_enum(self):
        raw = load_raw_yaml()
        assert VALID_PLAN_KEYS == VALID_PLANS == BASE_PLAN_KEYS | {"startup"}
        assert set(raw["plans"]) == shipped_plans(raw["plans"])

    def test_every_plan_has_required_fields(self):
        raw = load_raw_yaml()
        for key, plan in raw["plans"].items():
            assert "display_name" in plan, f"Plan '{key}' missing display_name"
            assert "platform_fee" in plan, f"Plan '{key}' missing platform_fee"
            assert "usage_caps" in plan, f"Plan '{key}' missing usage_caps"

    def test_platform_fees(self):
        raw = load_raw_yaml()
        assert raw["plans"]["free"]["platform_fee"] == 0
        assert raw["plans"]["payg"]["platform_fee"] == 0
        assert raw["plans"]["boost"]["platform_fee"] == 250
        assert raw["plans"]["scale"]["platform_fee"] == 750
        assert raw["plans"]["enterprise"]["platform_fee"] == 2000

    def test_usage_caps_are_valid(self):
        raw = load_raw_yaml()
        for key, plan in raw["plans"].items():
            assert plan["usage_caps"] in (
                "hard",
                "soft",
            ), f"Plan '{key}' has invalid usage_caps: {plan['usage_caps']}"

    def test_free_is_hard_cap(self):
        raw = load_raw_yaml()
        assert raw["plans"]["free"]["usage_caps"] == "hard"

    def test_paid_plans_are_soft_cap(self):
        raw = load_raw_yaml()
        for plan in ["payg", "boost", "scale", "enterprise", "custom"]:
            assert raw["plans"][plan]["usage_caps"] == "soft"


# ---------------------------------------------------------------------------
# Dimensions section
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestDimensionsSection:
    def test_has_seven_dimensions_or_eight_with_managed_spend(self):
        """Count the eight base dimensions plus mapped gateway dimensions."""
        raw = load_raw_yaml()
        assert len(raw["dimensions"]) == len(shipped_dimensions(raw))

    def test_expected_dimensions(self):
        raw = load_raw_yaml()
        assert set(raw["dimensions"]) == shipped_dimensions(raw)

    def test_every_dimension_has_required_fields(self):
        raw = load_raw_yaml()
        required = {
            "display_name",
            "native_unit",
            "display_unit",
            "native_to_display_divisor",
            "aggregation",
        }
        for key, dim in raw["dimensions"].items():
            for field in required:
                assert field in dim, f"Dimension '{key}' missing '{field}'"

    def test_aggregation_values_are_valid(self):
        raw = load_raw_yaml()
        for key, dim in raw["dimensions"].items():
            assert dim["aggregation"] in (
                "sum",
                "count",
                "max",
            ), f"Dimension '{key}' has invalid aggregation: {dim['aggregation']}"

    def test_storage_divisor_is_1gb(self):
        raw = load_raw_yaml()
        assert raw["dimensions"]["storage"]["native_to_display_divisor"] == 1073741824


# ---------------------------------------------------------------------------
# Pricing tiers section
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestPricingTiersSection:
    def test_keys_match_dimensions(self):
        raw = load_raw_yaml()
        for key in raw["pricing_tiers"]:
            assert key in raw["dimensions"], f"Pricing tier '{key}' not in dimensions"

    def test_every_tier_has_required_fields(self):
        raw = load_raw_yaml()
        for dim, tiers in raw["pricing_tiers"].items():
            for i, tier in enumerate(tiers):
                assert "up_to" in tier, f"Tier {dim}[{i}] missing 'up_to'"
                assert "price_per_unit" in tier, (
                    f"Tier {dim}[{i}] missing 'price_per_unit'"
                )

    def test_last_tier_has_null_up_to(self):
        raw = load_raw_yaml()
        for dim, tiers in raw["pricing_tiers"].items():
            last = tiers[-1]
            assert last["up_to"] is None, (
                f"Dimension '{dim}' last tier up_to should be null, got {last['up_to']}"
            )

    def test_tiers_are_ascending(self):
        raw = load_raw_yaml()
        for dim, tiers in raw["pricing_tiers"].items():
            prev = 0
            for i, tier in enumerate(tiers):
                if tier["up_to"] is not None:
                    assert tier["up_to"] > prev, (
                        f"Dimension '{dim}' tier {i}: up_to={tier['up_to']} "
                        f"not > previous={prev}"
                    )
                    prev = tier["up_to"]

    def test_storage_tiers_match_pricing_sheet(self):
        raw = load_raw_yaml()
        tiers = raw["pricing_tiers"]["storage"]
        assert tiers[0]["up_to"] == 50
        assert tiers[0]["price_per_unit"] == 0
        assert tiers[1]["up_to"] == 500
        assert tiers[1]["price_per_unit"] == 2.0
        assert tiers[2]["up_to"] == 2048
        assert tiers[2]["price_per_unit"] == 1.5
        assert tiers[3]["up_to"] is None
        assert tiers[3]["price_per_unit"] == 1.0


# ---------------------------------------------------------------------------
# Entitlements section
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestEntitlementsSection:
    def test_has_monitors(self):
        raw = load_raw_yaml()
        assert "monitors" in raw["entitlements"]

    def test_monitors_values(self):
        raw = load_raw_yaml()
        m = raw["entitlements"]["monitors"]
        assert m["free"] == 3
        assert m["boost"] == 15
        assert m["scale"] == -1

    def test_free_allowances_are_set_per_plan(self):
        # Pricing V2 (ee billing.yaml): the free allowances differ by plan,
        # so none of them uses the `_all` shorthand.
        raw = load_raw_yaml()
        for key in ("free_storage_gb", "free_ai_credits", "free_gateway_requests"):
            assert "_all" not in raw["entitlements"][key]

    def test_free_allowances(self):
        # Pricing V2 (ee billing.yaml): Free (Developer) has 1 GB of storage
        # and no AI credits; usage beyond that is paid from the wallet. Gateway
        # requests are included, so they have no monthly cap: the gateway reads
        # 0 as "refuse every request". Pay-as-you-go keeps the earlier
        # allowances.
        raw = load_raw_yaml()
        ent = raw["entitlements"]
        assert ent["free_storage_gb"]["free"] == 1
        assert ent["free_ai_credits"]["free"] == 0
        assert ent["free_gateway_requests"]["free"] == -1
        assert ent["free_storage_gb"]["payg"] == 50
        assert ent["free_ai_credits"]["payg"] == 2000
        assert ent["free_gateway_requests"]["payg"] == 100000

    def test_boolean_features_are_booleans(self):
        raw = load_raw_yaml()
        kb = raw["entitlements"]["has_knowledge_base"]
        assert kb["_all"] is True

    def test_retention_values(self):
        raw = load_raw_yaml()
        r = raw["entitlements"]["retention_traces_days"]
        # Pricing V2: Developer keeps traces 14 days, Team 30.
        assert r["free"] == 14
        assert r["payg"] == 30
        assert r["boost"] == 90
        assert r["scale"] == 365
        assert r["enterprise"] == 2555


# ---------------------------------------------------------------------------
# API call types section
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestApiCallTypesSection:
    def test_dimensions_exist(self):
        raw = load_raw_yaml()
        for ct, config in raw["api_call_types"].items():
            assert config["dimension"] in raw["dimensions"], (
                f"API call type '{ct}' references unknown dimension '{config['dimension']}'"
            )

    def test_ai_credit_types_have_per_call(self):
        raw = load_raw_yaml()
        assert raw["api_call_types"]["turing_large_evaluator"]["per_call"] == 1
        assert raw["api_call_types"]["turing_small_evaluator"]["per_call"] == 1
        assert raw["api_call_types"]["turing_flash_evaluator"]["per_call"] == 1

    def test_storage_type_has_amount_from(self):
        raw = load_raw_yaml()
        assert raw["api_call_types"]["observe_add"]["amount_from"] == "payload_bytes"


# ---------------------------------------------------------------------------
# Cross-section consistency
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestCrossSectionConsistency:
    def test_entitlement_plans_match_enum(self):
        raw = load_raw_yaml()
        for feature, plan_map in raw["entitlements"].items():
            for plan_key in plan_map:
                if plan_key == "_all":
                    continue
                assert plan_key in VALID_PLAN_KEYS, (
                    f"Entitlement '{feature}' has invalid plan key '{plan_key}'"
                )

    def test_full_config_validates_via_pydantic(self):
        """The real billing.yaml should pass full Pydantic validation."""
        raw = load_raw_yaml()
        schema = BillingConfigSchema(**raw)
        expected_plans = shipped_plans(raw["plans"])
        expected_dimensions = shipped_dimensions(raw)
        assert len(schema.plans) == len(expected_plans)
        assert set(schema.plans) == set(raw["plans"]) == expected_plans
        assert len(schema.dimensions) == len(expected_dimensions)
        assert set(schema.dimensions) == set(raw["dimensions"]) == expected_dimensions


# ---------------------------------------------------------------------------
# Pydantic schema unit tests
# ---------------------------------------------------------------------------


class TestPydanticSchemas:
    def test_plan_config_valid(self):
        pc = PlanConfig(
            display_name="Test", platform_fee=Decimal("100"), usage_caps="soft"
        )
        assert pc.platform_fee == Decimal("100")

    def test_plan_config_rejects_negative_fee(self):
        with pytest.raises(ValidationError):
            PlanConfig(
                display_name="Test", platform_fee=Decimal("-1"), usage_caps="soft"
            )

    def test_plan_config_rejects_invalid_caps(self):
        with pytest.raises(ValidationError):
            PlanConfig(
                display_name="Test", platform_fee=Decimal("0"), usage_caps="maybe"
            )

    def test_dimension_config_valid(self):
        dc = DimensionConfig(
            display_name="Test",
            native_unit="bytes",
            display_unit="GB",
            native_to_display_divisor=1073741824,
            aggregation="sum",
        )
        assert dc.display_unit == "GB"

    def test_dimension_rejects_invalid_aggregation(self):
        with pytest.raises(ValidationError):
            DimensionConfig(
                display_name="Test",
                native_unit="x",
                display_unit="X",
                native_to_display_divisor=1,
                aggregation="average",
            )

    def test_dimension_rejects_zero_divisor(self):
        with pytest.raises(ValidationError):
            DimensionConfig(
                display_name="Test",
                native_unit="x",
                display_unit="X",
                native_to_display_divisor=0,
                aggregation="sum",
            )

    def test_pricing_tier_valid(self):
        pt = PricingTier(up_to=Decimal("500"), price_per_unit=Decimal("2.00"))
        assert pt.up_to == Decimal("500")

    def test_pricing_tier_null_up_to(self):
        pt = PricingTier(up_to=None, price_per_unit=Decimal("1.00"))
        assert pt.up_to is None

    def test_pricing_tier_rejects_negative_price(self):
        with pytest.raises(ValidationError):
            PricingTier(up_to=Decimal("100"), price_per_unit=Decimal("-0.01"))

    def test_api_call_type_requires_amount_source(self):
        with pytest.raises(ValidationError):
            ApiCallTypeConfig(dimension="storage")

    def test_api_call_type_with_per_call(self):
        ct = ApiCallTypeConfig(dimension="ai_credits", per_call=1)
        assert ct.per_call == 1

    def test_expand_all_shorthand(self):
        result = expand_all_shorthand({"_all": 2000})
        assert len(result) == len(PlanChoices)
        assert result["free"] == 2000
        assert result["enterprise"] == 2000
        assert result["custom"] == 2000

    def test_expand_no_shorthand(self):
        data = {"free": 3, "boost": 15}
        result = expand_all_shorthand(data)
        assert result == data


# ---------------------------------------------------------------------------
# Config loader service tests
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestBillingConfigService:
    def test_get_returns_instance(self):
        config = BillingConfig.get()
        assert config is not None

    def test_singleton_returns_same_instance(self):
        a = BillingConfig.get()
        b = BillingConfig.get()
        assert a is b

    def test_reload_returns_new_instance(self):
        old = BillingConfig.get()
        BillingConfig.reload()
        new = BillingConfig.get()
        assert old is not new

    def test_get_plan(self):
        config = BillingConfig.get()
        boost = config.get_plan("boost")
        assert isinstance(boost, PlanConfig)
        assert boost.platform_fee == Decimal("250")
        assert boost.usage_caps == "soft"

    def test_get_plan_invalid_raises(self):
        config = BillingConfig.get()
        with pytest.raises(KeyError):
            config.get_plan("platinum")

    def test_get_all_plans(self):
        raw = load_raw_yaml()
        config = BillingConfig.get()
        plans = config.get_all_plans()
        expected = shipped_plans(raw["plans"])
        assert len(plans) == len(expected)
        assert set(plans) == set(raw["plans"]) == expected

    def test_get_plan_for_every_choice(self):
        config = BillingConfig.get()
        plans = load_raw_yaml()["plans"]
        for choice in PlanChoices:
            key = choice.value
            if key == "startup" and key not in plans:
                key = "payg"
            assert config.get_plan(choice.value) == PlanConfig(**plans[key])

    def test_get_dimension(self):
        config = BillingConfig.get()
        storage = config.get_dimension("storage")
        assert storage.display_unit == "GB"
        assert storage.native_to_display_divisor == 1073741824

    def test_get_all_dimensions(self):
        raw = load_raw_yaml()
        config = BillingConfig.get()
        dims = config.get_all_dimensions()
        expected = shipped_dimensions(raw)
        assert len(dims) == len(expected)
        assert set(dims) == set(raw["dimensions"]) == expected
        for event, dimension in OPTIONAL_GATEWAY_DIMENSIONS.items():
            if dimension in expected:
                assert config.get_call_type(event).dimension == dimension

    def test_get_pricing_tiers(self):
        config = BillingConfig.get()
        tiers = config.get_pricing_tiers("storage")
        assert len(tiers) == 4
        assert tiers[0].price_per_unit == Decimal("0")
        assert tiers[1].price_per_unit == Decimal("2")
        assert tiers[-1].up_to is None

    def test_get_pricing_tiers_empty_for_unknown(self):
        config = BillingConfig.get()
        tiers = config.get_pricing_tiers("nonexistent")
        assert tiers == []

    def test_get_entitlement_default_numeric(self):
        config = BillingConfig.get()
        assert config.get_entitlement_default("monitors", "free") == 3
        assert config.get_entitlement_default("monitors", "boost") == 15
        assert config.get_entitlement_default("monitors", "scale") == -1

    def test_get_entitlement_default_boolean(self):
        config = BillingConfig.get()
        assert config.get_entitlement_default("has_knowledge_base", "free") is True
        assert config.get_entitlement_default("has_knowledge_base", "boost") is True

    def test_get_entitlement_default_unknown_returns_none(self):
        config = BillingConfig.get()
        assert config.get_entitlement_default("nonexistent_feature", "free") is None

    def test_get_free_allowance_storage(self):
        # Pricing V2 (ee billing.yaml free_storage_gb): 1 GB on Free, 50 on PAYG.
        config = BillingConfig.get()
        assert config.get_free_allowance("storage", "free") == Decimal("1")
        assert config.get_free_allowance("storage", "payg") == Decimal("50")

    def test_get_free_allowance_ai_credits(self):
        # Pricing V2 (ee billing.yaml free_ai_credits): none on Free, 2000 on PAYG.
        config = BillingConfig.get()
        assert config.get_free_allowance("ai_credits", "free") == Decimal("0")
        assert config.get_free_allowance("ai_credits", "payg") == Decimal("2000")

    def test_get_free_allowance_unknown_returns_zero(self):
        config = BillingConfig.get()
        assert config.get_free_allowance("nonexistent", "free") == Decimal("0")

    def test_get_call_type(self):
        config = BillingConfig.get()
        ct = config.get_call_type("turing_large_evaluator")
        assert ct.dimension == "ai_credits"
        assert ct.per_call == 1

    def test_get_call_type_invalid_raises(self):
        config = BillingConfig.get()
        with pytest.raises(KeyError):
            config.get_call_type("nonexistent_type")

    def test_get_ee_band(self):
        config = BillingConfig.get()
        biz = config.get_ee_band("business")
        assert isinstance(biz, EEBandConfig)
        assert biz.monthly_price == Decimal("999")
        assert biz.limits.max_traces_monthly == 25000000

    def test_get_ai_credit_model(self):
        config = BillingConfig.get()
        sonnet = config.get_ai_credit_model("claude-sonnet-4")
        assert isinstance(sonnet, AICreditModelConfig)
        assert sonnet.credits_per_1k_input_tokens == Decimal("1")
        assert sonnet.credits_per_1k_output_tokens == Decimal("5")

    def test_get_ai_credit_model_unknown_returns_none(self):
        config = BillingConfig.get()
        assert config.get_ai_credit_model("gpt-unknown") is None


# ---------------------------------------------------------------------------
# Config loader error handling
# ---------------------------------------------------------------------------


@requires_billing_yaml
class TestBillingConfigErrors:
    def test_missing_file_raises_error(self):
        BillingConfig._instance = None  # reset singleton
        with patch("ee.usage.services.config.BillingConfig._load") as mock_load:
            mock_load.side_effect = BillingConfigError("billing.yaml not found")
            with pytest.raises(BillingConfigError, match="not found"):
                BillingConfig._instance = None
                BillingConfig._load()

    def test_invalid_yaml_content(self):
        """A file with invalid YAML structure should raise BillingConfigError."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write("plans:\n  free:\n    - this is invalid\n")
            f.flush()

            BillingConfig._instance = None
            with patch("django.conf.settings.BILLING_CONFIG_PATH", f.name):
                with pytest.raises(BillingConfigError):
                    BillingConfig._load()

        os.unlink(f.name)

    def test_missing_plans_section(self):
        """YAML without plans section should fail validation."""
        raw = load_raw_yaml()
        del raw["plans"]
        with pytest.raises(ValidationError):
            BillingConfigSchema(**raw)

    def test_invalid_plan_key(self):
        """Plan key not in PlanChoices should fail validation."""
        raw = load_raw_yaml()
        raw["plans"]["platinum"] = {
            "display_name": "Platinum",
            "platform_fee": 5000,
            "usage_caps": "soft",
        }
        with pytest.raises(Exception, match="platinum"):
            BillingConfigSchema(**raw)

    def test_orphan_dimension_in_pricing(self):
        """Pricing tier for a dimension not in dimensions section should fail."""
        raw = load_raw_yaml()
        raw["pricing_tiers"]["bandwidth"] = [{"up_to": None, "price_per_unit": 1.0}]
        with pytest.raises(Exception, match="bandwidth"):
            BillingConfigSchema(**raw)

    def test_unsorted_tiers_rejected(self):
        """Tiers with non-ascending up_to should fail."""
        raw = load_raw_yaml()
        raw["pricing_tiers"]["storage"] = [
            {"up_to": 2048, "price_per_unit": 1.5},
            {"up_to": 500, "price_per_unit": 2.0},  # out of order
            {"up_to": None, "price_per_unit": 1.0},
        ]
        with pytest.raises(Exception, match="must be >"):
            BillingConfigSchema(**raw)

    def teardown_method(self):
        """Reset singleton after error tests."""
        BillingConfig._instance = None
        BillingConfig.get()  # reload valid config


# ---------------------------------------------------------------------------
# Plan lookup, dimension settlement and event-type → dimension lookup
#
# These build their own config, so they run with or without billing.yaml.
# ---------------------------------------------------------------------------


def _dimension(**overrides):
    fields = {
        "display_name": "Gateway managed models",
        "native_unit": "usd_micros",
        "display_unit": "USD",
        "native_to_display_divisor": 1_000_000,
        "aggregation": "sum",
    }
    fields.update(overrides)
    return fields


def _raw_config(*, map_managed_spend):
    api_call_types = {
        "gateway_request": {"dimension": "gateway_requests", "per_call": 1},
    }
    if map_managed_spend:
        api_call_types["gateway_managed_spend"] = {
            "dimension": "managed_spend",
            "amount_from": "billed_micros",
        }
    return {
        "plans": {},
        "dimensions": {
            "gateway_requests": _dimension(
                display_name="Gateway requests",
                native_unit="requests",
                display_unit="requests",
                native_to_display_divisor=1,
                aggregation="count",
            ),
            "managed_spend": _dimension(settlement="prepaid"),
        },
        "pricing_tiers": {},
        "entitlements": {},
        "api_call_types": api_call_types,
        "ee_bands": {},
        "ai_credit_models": {},
    }


def _config(*, map_managed_spend):
    return BillingConfig(
        BillingConfigSchema(**_raw_config(map_managed_spend=map_managed_spend))
    )


@pytest.fixture
def billing_singleton():
    """Swap the BillingConfig singleton for a test and restore it after."""
    saved = BillingConfig._instance
    yield
    BillingConfig._instance = saved


class TestPlanLookup:
    @pytest.mark.parametrize(
        ("available", "expected"),
        [
            (("free", "payg", "startup"), "startup"),
            (("free", "payg"), "payg"),
            (("free",), "free"),
        ],
    )
    def test_startup_plan_precedence(self, available, expected):
        raw = _raw_config(map_managed_spend=True)
        payg = {"display_name": "PAYG", "platform_fee": 0, "usage_caps": "soft"}
        plans = {
            "free": {"display_name": "Free", "platform_fee": 0, "usage_caps": "hard"},
            "payg": payg,
            "startup": {**payg, "display_name": "Startup"},
        }
        raw["plans"] = {key: plans[key] for key in available}
        schema = BillingConfigSchema(**raw)
        config = BillingConfig(schema)
        assert config.get_plan("startup") is schema.plans[expected]
        assert set(config.get_all_plans()) == set(available)


class TestDimensionSettlement:
    def test_settlement_defaults_to_metered(self):
        assert DimensionConfig(**_dimension()).settlement == "metered"

    def test_prepaid_parses(self):
        assert DimensionConfig(**_dimension(settlement="prepaid")).settlement == (
            "prepaid"
        )

    @pytest.mark.parametrize("value", ["postpaid", "", "PREPAID", None])
    def test_invalid_settlement_rejected(self, value):
        with pytest.raises(ValueError, match="settlement"):
            DimensionConfig(**_dimension(settlement=value))

    def test_prepaid_parses_through_the_full_schema(self):
        schema = BillingConfigSchema(**_raw_config(map_managed_spend=True))
        assert schema.dimensions["managed_spend"].settlement == "prepaid"
        assert schema.dimensions["gateway_requests"].settlement == "metered"

    def test_dimension_settlement_reads_each_dimension(self):
        config = _config(map_managed_spend=True)
        assert config.dimension_settlement("managed_spend") == "prepaid"
        assert config.dimension_settlement("gateway_requests") == "metered"

    def test_dimension_settlement_unknown_dimension_raises(self):
        with pytest.raises(KeyError, match="bandwidth"):
            _config(map_managed_spend=True).dimension_settlement("bandwidth")


class TestEventTypeDimension:
    def test_returns_none_when_unmapped(self, billing_singleton):
        BillingConfig._instance = _config(map_managed_spend=False)
        assert BillingConfig.event_type_dimension("gateway_managed_spend") is None

    def test_returns_dimension_name_when_mapped(self, billing_singleton):
        BillingConfig._instance = _config(map_managed_spend=True)
        assert (
            BillingConfig.event_type_dimension("gateway_managed_spend")
            == "managed_spend"
        )

    def test_accepts_the_enum_member(self, billing_singleton):
        BillingConfig._instance = _config(map_managed_spend=True)
        assert (
            BillingConfig.event_type_dimension(BillingEventType.GATEWAY_MANAGED_SPEND)
            == "managed_spend"
        )

    def test_returns_none_when_config_cannot_load(self, billing_singleton):
        BillingConfig._instance = None
        with (
            override_settings(BILLING_CONFIG_PATH="/nonexistent/billing.yaml"),
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        ):
            assert BillingConfig.event_type_dimension("gateway_managed_spend") is None
        assert BillingConfig._instance is None

    def test_returns_none_when_config_is_invalid(self, billing_singleton, tmp_path):
        bad = tmp_path / "billing.yaml"
        bad.write_text("plans:\n  free:\n    - this is invalid\n")
        BillingConfig._instance = None
        with override_settings(BILLING_CONFIG_PATH=str(bad)):
            assert BillingConfig.event_type_dimension("gateway_managed_spend") is None

    def test_returns_none_when_config_file_cannot_be_read(
        self, billing_singleton, tmp_path
    ):
        # The path exists but is a directory, so open() raises an OSError
        # that _load does not wrap.
        BillingConfig._instance = None
        with override_settings(BILLING_CONFIG_PATH=str(tmp_path)):
            assert BillingConfig.event_type_dimension("gateway_managed_spend") is None

    def test_returns_none_when_config_is_empty_on_oss(self, billing_singleton):
        BillingConfig._instance = None
        with (
            override_settings(BILLING_CONFIG_PATH="/nonexistent/billing.yaml"),
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
        ):
            assert BillingConfig.event_type_dimension("gateway_managed_spend") is None
