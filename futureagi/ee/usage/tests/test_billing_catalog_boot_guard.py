"""Verify UsageConfig.ready() enforces the billing catalog confirmation boot guard."""

from unittest.mock import patch

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from ee.usage.services import rating


def test_usage_app_ready_runs_unconfirmed_catalog_flag_check():
    with patch.object(rating, "check_unconfirmed_flag") as check:
        apps.get_app_config("usage").ready()

    check.assert_called_once_with()


@override_settings(BILLING_CATALOG_ALLOW_UNCONFIRMED=True, ENV_TYPE="production")
def test_usage_app_ready_refuses_unconfirmed_catalog_flag_in_production():
    with pytest.raises(ImproperlyConfigured, match="BILLING_CATALOG_ALLOW_UNCONFIRMED"):
        apps.get_app_config("usage").ready()


@override_settings(BILLING_CATALOG_ALLOW_UNCONFIRMED=False, ENV_TYPE="production")
def test_usage_app_ready_allows_boot_when_flag_is_off():
    apps.get_app_config("usage").ready()
