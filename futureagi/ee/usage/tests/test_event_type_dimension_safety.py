"""`BillingConfig.event_type_dimension` never raises, and managed spend is prepaid.

The managed-credit settlement drain asks which dimension a
`gateway_managed_spend` event maps to before it emits one, so any failure to
load billing.yaml must answer None (hold the event back) instead of raising on
the money path. Managed spend is paid from prepaid credits, so the dimension
it maps to must be a `settlement: prepaid` one, or usage would bill it twice.
"""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
import structlog
from django.test import override_settings
from structlog.testing import capture_logs

from ee.usage.schemas.billing_config import BillingConfigSchema
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.services import config as config_module
from ee.usage.services.config import BillingConfig

MANAGED_SPEND = BillingEventType.GATEWAY_MANAGED_SPEND.value


@pytest.fixture
def billing_singleton():
    """Swap the BillingConfig singleton for a test and restore it after."""
    saved = BillingConfig._instance
    BillingConfig._instance = None
    yield
    BillingConfig._instance = saved


def _managed_spend_config():
    """The mapping E2 ships in billing.yaml: managed spend is a prepaid dimension."""
    return BillingConfig(
        BillingConfigSchema(
            plans={},
            dimensions={
                "managed_spend": {
                    "display_name": "Gateway managed models",
                    "native_unit": "usd_micros",
                    "display_unit": "USD",
                    "native_to_display_divisor": 1_000_000,
                    "aggregation": "sum",
                    "settlement": "prepaid",
                }
            },
            pricing_tiers={},
            entitlements={},
            api_call_types={
                MANAGED_SPEND: {
                    "dimension": "managed_spend",
                    "amount_from": "billed_micros",
                }
            },
            ee_bands={},
            ai_credit_models={},
        )
    )


def _decode_error():
    return UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


@contextmanager
def _structlog_config(**overrides):
    saved = structlog.get_config() if structlog.is_configured() else None
    if saved is not None:
        saved = {**saved, "processors": list(saved["processors"])}
    try:
        structlog.configure(**overrides)
        yield
    finally:
        if saved is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**saved)
        structlog.contextvars.clear_contextvars()


@contextmanager
def _capture_config_logs():
    with _structlog_config(
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    ):
        fresh = structlog.get_logger(config_module.__name__)
        with capture_logs() as logs, patch.object(config_module, "logger", fresh):
            yield logs


class TestEventTypeDimensionNeverRaises:
    @pytest.mark.parametrize(
        "error",
        [
            _decode_error(),
            RecursionError("maximum recursion depth exceeded"),
            ValueError("boom"),
        ],
        ids=["unicode_decode_error", "recursion_error", "generic_error"],
    )
    def test_event_type_dimension_returns_none_on_any_exception(
        self, billing_singleton, error
    ):
        with (
            patch.object(BillingConfig, "_load", side_effect=error),
            _capture_config_logs() as logs,
        ):
            assert BillingConfig.event_type_dimension(MANAGED_SPEND) is None

        assert [log["event"] for log in logs] == [
            "billing_config_unavailable_for_event_type"
        ]
        assert logs[0]["event_type"] == MANAGED_SPEND
        assert BillingConfig._instance is None

    def test_cached_config_logger_still_captured(self, billing_singleton, monkeypatch):
        with _structlog_config(cache_logger_on_first_use=True):
            cached = structlog.get_logger(config_module.__name__)
            cached.warning("primed_cached_logger")
            structlog.configure(processors=[*structlog.get_config()["processors"]])
            monkeypatch.setattr(config_module, "logger", cached)
            with capture_logs() as bypassed:
                cached.warning("bypassed_event")
            assert bypassed == []
            self.test_event_type_dimension_returns_none_on_any_exception(
                billing_singleton, ValueError("boom")
            )

    def test_a_billing_yaml_that_is_not_utf8_returns_none(
        self, billing_singleton, tmp_path
    ):
        # Reading the file raises UnicodeDecodeError, which YAML does not wrap.
        bad = tmp_path / "billing.yaml"
        bad.write_bytes(b"plans:\n  free: \xff\xfe\n")

        with override_settings(BILLING_CONFIG_PATH=str(bad)):
            assert BillingConfig.event_type_dimension(MANAGED_SPEND) is None


class TestManagedSpendIsPrepaid:
    def test_gateway_managed_spend_maps_to_prepaid_dimension(
        self, billing_singleton, capsys
    ):
        loaded = BillingConfig.event_type_dimension(MANAGED_SPEND)

        if loaded is None:
            # The loaded billing.yaml (or the empty OSS default) has no mapping
            # yet: E2 adds the managed_spend dimension in W2. Pin the rule on
            # the config it ships until then, and say so in the run's output
            # (pytest.ini disables the warnings plugin, so this prints).
            with capsys.disabled():
                print(
                    f"\nNOTE: {MANAGED_SPEND} is not mapped in the loaded billing "
                    "config; asserting the prepaid rule on a fixture config instead."
                )
            config = _managed_spend_config()
            BillingConfig._instance = config
            dimension = BillingConfig.event_type_dimension(MANAGED_SPEND)
        else:
            config, dimension = BillingConfig.get(), loaded

        assert dimension is not None
        assert config.dimension_settlement(dimension) == "prepaid"
