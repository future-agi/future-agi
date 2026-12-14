import urllib.parse

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.http import HttpResponseRedirect
from django.utils.functional import SimpleLazyObject
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser
from rest_framework.permissions import IsAuthenticated

from accounts.authentication import is_browser_session
from accounts.aws_marketplace_utils import (
    LAUNCH_TOKEN_INVALID,
    AWSMarketplaceUserError,
    claim_launch_link,
    onboard_aws_customer,
    process_aws_launch_software,
    process_aws_onboarding,
    registration_token_ref,
)
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AWSMarketplaceLaunchClaimRequestSerializer,
    AWSMarketplaceLaunchClaimResponseSerializer,
    AWSMarketplaceSignupRequestSerializer,
    AWSMarketplaceSignupResponseSerializer,
)
from accounts.services.aws_marketplace import (
    AWSMarketplaceNotConfigured,
    AWSMarketplaceService,
)
from tfc.utils.api_contracts import validated_api_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_gm = GeneralMethods()
# Lazy: building boto3 clients at import costs ~8 MB RSS in every process
# and only AWS Marketplace deployments use them.
aws_marketplace_service = SimpleLazyObject(AWSMarketplaceService)
APP_URL = (
    f"https://{settings.APP_URL}"
    if settings.APP_URL
    else settings.BASE_URL.replace("http://", "https://")
)

AWS_MARKETPLACE_TOKEN_FORM_PARAMS = [
    openapi.Parameter(
        "x-amzn-marketplace-token",
        openapi.IN_FORM,
        type=openapi.TYPE_STRING,
        required=True,
    ),
    openapi.Parameter(
        "x-amzn-marketplace-product-id",
        openapi.IN_FORM,
        type=openapi.TYPE_STRING,
        required=False,
    ),
    openapi.Parameter(
        "x-amzn-marketplace-agreement-id",
        openapi.IN_FORM,
        type=openapi.TYPE_STRING,
        required=False,
    ),
]

# Messages accounts.aws_marketplace_utils raises for the caller to read. Any
# other exception text can carry tokens or addresses, so it gets fixed text.
_SIGNUP_ERRORS = frozenset(
    {
        "Invalid or expired onboarding token",
        "An account with this email already exists",
        "This AWS Marketplace customer already has an account",
    }
)


