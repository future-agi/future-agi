import importlib
import sys

import pytest
from django.core.management.base import CommandError

from ee.usage.management.cloud_only import cloud_only_error


@pytest.mark.unit
def test_cloud_only_error_message() -> None:
    error = cloud_only_error("analyze_billing_liability")

    assert isinstance(error, CommandError)
    assert str(error) == (
        "analyze_billing_liability is a Cloud-only billing command and requires "
        "the ee.cloud package from Future AGI Cloud."
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "command_name",
    [
        "analyze_billing_liability",
        "backfill_payg_metered_subscriptions",
        "switch_stripe_collection_method",
    ],
)
def test_billing_command_without_cloud_package_raises_cloud_only_error(
    monkeypatch, command_name
) -> None:
    # A None entry makes the import raise ModuleNotFoundError for that module,
    # the same failure an install without ee.cloud gives.
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.stripe_service", None)
    module = importlib.import_module(f"ee.usage.management.commands.{command_name}")

    with pytest.raises(CommandError) as raised:
        module.Command().handle(org_id="", dry_run=True)

    assert str(raised.value) == str(cloud_only_error(command_name))
