"""AWS Marketplace "Launch software": sign-in first, then link.

The launch endpoint is anonymous: AWS posts a registration token that names
the marketplace customer, not a person. For a customer that already has an
account it must not sign anyone in or end anyone's sessions. It sends the
browser to the normal sign-in page with a short-lived, single-use code in the
address fragment, and the signed-in user claims that code to apply the
subscription. A customer with no organization yet goes to sign-up instead.

Only an active Owner's own browser session, resolved to the customer's
organization, can claim a code, and only while the subscription is still in a
state launch accepts. Claims here go through the mounted route with a real
bearer session. A request that authentication refuses (401/403) never reaches
the claim and leaves the code unused; every refusal by the claim itself
answers the same 400 and uses the code up.
"""

import hashlib
import os
import urllib.parse
from decimal import Decimal
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from rest_framework.test import APIClient, APIRequestFactory

from accounts import aws_marketplace_utils as utils
from accounts.authentication import generate_encrypted_message
from accounts.models import Organization, OrgApiKey, User
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.aws_marketplace import AWSMarketplaceCustomer, SubscriptionStatus
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.token_service import issue_tokens
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.telemetry.middleware import OTelContextMiddleware

LAUNCH_PATH = "/accounts/aws-marketplace/launch-software/"
VERIFY_PATH = "/accounts/aws-marketplace/verify-token/"
CLAIM_PATH = "/accounts/aws-marketplace/launch-claim/"
CUSTOMER_ID = "synthetic-customer-launch"
PRODUCT_CODE = "synthetic-product"
SESSION_PARAMS = {"access_token", "refresh_token", "sso_token", "access", "refresh"}
# AWS reports the "pro_plan" dimension: the "basic" tier and the "payg" plan.
PRO_ENTITLEMENT = [
    {"Dimension": "pro_plan", "ExpirationDate": "2027-01-31T00:00:00+00:00"}
]
LAPSED_STATUSES = [
    SubscriptionStatus.UNSUBSCRIBE_SUCCESS,
    SubscriptionStatus.UNSUBSCRIBE_PENDING,
    SubscriptionStatus.SUBSCRIBE_FAIL,
]

factory = APIRequestFactory()


def _customer(organization, status=SubscriptionStatus.SUBSCRIBE_SUCCESS):
    customer = AWSMarketplaceCustomer.objects.create(
        customer_identifier=CUSTOMER_ID,
        customer_aws_account_id="111122223333",
        product_code=PRODUCT_CODE,
        product_id="stored-product-id",
        agreement_id="stored-agreement-id",
        organization=organization,
        subscription_status=status,
    )
    if organization is None:
        # BaseModel.save fills an empty organization from the request context,
        # so clear it with an update to get a customer that is not linked yet.
        AWSMarketplaceCustomer.objects.filter(pk=customer.pk).update(organization=None)
        customer.refresh_from_db()
        assert customer.organization_id is None
    return customer


def _account(organization, role, level, email_prefix):
    from accounts.models.workspace import Workspace, WorkspaceMembership

    account = User.objects.create_user(
        email=f"{email_prefix}-{uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=email_prefix,
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=account,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    ws = Workspace.no_workspace_objects.filter(organization=organization).first()
    if ws is not None:
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=account,
            workspace=ws,
            defaults={"level": level, "is_active": True},
        )
    return account


def _tier(name):
    from ee.usage.models.usage import SubscriptionTier

    tier = SubscriptionTier.objects.filter(name=name).first()
    if tier is None:
        tier = SubscriptionTier.objects.create(name=name, description="synthetic")
    if tier.wallet_refill_amount is None:
        tier.wallet_refill_amount = Decimal("50")
        tier.save()
    return tier


def _subscription(organization):
    from ee.usage.models.usage import OrganizationSubscription

    return OrganizationSubscription.objects.filter(organization=organization).first()


def _aws_service(entitlements=()):
    """AWS as the claim sees it: the one outside call the tests stub."""
    service = MagicMock()
    service.resolve_customer_token.return_value = (
        CUSTOMER_ID,
        "111122223333",
        PRODUCT_CODE,
    )
    service.get_customer_entitlements.return_value = list(entitlements)
    return service


def _launch(token="synthetic-registration-token", service=None):
    from accounts.views.aws_marketplace import aws_marketplace_launch_software

    request = factory.post(
        LAUNCH_PATH,
        data=urllib.parse.urlencode({"x-amzn-marketplace-token": token}),
        content_type="application/x-www-form-urlencoded",
    )
    with patch.object(utils, "aws_marketplace_service", service or _aws_service()):
        return aws_marketplace_launch_software(request)


