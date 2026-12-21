"""AWS Marketplace sign-up email validation, status preservation, and serialization."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import connections
from rest_framework.test import APIClient

from accounts import aws_marketplace_utils as utils
from accounts.models.aws_marketplace import AWSMarketplaceCustomer, SubscriptionStatus
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.aws_marketplace import AWSMarketplaceService

SIGNUP_PATH = "/accounts/aws-marketplace/signup/"


@pytest.mark.django_db
def test_process_aws_onboarding_rejects_disposable_email():
    org = Organization.objects.create(name="AWS Disposable Test Org")
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier="aws-disposable-onboard",
        customer_aws_account_id="123456789012",
        product_code="prod-test",
        organization=org,
    )
    token = utils.create_onboarding_token(
        customer, customer.customer_identifier, customer.product_code
    )

    with (
        patch.object(utils, "_fetch_entitlements") as mock_entitlements,
        pytest.raises(
            utils.AWSMarketplaceUserError,
            match="Disposable email addresses are not accepted",
        ),
    ):
        utils.process_aws_onboarding(token, "  Tester@Mailinator.COM ", "Test User")

    mock_entitlements.assert_not_called()
    assert not User.objects.filter(email="tester@mailinator.com").exists()


@pytest.mark.django_db
def test_process_aws_signup_rejects_disposable_email():
    org = Organization.objects.create(name="AWS Direct Disposable Org")
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier="aws-disposable-direct",
        customer_aws_account_id="123456789012",
        product_code="prod-test",
        organization=org,
    )

    with pytest.raises(
        utils.AWSMarketplaceUserError,
        match="Disposable email addresses are not accepted",
    ):
        utils.process_aws_signup(
            "temp@mailinator.com", "Temp User", customer.customer_identifier
        )

    assert not User.objects.filter(email="temp@mailinator.com").exists()


@pytest.mark.django_db
def test_signup_endpoint_returns_400_for_disposable_email():
    org = Organization.objects.create(name="AWS Endpoint Disposable Org")
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier="aws-disposable-view",
        customer_aws_account_id="123456789012",
        product_code="prod-test",
        organization=org,
    )
    token = utils.create_onboarding_token(
        customer, customer.customer_identifier, customer.product_code
    )

    client = APIClient()
    response = client.post(
        SIGNUP_PATH,
        data={
            "onboarding_token": token,
            "email": "temp@mailinator.com",
            "full_name": "Temp User",
        },
        format="json",
    )

    assert response.status_code == 400
    assert "Disposable email addresses are not accepted" in str(response.data)
    assert not User.objects.filter(email="temp@mailinator.com").exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "initial_status",
    [
        SubscriptionStatus.SUBSCRIBE_SUCCESS,
        SubscriptionStatus.UNSUBSCRIBE_SUCCESS,
    ],
)
def test_onboard_aws_customer_preserves_existing_subscription_status(initial_status):
    org = Organization.objects.create(name="AWS Existing Status Org")
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier=f"aws-status-{initial_status}",
        customer_aws_account_id="123456789012",
        product_code="prod-test",
        organization=org,
        subscription_status=initial_status,
    )

    token, has_user = utils.onboard_aws_customer(
        customer.customer_identifier,
        "123456789012",
        "prod-test",
        "prod-id",
        "agree-id",
    )

    customer.refresh_from_db()
    assert token
    assert has_user is False
    assert customer.subscription_status == initial_status


@pytest.mark.django_db(transaction=True)
def test_onboard_aws_customer_serializes_concurrent_organization_creation():
    customer_id = "aws-concurrent-org-create"
    account_id = "555566667777"
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier=customer_id,
        customer_aws_account_id=account_id,
        product_code="prod-test",
    )
    AWSMarketplaceCustomer.objects.filter(pk=customer.pk).update(organization=None)

    barrier = threading.Barrier(2)
    results: list[tuple[str, bool]] = []
    errors: list[Exception] = []
    orig_get_or_create = utils.get_or_create_aws_customer

    def _synced_get_or_create(*args, **kwargs):
        row = orig_get_or_create(*args, **kwargs)
        barrier.wait(timeout=5)
        return row

    def _worker():
        try:
            res = utils.onboard_aws_customer(
                customer_id, account_id, "prod-test", "prod-id", "agree-id"
            )
            results.append(res)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connections.close_all()

    with patch.object(
        utils, "get_or_create_aws_customer", side_effect=_synced_get_or_create
    ):
        threads = [threading.Thread(target=_worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)

    assert not errors
    assert len(results) == 2
    assert Organization.objects.filter(name=f"AWS Account {account_id}").count() == 1
    customer.refresh_from_db()
    assert customer.organization_id is not None


@pytest.mark.django_db(transaction=True)
def test_process_aws_onboarding_serializes_concurrent_initial_owner_creation():
    org = Organization.objects.create(name="AWS Concurrent Owner Org")
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier="aws-concurrent-owner",
        customer_aws_account_id="999988887777",
        product_code="prod-test",
        organization=org,
    )
    token = utils.create_onboarding_token(
        customer, customer.customer_identifier, customer.product_code
    )

    barrier = threading.Barrier(2)
    successes: list[str] = []
    refusals: list[utils.AWSMarketplaceUserError] = []
    unexpected: list[Exception] = []

    def _synced_fetch_entitlements(_customer_id, _product_code):
        barrier.wait(timeout=5)
        return []

    def _worker(email: str, name: str):
        try:
            created_email = utils.process_aws_onboarding(token, email, name)
            successes.append(created_email)
        except utils.AWSMarketplaceUserError as exc:
            refusals.append(exc)
        except Exception as exc:  # noqa: BLE001
            unexpected.append(exc)
        finally:
            connections.close_all()

    with (
        patch.object(
            utils, "_fetch_entitlements", side_effect=_synced_fetch_entitlements
        ),
        patch("tfc.temporal.drop_in.start_activity"),
    ):
        t1 = threading.Thread(
            target=_worker, args=("first.owner@acme.example", "First Owner")
        )
        t2 = threading.Thread(
            target=_worker, args=("second.owner@acme.example", "Second Owner")
        )
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

    assert not unexpected
    assert len(successes) == 1
    assert len(refusals) == 1
    assert utils.CUSTOMER_HAS_ACCOUNT in refusals[0].user_message
    assert User.objects.filter(organization=org).count() == 1
    assert (
        OrganizationMembership.no_workspace_objects.filter(organization=org).count()
        == 1
    )
    assert cache.get(f"aws_onboard:{token}") is None


def test_resolve_customer_token_rejects_mismatched_configured_product_code(monkeypatch):
    monkeypatch.setenv("AWS_MARKETPLACE_PRODUCT_CODE", "expected-product-code")
    service = object.__new__(AWSMarketplaceService)
    service.marketplace_metering = MagicMock()
    service.marketplace_metering.resolve_customer.return_value = {
        "CustomerIdentifier": "cust-1",
        "CustomerAWSAccountId": "111122223333",
        "ProductCode": "unexpected-product-code",
    }

    with pytest.raises(ValueError, match="product code"):
        service.resolve_customer_token("valid-registration-token")


def test_resolve_customer_token_accepts_matching_or_unconfigured_product_code(
    monkeypatch,
):
    service = object.__new__(AWSMarketplaceService)
    service.marketplace_metering = MagicMock()
    service.marketplace_metering.resolve_customer.return_value = {
        "CustomerIdentifier": "cust-1",
        "CustomerAWSAccountId": "111122223333",
        "ProductCode": "expected-product-code",
    }

    monkeypatch.setenv("AWS_MARKETPLACE_PRODUCT_CODE", "expected-product-code")
    assert service.resolve_customer_token("tok-1") == (
        "cust-1",
        "111122223333",
        "expected-product-code",
    )

    monkeypatch.delenv("AWS_MARKETPLACE_PRODUCT_CODE", raising=False)
    assert service.resolve_customer_token("tok-2") == (
        "cust-1",
        "111122223333",
        "expected-product-code",
    )
