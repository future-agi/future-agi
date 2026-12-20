import pytest
from django.core.management.base import CommandError

from ee.usage.management.cloud_only import cloud_only_error


@pytest.mark.unit
def test_cloud_only_error_message() -> None:
    error = cloud_only_error("analyze_billing_liability")

    assert isinstance(error, CommandError)
    assert str(error) == (
        "analyze_billing_liability is a cloud-only billing command and requires "
        "the ee.cloud package from Future AGI Cloud (ee-billing-v2 mounted at "
        "futureagi/ee/cloud), which is not installed in this build."
    )