def _verify_token(token="synthetic-registration-token"):
    from accounts.views import aws_marketplace as views

    service = MagicMock()
    # AWS answers with values that differ from the stored record, and the
    # form carries other product and agreement ids.
    service.resolve_customer_token.return_value = (
        CUSTOMER_ID,
        "999999999999",
        "different-product-code",
    )
    request = factory.post(
        VERIFY_PATH,
        data=urllib.parse.urlencode(
            {
                "x-amzn-marketplace-token": token,
                "x-amzn-marketplace-product-id": "form-product-id",
                "x-amzn-marketplace-agreement-id": "form-agreement-id",
            }
        ),
        content_type="application/x-www-form-urlencoded",
    )
    with (
        patch.object(views, "aws_marketplace_service", service),
        patch.object(utils, "create_organization_subscription_if_not_exists"),
    ):
        return views.aws_marketplace_verify_token(request)


def _redirect_params(response):
    """The redirect target and its parameters, from the query and the fragment."""
    location = urllib.parse.urlparse(response["Location"])
    params = urllib.parse.parse_qs(location.query)
    params.update(urllib.parse.parse_qs(location.fragment))
    return location, params


def _link_code_from_launch():
    response = _launch()
    assert response.status_code == 302
    _, params = _redirect_params(response)
    return params["aws_link_code"][0]