@swagger_auto_schema(
    method="post",
    manual_parameters=AWS_MARKETPLACE_TOKEN_FORM_PARAMS,
    responses={
        302: "Redirects to the Future AGI frontend.",
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
@api_view(["POST"])
@parser_classes([FormParser])
def aws_marketplace_verify_token(request):
    """
    Verify AWS Marketplace token and redirect to appropriate frontend URL
    This endpoint accepts application/x-www-form-urlencoded.
    """
    product_id: str | None = None
    try:
        content_type = request.content_type or ""

        if "application/x-www-form-urlencoded" not in content_type:
            return _gm.bad_request(
                "Content-Type must be application/x-www-form-urlencoded"
            )

        # Parse application/x-www-form-urlencoded body
        try:
            body_str = request.body.decode("utf-8")

            parsed_data = urllib.parse.parse_qs(body_str)

            registration_token = parsed_data.get("x-amzn-marketplace-token", [None])[0]
            product_id = parsed_data.get("x-amzn-marketplace-product-id", [None])[0]
            agreement_id = parsed_data.get("x-amzn-marketplace-agreement-id", [None])[0]

        except Exception as parse_error:
            logger.warning(
                "aws_marketplace_form_parse_failed",
                error_type=type(parse_error).__name__,
            )
            return _gm.bad_request("Invalid form data.")

        if not registration_token:
            return _gm.bad_request("Missing AWS Marketplace registration token")

        token_ref = registration_token_ref(registration_token)
        logger.info(
            "aws_marketplace_verify_token_received",
            token_ref=token_ref,
            product_id=product_id,
            agreement_id=agreement_id,
        )

        try:
            customer_identifier, customer_aws_account_id, product_code = (
                aws_marketplace_service.resolve_customer_token(registration_token)
            )
        except (
            BotoCoreError,
            ClientError,
            AWSMarketplaceNotConfigured,
            ValueError,
            KeyError,
            RuntimeError,
        ) as exc:
            # The error type only: AWS error text can repeat the request.
            logger.warning(
                "aws_marketplace_verify_token_resolve_failed",
                token_ref=token_ref,
                error_type=type(exc).__name__,
            )
            return _gm.bad_request(LAUNCH_TOKEN_INVALID)

        onboarding_token, has_user = onboard_aws_customer(
            customer_identifier,
            customer_aws_account_id,
            product_code,
            product_id,
            agreement_id,
        )

        action = "login" if has_user else "signup"

        logger.info(
            f"Token verification successful for customer {customer_identifier}, action: {action}"
        )

        if action == "signup":
            redirect_url = (
                f"{APP_URL}/auth/jwt/register?onboarding_token={onboarding_token}"
            )
        else:
            redirect_url = f"{APP_URL}/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop"

        return HttpResponseRedirect(redirect_url)

    except Exception as e:
        logger.error(
            "aws_marketplace_verify_token_failed",
            product_id=product_id,
            error_type=type(e).__name__,
        )
        return _gm.bad_request("Could not verify the marketplace registration.")


@swagger_auto_schema(
    method="post",
    request_body=AWSMarketplaceSignupRequestSerializer,
    responses={200: AWSMarketplaceSignupResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
    runtime_request_validation=True,
    runtime_response_validation=True,
)
@api_view(["POST"])
@validated_api_request(
    request_serializer=AWSMarketplaceSignupRequestSerializer,
    responses={200: AWSMarketplaceSignupResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
    reject_unknown_fields=True,
    document=False,
)
def aws_marketplace_signup(request):
    """
    Complete AWS Marketplace customer signup

    This endpoint is called after token verification to create a new user account
    for an AWS Marketplace customer.
    """
    try:
        data = request.validated_data
        onboarding_token = data["onboarding_token"]
        email = data["email"]
        full_name = data["full_name"]

        user_email = process_aws_onboarding(onboarding_token, email, full_name)

        response_data = {
            "message": "Account created successfully",
            "user_email": user_email,
        }

        return _gm.success_response(response_data)

    except AWSMarketplaceUserError as refusal:
        # A fixed message written in aws_marketplace_utils, not exception text.
        return _gm.bad_request(f"Signup failed: {refusal.user_message}")
    except Exception as e:
        logger.error("aws_marketplace_signup_failed", error_type=type(e).__name__)
        return _gm.bad_request("Could not complete the marketplace sign-up.")


@swagger_auto_schema(
    method="post",
    manual_parameters=AWS_MARKETPLACE_TOKEN_FORM_PARAMS,
    responses={
        200: "Successful requests redirect to the Future AGI frontend.",
        302: "Redirects to the Future AGI frontend.",
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
@api_view(["POST"])
@parser_classes([FormParser])
def aws_marketplace_launch_software(request):
    """
    Handle "Launch Software" action from AWS Marketplace

    A customer with no user yet goes to sign-up. An existing customer goes to
    the normal sign-in page with a single-use link code; this endpoint never
    signs anyone in and never revokes existing sessions.
    """
    try:
        registration_token = None
        try:
            body_str = request.body.decode("utf-8")
            parsed = urllib.parse.parse_qs(body_str)
            registration_token = parsed.get("x-amzn-marketplace-token", [None])[0]
        except Exception as parse_error:
            logger.warning(
                "aws_marketplace_form_parse_failed",
                error_type=type(parse_error).__name__,
            )
            return _gm.bad_request(LAUNCH_TOKEN_INVALID)

        if not registration_token:
            return _gm.bad_request("Missing AWS Marketplace registration token")

        logger.info(
            "aws_marketplace_launch_received",
            token_ref=registration_token_ref(registration_token),
        )

        response_data, error_message = process_aws_launch_software(registration_token)

        if error_message:
            return _gm.bad_request(error_message)

        if response_data and response_data.get("action") == "signup":
            onboarding_token = response_data.get("onboarding_token")
            redirect_url = (
                f"{APP_URL}/auth/jwt/register?onboarding_token={onboarding_token}"
            )
            return HttpResponseRedirect(redirect_url)

        # Existing customer: send the browser to the normal sign-in page with
        # a single-use link code. No session is created here; the code is
        # claimed by aws_marketplace_claim_launch once the user has signed in.
        # The code rides in the fragment, which the browser keeps out of the
        # page request, so server logs and service-worker caches never see it.
        query = urllib.parse.urlencode({"returnTo": "/dashboard/develop"})
        fragment = urllib.parse.urlencode(
            {"aws_link_code": (response_data or {}).get("link_code", "")}
        )
        return HttpResponseRedirect(f"{APP_URL}/auth/jwt/login?{query}#{fragment}")

    except Exception as e:
        logger.error("aws_marketplace_launch_failed", error_type=type(e).__name__)
        return _gm.bad_request("Could not complete the marketplace launch.")


LAUNCH_CLAIM_REFUSED_MESSAGE = "Could not link the AWS Marketplace subscription."


def _launch_claim_refused(_errors=None):
    return _gm.bad_request(LAUNCH_CLAIM_REFUSED_MESSAGE)


@swagger_auto_schema(
    method="post",
    request_body=AWSMarketplaceLaunchClaimRequestSerializer,
    responses={
        200: AWSMarketplaceLaunchClaimResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@validated_api_request(
    request_serializer=AWSMarketplaceLaunchClaimRequestSerializer,
    responses={
        200: AWSMarketplaceLaunchClaimResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
    reject_unknown_fields=True,
    validation_error_response=_launch_claim_refused,
    document=False,
)
def aws_marketplace_claim_launch(request):
    """
    Link an AWS Marketplace subscription to the signed-in user's organization.

    Takes the single-use code from the "Launch software" redirect. The code
    works once; every refusal (unknown, expired or used code, or a user who is
    not an active Owner of the organization) answers the same 400.
    """
    # Only a person's own signed-in browser session claims a code; an API key
    # is refused here, before the code is read, so the code stays unused.
    # Authentication refusals (401/403) never reach this view either.
    if not is_browser_session(request):
        return _launch_claim_refused()

    try:
        linked = claim_launch_link(
            request.validated_data["code"],
            request.user,
            getattr(request, "organization", None),
        )
    except Exception:
        logger.exception("aws_marketplace_claim_launch_failed")
        linked = False

    if not linked:
        return _launch_claim_refused()

    return _gm.success_response(
        {
            "message": "AWS Marketplace subscription linked",
            "linked": True,
        }
    )
