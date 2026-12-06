"""AWS Marketplace "Launch software": sign-in first, then link.

The launch endpoint is anonymous: AWS posts a registration token that names
the marketplace customer, not a person. For a customer that already has an
account it must not sign anyone in or end anyone's sessions. It sends the
browser to the normal sign-in page with a short-lived, single-use code, and
the signed-in user claims that code to link the subscription. Only an active
Owner of the customer's organization can claim it.
"""

import hashlib
import urllib.parse
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts import aws_marketplace_utils as utils
from accounts.models import Organization, User
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.aws_marketplace import AWSMarketplaceCustomer, SubscriptionStatus
from accounts.models.organization_membership import OrganizationMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

LAUNCH_PATH = "/accounts/aws-marketplace/launch-software/"
VERIFY_PATH = "/accounts/aws-marketplace/verify-token/"
CLAIM_PATH = "/accounts/aws-marketplace/launch-claim/"
CUSTOMER_ID = "synthetic-customer-launch"
PRODUCT_CODE = "synthetic-product"
SESSION_PARAMS = {"access_token", "refresh_token", "sso_token", "access", "refresh"}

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
    import uuid

    account = User.objects.create_user(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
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
    return account


def _aws_service():
    service = MagicMock()
    service.resolve_customer_token.return_value = (
        CUSTOMER_ID,
        "111122223333",
        PRODUCT_CODE,
    )
    service.get_customer_entitlements.return_value = []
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
    location = urllib.parse.urlparse(response["Location"])
    return location, urllib.parse.parse_qs(location.query)


def _link_code_from_launch():
    response = _launch()
    assert response.status_code == 302
    _, params = _redirect_params(response)
    return params["aws_link_code"][0]


def _claim(account, body):
    from accounts.views.aws_marketplace import aws_marketplace_claim_launch

    request = factory.post(CLAIM_PATH, body, format="json")
    force_authenticate(request, user=account)
    return aws_marketplace_claim_launch(request)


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

    def test_launch_redirects_to_sign_in_with_a_link_code_and_no_token(self, user):
        _customer(user.organization)

        response = _launch()

        assert response.status_code == 302
        location, params = _redirect_params(response)
        assert location.path == "/auth/jwt/login"
        assert params["returnTo"] == ["/dashboard/develop"]
        assert params["aws_link_code"][0]
        assert not SESSION_PARAMS & set(params)

    def test_link_code_is_stored_only_by_its_sha256(self, user):
        from django.core.cache import cache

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
        organization = Organization.objects.create(name="AWS customer, no users")
        _customer(organization)
        tokens_before = AuthToken.objects.count()

        response = _launch()

        assert response.status_code == 302
        location, params = _redirect_params(response)
        assert location.path == "/auth/jwt/register"
        assert params["onboarding_token"][0]
        assert not SESSION_PARAMS & set(params)
        assert "aws_link_code" not in params
        assert AuthToken.objects.count() == tokens_before


LAPSED_STATUSES = [
    SubscriptionStatus.UNSUBSCRIBE_SUCCESS,
    SubscriptionStatus.UNSUBSCRIBE_PENDING,
    SubscriptionStatus.SUBSCRIBE_FAIL,
]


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


@pytest.mark.django_db
class TestClaimLaunchLink:
    def test_owner_claim_links_the_subscription(self, user):
        customer = _customer(user.organization)
        code = _link_code_from_launch()

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = _claim(user, {"code": code})

        assert response.status_code == 200
        assert response.data["result"]["linked"] is True
        entitlements.assert_called_once_with(CUSTOMER_ID, PRODUCT_CODE)
        customer.refresh_from_db()
        assert customer.organization_id == user.organization_id

    def test_member_claim_is_refused(self, user):
        _customer(user.organization)
        member = _account(
            user.organization, OrganizationRoles.MEMBER, Level.MEMBER, "member"
        )
        code = _link_code_from_launch()

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = _claim(member, {"code": code})

        assert response.status_code == 400
        entitlements.assert_not_called()

    def test_admin_claim_is_refused(self, user):
        _customer(user.organization)
        admin = _account(
            user.organization, OrganizationRoles.ADMIN, Level.ADMIN, "admin"
        )
        code = _link_code_from_launch()

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = _claim(admin, {"code": code})

        assert response.status_code == 400
        entitlements.assert_not_called()

    def test_owner_of_another_organization_is_refused(self, user):
        customer = _customer(user.organization)
        other_org = Organization.objects.create(name="A different organization")
        other_owner = _account(
            other_org, OrganizationRoles.OWNER, Level.OWNER, "other-owner"
        )
        code = _link_code_from_launch()

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = _claim(other_owner, {"code": code})

        assert response.status_code == 400
        entitlements.assert_not_called()
        customer.refresh_from_db()
        assert customer.organization_id == user.organization_id

    def test_owner_with_inactive_membership_is_refused(self, user):
        _customer(user.organization)
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=user.organization
        ).update(is_active=False)
        code = _link_code_from_launch()

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = _claim(user, {"code": code})

        assert response.status_code == 400
        entitlements.assert_not_called()

    def test_second_claim_is_refused(self, user):
        _customer(user.organization)
        code = _link_code_from_launch()

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            first = _claim(user, {"code": code})
            second = _claim(user, {"code": code})

        assert first.status_code == 200
        assert second.status_code == 400
        entitlements.assert_called_once()

    def test_refused_claim_uses_the_code_up(self, user):
        _customer(user.organization)
        member = _account(
            user.organization, OrganizationRoles.MEMBER, Level.MEMBER, "member"
        )
        code = _link_code_from_launch()

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            refused = _claim(member, {"code": code})
            owner_after = _claim(user, {"code": code})

        assert refused.status_code == 400
        assert owner_after.status_code == 400
        entitlements.assert_not_called()

    def test_unknown_code_is_refused(self, user):
        _customer(user.organization)

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = _claim(user, {"code": "synthetic-unknown-code"})

        assert response.status_code == 400
        entitlements.assert_not_called()

    def test_expired_code_is_refused(self, user):
        _customer(user.organization)
        with patch.object(utils, "LAUNCH_LINK_CODE_TTL_SECONDS", 0):
            code = utils.create_launch_link_code(CUSTOMER_ID)

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = _claim(user, {"code": code})

        assert response.status_code == 400
        entitlements.assert_not_called()

    def test_every_refusal_answers_the_same_400(self, user):
        _customer(user.organization)
        member = _account(
            user.organization, OrganizationRoles.MEMBER, Level.MEMBER, "member"
        )
        code = _link_code_from_launch()

        with patch.object(utils, "process_aws_entitlements"):
            refusals = [
                _claim(member, {"code": code}),
                _claim(user, {"code": code}),
                _claim(user, {"code": "synthetic-unknown-code"}),
                _claim(user, {}),
                _claim(user, {"code": "x", "extra": "field"}),
            ]

        assert {response.status_code for response in refusals} == {400}
        assert all(response.data == refusals[0].data for response in refusals)

    def test_anonymous_claim_is_refused(self, user):
        from accounts.views.aws_marketplace import aws_marketplace_claim_launch

        _customer(user.organization)
        code = _link_code_from_launch()
        request = factory.post(CLAIM_PATH, {"code": code}, format="json")

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = aws_marketplace_claim_launch(request)

        assert response.status_code in (401, 403)
        entitlements.assert_not_called()

    def test_customer_without_organization_links_to_the_owners_organization(self, user):
        customer = _customer(None)
        code = utils.create_launch_link_code(CUSTOMER_ID)

        with (
            patch.object(utils, "process_aws_entitlements") as entitlements,
            patch.object(utils, "create_organization_subscription_if_not_exists"),
        ):
            response = _claim(user, {"code": code})

        assert response.status_code == 200
        entitlements.assert_called_once_with(CUSTOMER_ID, PRODUCT_CODE)
        customer.refresh_from_db()
        assert customer.organization_id == user.organization_id

    def test_customer_without_organization_is_refused_for_a_member(self, user):
        customer = _customer(None)
        member = _account(
            user.organization, OrganizationRoles.MEMBER, Level.MEMBER, "member"
        )
        code = utils.create_launch_link_code(CUSTOMER_ID)

        with patch.object(utils, "process_aws_entitlements") as entitlements:
            response = _claim(member, {"code": code})

        assert response.status_code == 400
        entitlements.assert_not_called()
        customer.refresh_from_db()
        assert customer.organization_id is None


# --------------------------------------------------------------------------
# Error responses carry fixed messages; logs carry no token characters
# --------------------------------------------------------------------------

DETAIL = "synthetic-internal-detail-5be1"
LOGGED_TOKEN = "SYNTHREGTOKEN0123456789abcdefXYZ"
SIGNUP_PATH = "/accounts/aws-marketplace/signup/"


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