def _bearer_client(account):
    """A client signed in as ``account`` with a real access token."""
    client = APIClient()
    access = issue_tokens(account)["access"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client


def _saml_client(account, organization):
    """A client signed in as ``account`` through ``organization``'s SAML
    provider, so the session is bound to that organization."""
    from saml2_auth.models import SAMLMetadataModel

    idp = SAMLMetadataModel.objects.create(
        id=str(uuid4()),
        organization=organization,
        is_enabled=True,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=str(uuid4()),
    )
    row = AuthToken.objects.create(
        user=account,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=organization,
        origin_idp=idp,
        origin_idp_generation=idp.security_generation,
    )
    access = generate_encrypted_message({"user_id": str(account.id), "id": str(row.id)})
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client


def _post_claim(client, body, service=None):
    with patch.object(utils, "aws_marketplace_service", service or _aws_service()):
        return client.post(CLAIM_PATH, body, format="json")


def _claim(account, body, service=None):
    """POST ``body`` to the mounted claim route from ``account``'s own
    signed-in session, with AWS answering through ``service``."""
    return _post_claim(_bearer_client(account), body, service)


@pytest.mark.django_db
class TestLaunchForExistingCustomer:
    def test_launch_mints_no_session_and_keeps_owner_sessions(self, user):
        _customer(user.organization)
        owner_refresh = AuthToken.objects.create(
            user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
        )
        tokens_before = AuthToken.objects.count()

        response = _launch()

        assert response.status_code == 302
        assert AuthToken.objects.count() == tokens_before
        owner_refresh.refresh_from_db()
        assert owner_refresh.is_active is True

    def test_launch_redirects_to_sign_in_with_the_code_in_the_fragment(self, user):
        _customer(user.organization)

        response = _launch()

        assert response.status_code == 302
        assert response["Cache-Control"] == "no-store"
        assert response["Referrer-Policy"] == "no-referrer"
        location, params = _redirect_params(response)
        assert location.path == "/auth/jwt/login"
        assert urllib.parse.parse_qs(location.query) == {
            "returnTo": ["/dashboard/develop"]
        }
        assert urllib.parse.parse_qs(location.fragment)["aws_link_code"][0]
        assert not SESSION_PARAMS & set(params)

    def test_link_code_is_stored_only_by_its_sha256(self, user):
        _customer(user.organization)

        code = _link_code_from_launch()

        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        assert cache.get(f"aws_launch_link:{digest}") == {
            "customer_identifier": CUSTOMER_ID
        }
        assert cache.get(code) is None
        assert cache.get(f"aws_launch_link:{code}") is None

    def test_inactive_subscription_is_refused_without_a_code(self, user):
        _customer(user.organization, status=SubscriptionStatus.UNSUBSCRIBE_SUCCESS)

        response = _launch()

        assert response.status_code == 400


@pytest.mark.django_db
class TestLaunchForNewCustomer:
    def test_customer_without_members_goes_to_sign_up_without_a_token(self):
        from accounts.services.handoff_exchange import HandoffRefused, redeem
        from accounts.views import aws_marketplace as views

        organization = Organization.objects.create(name="AWS customer, no users")
        _customer(organization)
        tokens_before = AuthToken.objects.count()

        response = _launch()

        assert response.status_code == 302
        assert response["Cache-Control"] == "no-store"
        assert response["Referrer-Policy"] == "no-referrer"
        location, params = _redirect_params(response)
        assert location.path == "/auth/jwt/register"
        code = params["onboarding_token"][0]
        assert code
        assert cache.get(f"aws_onboard:{code}") is None
        payload = redeem(code, views.KIND_AWS_ONBOARDING)
        raw_token = payload["onboarding_token"]
        assert raw_token != code
        assert cache.get(f"aws_onboard:{raw_token}") is not None
        with pytest.raises(HandoffRefused):
            redeem(code, views.KIND_AWS_ONBOARDING)
        assert not SESSION_PARAMS & set(params)
        assert "aws_link_code" not in params
        assert AuthToken.objects.count() == tokens_before

    def test_customer_without_organization_goes_to_sign_up(self):
        from accounts.services.handoff_exchange import redeem
        from accounts.views import aws_marketplace as views

        _customer(None)

        response = _launch()

        assert response.status_code == 302
        assert response["Cache-Control"] == "no-store"
        assert response["Referrer-Policy"] == "no-referrer"
        location, params = _redirect_params(response)
        assert location.path == "/auth/jwt/register"
        code = params["onboarding_token"][0]
        assert code
        assert cache.get(f"aws_onboard:{code}") is None
        payload = redeem(code, views.KIND_AWS_ONBOARDING)
        assert payload["onboarding_token"] != code
        assert cache.get(f"aws_onboard:{payload['onboarding_token']}") is not None
        assert "aws_link_code" not in params


@pytest.mark.django_db
class TestVerifyTokenKeepsExistingCustomer:
    @pytest.mark.parametrize("status", LAPSED_STATUSES)
    def test_verify_token_leaves_status_and_ids_unchanged(self, user, status):
        customer = _customer(user.organization, status=status)

        response = _verify_token()

        assert response.status_code == 302
        customer.refresh_from_db()
        assert customer.subscription_status == status
        assert customer.product_id == "stored-product-id"
        assert customer.agreement_id == "stored-agreement-id"
        assert customer.product_code == PRODUCT_CODE
        assert customer.customer_aws_account_id == "111122223333"
        assert customer.organization_id == user.organization_id

    @pytest.mark.parametrize("status", LAPSED_STATUSES)
    def test_launch_after_verify_token_is_still_refused(self, user, status):
        _customer(user.organization, status=status)
        tokens_before = AuthToken.objects.count()

        _verify_token()
        response = _launch()

        assert response.status_code == 400
        assert AuthToken.objects.count() == tokens_before

    def test_verify_token_creates_a_new_customer_as_pending(self):
        response = _verify_token()

        assert response.status_code == 302
        location, params = _redirect_params(response)
        assert location.path == "/auth/jwt/register"
        assert not SESSION_PARAMS & set(params)
        customer = AWSMarketplaceCustomer.objects.get(customer_identifier=CUSTOMER_ID)
        assert customer.subscription_status == SubscriptionStatus.SUBSCRIBE_PENDING
        assert customer.product_id == "form-product-id"
        assert customer.agreement_id == "form-agreement-id"
        assert customer.organization_id is not None


@pytest.mark.requires_ee
@pytest.mark.django_db
class TestClaimLaunchLink:
    def test_owner_claim_applies_the_aws_tier_plan_and_billing_method(
        self, user, django_capture_on_commit_callbacks
    ):
        from ee.usage.models.usage import BillingMethodChoices
        from ee.usage.services import entitlements as entitlements_svc
        from ee.usage.services import metering as metering_svc

        class _FakeRedis:
            def __init__(self):
                self.store = {}

            def get(self, key):
                return self.store.get(key)

            def setex(self, key, _ttl, value):
                self.store[key] = value

            def delete(self, *keys):
                for key in keys:
                    self.store.pop(key, None)

        fake_redis = _FakeRedis()
        fake_redis.setex(f"plan:{user.organization_id}", 300, "free")

        customer = _customer(user.organization)
        tier = _tier("basic")
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)
        client = _bearer_client(user)

        with (
            patch.object(metering_svc, "get_request_redis", return_value=fake_redis),
            patch.object(
                entitlements_svc, "get_request_redis", return_value=fake_redis
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = _post_claim(client, {"code": code}, service)

        assert response.status_code == 200
        assert response.data["result"]["linked"] is True
        service.get_customer_entitlements.assert_called_once_with(
            CUSTOMER_ID, PRODUCT_CODE
        )
        subscription = _subscription(user.organization)
        assert subscription.subscription_tier_id == tier.id
        assert subscription.plan == "payg"
        assert subscription.billing_method == BillingMethodChoices.AWS_MARKETPLACE
        # Normal cached metering read observes the newly committed plan immediately.
        with patch.object(metering_svc, "get_request_redis", return_value=fake_redis):
            assert (
                metering_svc.get_cached_plan(str(user.organization_id), use_cache=True)
                == "payg"
            )
        customer.refresh_from_db()
        assert customer.organization_id == user.organization_id
        assert customer.subscription_status == SubscriptionStatus.SUBSCRIBE_SUCCESS

    def test_repeat_claim_keeps_the_wallet_balance(self, user):
        _customer(user.organization)
        tier = _tier("basic")
        service = _aws_service(PRO_ENTITLEMENT)
        first = _claim(user, {"code": _link_code_from_launch()}, service)
        subscription = _subscription(user.organization)
        assert subscription.wallet_balance == tier.wallet_refill_amount
        type(subscription).objects.filter(pk=subscription.pk).update(
            wallet_balance=Decimal("7.5")
        )

        second = _claim(user, {"code": _link_code_from_launch()}, service)

        assert first.status_code == 200
        assert second.status_code == 200
        subscription.refresh_from_db()
        assert subscription.wallet_balance == Decimal("7.5")

    @pytest.mark.parametrize(
        "entitlements", [[], [{"Dimension": "synthetic-unknown-dimension"}]]
    )
    def test_claim_without_a_recognised_entitlement_is_refused(
        self, user, entitlements
    ):
        customer = _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()

        response = _claim(user, {"code": code}, _aws_service(entitlements))

        assert response.status_code == 400
        customer.refresh_from_db()
        assert customer.entitlements == {}
        subscription = _subscription(user.organization)
        assert subscription is None or not subscription.is_marketplace_billed

    def test_failed_aws_lookup_is_refused(self, user):
        customer = _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        entitlement_client = MagicMock()
        entitlement_client.get_entitlements.side_effect = RuntimeError("synthetic")
        service = _real_aws_service(entitlement_client=entitlement_client)

        response = _claim(user, {"code": code}, service)

        assert response.status_code == 400
        entitlement_client.get_entitlements.assert_called_once()
        customer.refresh_from_db()
        assert customer.entitlements == {}

    def test_member_claim_is_refused(self, user):
        _customer(user.organization)
        member = _account(
            user.organization, OrganizationRoles.MEMBER, Level.MEMBER, "member"
        )
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        response = _claim(member, {"code": code}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()

    def test_admin_claim_is_refused(self, user):
        _customer(user.organization)
        admin = _account(
            user.organization, OrganizationRoles.ADMIN, Level.ADMIN, "admin"
        )
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        response = _claim(admin, {"code": code}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()

    def test_owner_of_another_organization_is_refused(self, user):
        customer = _customer(user.organization)
        other_org = Organization.objects.create(name="A different organization")
        other_owner = _account(
            other_org, OrganizationRoles.OWNER, Level.OWNER, "other-owner"
        )
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        response = _claim(other_owner, {"code": code}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()
        customer.refresh_from_db()
        assert customer.organization_id == user.organization_id

    def test_session_bound_to_another_owned_organization_is_refused(self, user):
        # The same person owns both organizations; the customer belongs to the
        # second one, and the session is bound to the first by its SAML sign-in.
        second_org = Organization.objects.create(name="Second organization")
        _account(second_org, OrganizationRoles.OWNER, Level.OWNER, "second-owner")
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=user,
            organization=second_org,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
            },
        )
        customer = _customer(second_org)
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        response = _post_claim(
            _saml_client(user, user.organization), {"code": code}, service
        )

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()
        customer.refresh_from_db()
        assert customer.organization_id == second_org.id
        assert customer.entitlements == {}

    def test_session_bound_to_second_org_refuses_claim_for_users_fk_org(self, user):
        # Inverse SAML scope check: customer belongs to user.organization (the
        # FK org), while the SAML session is bound to second_org.
        second_org = Organization.objects.create(name="Second SAML organization")
        _account(second_org, OrganizationRoles.OWNER, Level.OWNER, "second-saml-owner")
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=user,
            organization=second_org,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
            },
        )
        customer = _customer(user.organization)
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        response = _post_claim(_saml_client(user, second_org), {"code": code}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()
        customer.refresh_from_db()
        assert customer.organization_id == user.organization_id
        assert customer.entitlements == {}

    def test_api_key_cannot_claim_and_leaves_the_code_for_the_owner(self, user):
        _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        # The organization's system key acts as its earliest user, the Owner.
        key = OrgApiKey.objects.create(organization=user.organization, type="system")
        key_client = APIClient()
        key_client.credentials(
            HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
        )
        service = _aws_service(PRO_ENTITLEMENT)

        by_key = _post_claim(key_client, {"code": code}, service)
        service.get_customer_entitlements.assert_not_called()
        by_owner = _claim(user, {"code": code}, service)

        assert by_key.status_code == 400
        assert by_owner.status_code == 200

    @pytest.mark.parametrize("status", LAPSED_STATUSES)
    def test_claim_after_the_subscription_lapsed_is_refused(self, user, status):
        customer = _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        AWSMarketplaceCustomer.objects.filter(pk=customer.pk).update(
            subscription_status=status
        )
        service = _aws_service(PRO_ENTITLEMENT)

        response = _claim(user, {"code": code}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()
        customer.refresh_from_db()
        assert customer.subscription_status == status

    def test_owner_demoted_during_the_aws_lookup_is_refused(self, user):
        customer = _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        service = _aws_service()

        def demote_then_answer(*_args):
            # A role change that commits while AWS is answering.
            OrganizationMembership.no_workspace_objects.filter(
                user=user, organization=user.organization
            ).update(level=Level.MEMBER, role=OrganizationRoles.MEMBER)
            return PRO_ENTITLEMENT

        service.get_customer_entitlements.side_effect = demote_then_answer

        response = _claim(user, {"code": code}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_called_once()
        customer.refresh_from_db()
        assert customer.entitlements == {}
        subscription = _subscription(user.organization)
        assert subscription is None or not subscription.is_marketplace_billed

    def test_final_owner_check_uses_locked_primary_rows_not_replica_read(self, user):
        customer = _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        service = _aws_service()

        def demote_on_primary(*_args):
            OrganizationMembership.no_workspace_objects.using("default").filter(
                user=user, organization=user.organization
            ).update(level=Level.MEMBER, role=OrganizationRoles.MEMBER)
            return PRO_ENTITLEMENT

        service.get_customer_entitlements.side_effect = demote_on_primary

        # Even if an unpinned/replica get_membership_level still returned OWNER,
        # the final transactional check decides from the locked primary row.
        with patch.object(type(user), "get_membership_level", return_value=Level.OWNER):
            response = _claim(user, {"code": code}, service)

        assert response.status_code == 400
        customer.refresh_from_db()
        assert customer.entitlements == {}

    def test_concurrent_claim_cannot_overwrite_newer_entitlement(self, user):
        customer = _customer(user.organization)
        _tier("basic")
        _tier("custom")
        code = _link_code_from_launch()
        service = _aws_service()

        def newer_claim_commits_first(*_args):
            fresh = AWSMarketplaceCustomer.objects.get(pk=customer.pk)
            fresh.entitlements = {"enterprise_plan": 1}
            fresh.save()
            return PRO_ENTITLEMENT

        service.get_customer_entitlements.side_effect = newer_claim_commits_first

        response = _claim(user, {"code": code}, service)

        assert response.status_code == 400
        customer.refresh_from_db()
        assert customer.entitlements == {"enterprise_plan": 1}

    def test_refused_signup_preserves_existing_billing_plan(self, user):
        from accounts.aws_marketplace_utils import (
            AWSMarketplaceUserError,
            _create_onboarding_token_for_launch,
            process_aws_onboarding,
        )
        from ee.usage.models.usage import BillingMethodChoices, OrganizationSubscription

        customer = _customer(user.organization)
        free_tier = _tier("free")
        _tier("basic")
        OrganizationSubscription.objects.update_or_create(
            organization=user.organization,
            defaults={
                "subscription_tier": free_tier,
                "plan": "free",
                "billing_method": BillingMethodChoices.CARD,
            },
        )
        onboarding_token = _create_onboarding_token_for_launch(
            customer.customer_identifier, customer, PRODUCT_CODE
        )
        service = _aws_service(PRO_ENTITLEMENT)

        with (
            patch("accounts.aws_marketplace_utils.aws_marketplace_service", service),
            pytest.raises(AWSMarketplaceUserError),
        ):
            process_aws_onboarding(onboarding_token, user.email, "Existing User")

        sub = OrganizationSubscription.objects.get(organization=user.organization)
        assert sub.plan == "free"
        assert sub.billing_method == BillingMethodChoices.CARD

    def test_code_for_a_customer_no_longer_linked_is_refused(self, user):
        customer = _customer(user.organization)
        _tier("free")
        _tier("basic")
        code = _link_code_from_launch()
        AWSMarketplaceCustomer.objects.filter(pk=customer.pk).update(organization=None)
        service = _aws_service(PRO_ENTITLEMENT)

        response = _claim(user, {"code": code}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()
        customer.refresh_from_db()
        assert customer.organization_id is None

    def test_owner_with_inactive_membership_is_stopped_before_the_claim(self, user):
        _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        memberships = OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=user.organization
        )
        memberships.update(is_active=False)
        service = _aws_service(PRO_ENTITLEMENT)

        denied = _claim(user, {"code": code}, service)
        service.get_customer_entitlements.assert_not_called()
        memberships.update(is_active=True)
        after = _claim(user, {"code": code}, service)

        # Authentication resolves no organization and refuses the write before
        # the claim runs, so the code is still unused afterwards.
        assert denied.status_code == 403
        assert after.status_code == 200

    def test_anonymous_claim_is_refused_and_leaves_the_code_unused(self, user):
        _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        anonymous = _post_claim(APIClient(), {"code": code}, service)
        service.get_customer_entitlements.assert_not_called()
        owner = _claim(user, {"code": code}, service)

        assert anonymous.status_code in (401, 403)
        assert owner.status_code == 200

    def test_second_claim_is_refused(self, user):
        _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        first = _claim(user, {"code": code}, service)
        second = _claim(user, {"code": code}, service)

        assert first.status_code == 200
        assert second.status_code == 400
        service.get_customer_entitlements.assert_called_once()

    def test_refused_claim_uses_the_code_up(self, user):
        _customer(user.organization)
        _tier("basic")
        member = _account(
            user.organization, OrganizationRoles.MEMBER, Level.MEMBER, "member"
        )
        code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        refused = _claim(member, {"code": code}, service)
        owner_after = _claim(user, {"code": code}, service)

        assert refused.status_code == 400
        assert owner_after.status_code == 400
        service.get_customer_entitlements.assert_not_called()

    def test_unknown_code_is_refused(self, user):
        _customer(user.organization)
        service = _aws_service(PRO_ENTITLEMENT)

        response = _claim(user, {"code": "synthetic-unknown-code"}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()

    def test_expired_code_is_refused(self, user):
        _customer(user.organization)
        with patch.object(utils, "LAUNCH_LINK_CODE_TTL_SECONDS", 0):
            code = _link_code_from_launch()
        service = _aws_service(PRO_ENTITLEMENT)

        response = _claim(user, {"code": code}, service)

        assert response.status_code == 400
        service.get_customer_entitlements.assert_not_called()

    def test_every_refusal_answers_the_same_400(self, user):
        _customer(user.organization)
        member = _account(
            user.organization, OrganizationRoles.MEMBER, Level.MEMBER, "member"
        )
        code = _link_code_from_launch()

        refusals = [
            _claim(member, {"code": code}),
            _claim(user, {"code": code}),
            _claim(user, {"code": "synthetic-unknown-code"}),
            _claim(user, {}),
            _claim(user, {"code": "x", "extra": "field"}),
        ]

        assert {response.status_code for response in refusals} == {400}
        assert all(response.data == refusals[0].data for response in refusals)


def _traced(request, get_response):
    """Run ``request`` through the telemetry middleware inside a recording span;
    return the response and the span's attributes."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer(__name__).start_as_current_span("request"):
        response = OTelContextMiddleware(get_response)(request)
    (span,) = exporter.get_finished_spans()
    return response, dict(span.attributes)


@pytest.mark.requires_ee
@pytest.mark.django_db
class TestClaimBodyIsNotTraced:
    def test_neither_a_refused_nor_a_linked_claim_records_the_code(
        self, user, settings
    ):
        from accounts.views.aws_marketplace import aws_marketplace_claim_launch

        settings.OTEL_CAPTURE_REQUEST_BODY = True
        settings.OTEL_CAPTURE_RESPONSE_BODY = True
        _customer(user.organization)
        _tier("basic")
        code = _link_code_from_launch()
        access = issue_tokens(user)["access"]

        def claim(request):
            service = _aws_service(PRO_ENTITLEMENT)
            with patch.object(utils, "aws_marketplace_service", service):
                return aws_marketplace_claim_launch(request)

        refused, refused_attributes = _traced(
            factory.post(CLAIM_PATH, {"code": code}, format="json"), claim
        )
        linked, linked_attributes = _traced(
            factory.post(
                CLAIM_PATH,
                {"code": code},
                format="json",
                HTTP_AUTHORIZATION=f"Bearer {access}",
            ),
            claim,
        )

        assert refused.status_code in (401, 403)
        assert linked.status_code == 200
        for attributes in (refused_attributes, linked_attributes):
            assert attributes["http.route"] == CLAIM_PATH
            assert "http.request.body" not in attributes
            assert code not in str(attributes)

    def test_an_ordinary_route_still_records_its_body(self, settings):
        settings.OTEL_CAPTURE_REQUEST_BODY = True
        marker = "synthetic-ordinary-body-marker"
        request = factory.post("/accounts/example/", {"code": marker}, format="json")

        _, attributes = _traced(request, lambda _request: JsonResponse({}))

        assert marker in attributes["http.request.body"]


# --------------------------------------------------------------------------
# Error responses carry fixed messages; logs carry no token characters
# --------------------------------------------------------------------------

DETAIL = "synthetic-internal-detail-5be1"
LOGGED_TOKEN = "SYNTHREGTOKEN0123456789abcdefXYZ"
SIGNUP_PATH = "/accounts/aws-marketplace/signup/"


def _real_aws_service(metering_client=None, entitlement_client=None):
    """The real AWSMarketplaceService with only its two boto3 clients stubbed."""
    from accounts.services import aws_marketplace as service_module

    clients = {
        "meteringmarketplace": metering_client or MagicMock(),
        "marketplace-entitlement": entitlement_client or MagicMock(),
    }
    with (
        patch.dict(
            os.environ,
            {
                "AWS_MARKETPLACE_ACCESS_KEY_ID": "synthetic-id",
                "AWS_MARKETPLACE_SECRET_ACCESS_KEY": "synthetic-value",
            },
        ),
        patch.object(
            service_module.boto3,
            "client",
            side_effect=lambda name, **_kwargs: clients[name],
        ),
    ):
        return service_module.AWSMarketplaceService()


def _body_text(response):
    return str(getattr(response, "data", ""))


def _form_request(path):
    return factory.post(
        path,
        data=urllib.parse.urlencode({"x-amzn-marketplace-token": LOGGED_TOKEN}),
        content_type="application/x-www-form-urlencoded",
    )


def _signup(body):
    from accounts.views.aws_marketplace import aws_marketplace_signup

    return aws_marketplace_signup(factory.post(SIGNUP_PATH, body, format="json"))


SIGNUP_BODY = {
    "onboarding_token": "synthetic-onboarding-token",
    "email": "signup-detail@futureagi.com",
    "full_name": "Signup Detail",
}


@pytest.mark.django_db
class TestErrorResponsesHideExceptionText:
    def test_verify_token_unexpected_error(self):
        from accounts.views import aws_marketplace as views

        service = _aws_service()
        with (
            patch.object(views, "aws_marketplace_service", service),
            patch.object(
                views, "onboard_aws_customer", side_effect=RuntimeError(DETAIL)
            ),
        ):
            response = views.aws_marketplace_verify_token(_form_request(VERIFY_PATH))

        assert response.status_code == 400
        assert DETAIL not in _body_text(response)

    def test_verify_token_form_error(self):
        from accounts.views import aws_marketplace as views

        request = _form_request(VERIFY_PATH)
        with patch("urllib.parse.parse_qs", side_effect=RuntimeError(DETAIL)):
            response = views.aws_marketplace_verify_token(request)

        assert response.status_code == 400
        assert DETAIL not in _body_text(response)

    def test_signup_unexpected_error(self):
        from accounts.views import aws_marketplace as views

        with patch.object(
            views, "process_aws_onboarding", side_effect=RuntimeError(DETAIL)
        ):
            response = _signup(SIGNUP_BODY)

        assert response.status_code == 400
        assert DETAIL not in _body_text(response)

    def test_signup_keeps_its_fixed_refusal_message(self):
        response = _signup(SIGNUP_BODY)

        assert response.status_code == 400
        assert "Signup failed: Invalid or expired onboarding token" in _body_text(
            response
        )

    def test_launch_token_resolve_error(self):
        service = _aws_service()
        service.resolve_customer_token.side_effect = RuntimeError(DETAIL)

        response = _launch(LOGGED_TOKEN, service=service)

        assert response.status_code == 400
        assert DETAIL not in _body_text(response)

    def test_launch_processing_error(self, user):
        _customer(user.organization)

        with patch.object(
            utils, "create_launch_link_code", side_effect=RuntimeError(DETAIL)
        ):
            response = _launch(LOGGED_TOKEN)

        assert response.status_code == 400
        assert DETAIL not in _body_text(response)

    def test_launch_unexpected_error(self):
        from accounts.views import aws_marketplace as views

        with patch.object(
            views, "process_aws_launch_software", side_effect=RuntimeError(DETAIL)
        ):
            response = views.aws_marketplace_launch_software(_form_request(LAUNCH_PATH))

        assert response.status_code == 400
        assert DETAIL not in _body_text(response)

    def test_launch_form_error(self):
        from accounts.views import aws_marketplace as views

        request = _form_request(LAUNCH_PATH)
        with patch("urllib.parse.parse_qs", side_effect=RuntimeError(DETAIL)):
            response = views.aws_marketplace_launch_software(request)

        assert response.status_code == 400
        assert DETAIL not in _body_text(response)

    @pytest.mark.requires_ee
    def test_launch_claim_unexpected_error(self, user):
        from accounts.views import aws_marketplace as views

        with patch.object(views, "claim_launch_link", side_effect=RuntimeError(DETAIL)):
            response = _claim(user, {"code": "synthetic-code"})

        assert response.status_code == 400
        assert DETAIL not in _body_text(response)


@pytest.mark.django_db
class TestRegistrationTokenNotLogged:
    @staticmethod
    def _assert_token_absent(logs):
        text = str(logs)
        assert LOGGED_TOKEN not in text
        assert LOGGED_TOKEN[:20] not in text
        assert LOGGED_TOKEN[:8] not in text
        ref = hashlib.sha256(LOGGED_TOKEN.encode("utf-8")).hexdigest()[:12]
        assert any(entry.get("token_ref") == ref for entry in logs)

    def test_launch_logs_no_token_characters(self, user):
        from structlog.testing import capture_logs

        _customer(user.organization)

        with capture_logs() as logs:
            response = _launch(LOGGED_TOKEN)

        assert response.status_code == 302
        self._assert_token_absent(logs)

    def test_verify_token_logs_no_token_characters(self, user):
        from structlog.testing import capture_logs

        _customer(user.organization)

        with capture_logs() as logs:
            response = _verify_token(LOGGED_TOKEN)

        assert response.status_code == 302
        self._assert_token_absent(logs)

    def test_failed_launch_logs_no_token_characters(self):
        from structlog.testing import capture_logs

        service = _aws_service()
        service.resolve_customer_token.side_effect = RuntimeError(DETAIL)

        with capture_logs() as logs:
            response = _launch(LOGGED_TOKEN, service=service)

        assert response.status_code == 400
        self._assert_token_absent(logs)

    @pytest.mark.parametrize("entry_point", ["launch", "verify"])
    def test_aws_error_text_with_the_token_is_not_logged(self, entry_point):
        from structlog.testing import capture_logs

        from accounts.views import aws_marketplace as views

        metering = MagicMock()
        metering.resolve_customer.side_effect = RuntimeError(
            f"synthetic refusal of {LOGGED_TOKEN}"
        )
        service = _real_aws_service(metering_client=metering)

        with capture_logs() as logs:
            if entry_point == "launch":
                response = _launch(LOGGED_TOKEN, service=service)
            else:
                with patch.object(views, "aws_marketplace_service", service):
                    response = views.aws_marketplace_verify_token(
                        _form_request(VERIFY_PATH)
                    )

        assert response.status_code == 400
        metering.resolve_customer.assert_called_once()
        self._assert_token_absent(logs)
        assert not any(entry.get("exc_info") for entry in logs)


@pytest.mark.django_db
class TestVerifyTokenCreatesUnlinkedCustomer:
    def test_verify_token_with_bearer_session_leaves_new_customer_unlinked(self, user):
        from accounts.views import aws_marketplace as views

        access = issue_tokens(user)["access"]
        new_customer_id = f"synthetic-unlinked-{uuid4().hex[:8]}"
        service = _aws_service()
        service.resolve_customer_token.return_value = (
            new_customer_id,
            "111122223333",
            PRODUCT_CODE,
        )

        client = APIClient()
        body = urllib.parse.urlencode(
            {
                "x-amzn-marketplace-token": "synthetic-reg-token",
                "x-amzn-marketplace-product-id": "prod-1",
                "x-amzn-marketplace-agreement-id": "agmt-1",
            }
        )
        with (
            patch.object(utils, "aws_marketplace_service", service),
            patch.object(views, "aws_marketplace_service", service),
        ):
            response = client.post(
                VERIFY_PATH,
                data=body,
                content_type="application/x-www-form-urlencoded",
                HTTP_AUTHORIZATION=f"Bearer {access}",
            )

        assert response.status_code == 302
        customer = AWSMarketplaceCustomer.objects.get(
            customer_identifier=new_customer_id
        )
        # Must NOT be linked to the signed-in caller's organization; onboarding
        # creates a fresh empty AWS Account org and redirects to sign-up instead.
        assert customer.organization_id != user.organization_id
        assert customer.organization is not None
        assert customer.organization.name == "AWS Account 111122223333"
        assert "/auth/jwt/register" in response["Location"]

    def test_get_or_create_aws_customer_ignores_active_organization_context(self, user):
        from tfc.middleware.workspace_context import (
            get_current_organization,
            restored_workspace_context,
        )

        new_customer_id = f"synthetic-ctx-{uuid4().hex[:8]}"
        with restored_workspace_context(organization=user.organization):
            customer = utils.get_or_create_aws_customer(
                customer_identifier=new_customer_id,
                customer_aws_account_id="111122223333",
                product_code=PRODUCT_CODE,
                product_id="prod-1",
                agreement_id="agmt-1",
            )
            assert get_current_organization() == user.organization

        customer.refresh_from_db()
        assert customer.organization_id is None
