"""AWS Marketplace sign-up treats addresses that differ only by case as one."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from accounts import aws_marketplace_utils as utils
from accounts.models.aws_marketplace import AWSMarketplaceCustomer
from accounts.models.organization import Organization
from accounts.models.user import User

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def test_existence_check_ignores_case():
    org = Organization.objects.create(name="Synthetic Existing Org")
    User.objects.create_user(
        email="person@corp.example",
        name="Synthetic",
        password="synthetic-password",
        organization=org,
    )

    with pytest.raises(ValueError, match="already exists"):
        utils.check_if_user_exists("Person@corp.example")


def test_signup_stores_lowercase_address():
    org = Organization.objects.create(name="Synthetic AWS Org")
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier="synthetic-aws-case",
        customer_aws_account_id="123456789012",
        product_code="test",
        organization=org,
    )

    with patch("tfc.temporal.drop_in.start_activity"):
        _customer, stored = utils.process_aws_signup(
            "  New.Person@corp.example ", "Synthetic", customer.customer_identifier
        )

    assert stored == "new.person@corp.example"
    assert User.objects.filter(email="new.person@corp.example").exists()
    assert not User.objects.filter(email="New.Person@corp.example").exists()
