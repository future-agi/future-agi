import urllib.parse
from typing import cast

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.http import HttpResponseRedirect
from django.utils.functional import SimpleLazyObject
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.exceptions import ParseError, UnsupportedMediaType
from rest_framework.parsers import FormParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import is_browser_session
from accounts.aws_marketplace_utils import (
    LAUNCH_TOKEN_INVALID,
    AWSMarketplaceUserError,
    claim_launch_link,
    get_onboarding_session,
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
    AWSOnboardingExchangeRequestSerializer,
    AWSOnboardingExchangeResponseSerializer,
)
from accounts.services.aws_marketplace import (
    AWSMarketplaceNotConfigured,
    AWSMarketplaceService,
)
from accounts.services.aws_onboarding_attempt import (
    OnboardingAttemptBusy,
    issue_attempt,
    use_attempt,
)
from accounts.services.handoff_exchange import (
    KIND_AWS_ONBOARDING,
    HandoffRefused,
    OnboardingPayload,
    issue,
    redeem,
    redeem_with_deadline,
    restore,
)
from accounts.views.handoff_exchange import (
    HandoffRedeemView,
    HandoffRefusedResponseSerializer,
    _allowed_ui_origins,
    _normalize_origin,
    _refused,
)
from tfc.utils.api_contracts import validated_api_request, validated_request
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

SIGNUP_EMAIL_TAKEN = "An account with this email already exists"
SIGNUP_TERMINAL_REASONS = frozenset(
    {
        "Invalid or expired onboarding token",
        "This AWS Marketplace customer already has an account",
    }
)


class AWSOnboardingExchangeView(HandoffRedeemView):
    """Exchange a short-lived AWS onboarding redirect code for a body-only form attempt."""

    def handle_exception(self, exc):
        # Contract validation parses before post(); keep parser failures categorical.
        if isinstance(exc, (ParseError, UnsupportedMediaType)):
            return _refused()
        return super().handle_exception(exc)

    @validated_request(
        request_serializer=AWSOnboardingExchangeRequestSerializer,
        responses={
            200: AWSOnboardingExchangeResponseSerializer,
            400: HandoffRefusedResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=lambda _errors: _refused(),
        security=[],
    )
    def post(self, request):
        allowed_origins = _allowed_ui_origins(request)
        raw_origin = request.headers.get("Origin")
        origin = _normalize_origin(raw_origin) if isinstance(raw_origin, str) else None
        if not allowed_origins or origin is None or origin not in allowed_origins:
            return _refused()
        try:
            data = request.data
            if not isinstance(data, dict) or set(data) != {"code"}:
                return _refused()
            token = cast(OnboardingPayload, redeem(data["code"], KIND_AWS_ONBOARDING))[
                "onboarding_token"
            ]
            get_onboarding_session(token)
            attempt = issue_attempt(token)
        except (HandoffRefused, ValueError, ParseError, UnsupportedMediaType):
            return _refused()
        return Response({"onboarding_attempt": attempt})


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
            code = issue(KIND_AWS_ONBOARDING, {"onboarding_token": onboarding_token})
            redirect_url = f"{APP_URL}/auth/jwt/register?onboarding_token={code}"
        else:
            redirect_url = f"{APP_URL}/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop"

        response = HttpResponseRedirect(redirect_url)
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response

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
        capability = data["onboarding_token"]
        email = data["email"]
        full_name = data["full_name"]

        if capability.startswith("aws1_"):
            terminal_reason = None
            with use_attempt(capability) as onboarding_token:
                try:
                    get_onboarding_session(onboarding_token)
                except ValueError as exc:
                    raise HandoffRefused() from exc
                try:
                    user_email = process_aws_onboarding(
                        onboarding_token, email, full_name
                    )
                except ValueError as exc:
                    if str(exc) not in SIGNUP_TERMINAL_REASONS:
                        raise
                    terminal_reason = str(exc)
            if terminal_reason is not None:
                return _gm.bad_request(f"Signup failed: {terminal_reason}")
        else:
            try:
                payload, expires_at = redeem_with_deadline(
                    capability, KIND_AWS_ONBOARDING
                )
            except HandoffRefused:
                user_email = process_aws_onboarding(capability, email, full_name)
            else:
                try:
                    user_email = process_aws_onboarding(
                        cast(OnboardingPayload, payload)["onboarding_token"],
                        email,
                        full_name,
                    )
                except ValueError as exc:
                    if str(exc) not in SIGNUP_TERMINAL_REASONS:
                        restore(capability, KIND_AWS_ONBOARDING, payload, expires_at)
                    raise

        response_data = {
            "message": "Account created successfully",
            "user_email": user_email,
        }

        return _gm.success_response(response_data)

    except OnboardingAttemptBusy:
        return _gm.bad_request(
            "Signup is already in progress. Please try again shortly."
        )
    except HandoffRefused:
        return _gm.bad_request("Signup failed: Invalid or expired onboarding token")
    except AWSMarketplaceUserError as refusal:
        # A fixed message written in aws_marketplace_utils, not exception text.
        return _gm.bad_request(f"Signup failed: {refusal.user_message}")
    except ValueError as refusal:
        if str(refusal) in _SIGNUP_ERRORS:
            return _gm.bad_request(f"Signup failed: {refusal}")
        logger.error("aws_marketplace_signup_failed", error_type=type(refusal).__name__)
        return _gm.bad_request("Could not complete the marketplace sign-up.")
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
            if not onboarding_token:
                return _gm.bad_request("Could not complete the marketplace launch.")
            code = issue(KIND_AWS_ONBOARDING, {"onboarding_token": onboarding_token})
            redirect_url = f"{APP_URL}/auth/jwt/register?onboarding_token={code}"
            response = HttpResponseRedirect(redirect_url)
            response["Cache-Control"] = "no-store"
            response["Referrer-Policy"] = "no-referrer"
            return response

        # Existing customer: send the browser to the normal sign-in page with
        # a single-use link code. No session is created here; the code is
        # claimed by aws_marketplace_claim_launch once the user has signed in.
        # The code rides in the fragment, which the browser keeps out of the
        # page request, so server logs and service-worker caches never see it.
        query = urllib.parse.urlencode({"returnTo": "/dashboard/develop"})
        fragment = urllib.parse.urlencode(
            {"aws_link_code": (response_data or {}).get("link_code", "")}
        )
        response = HttpResponseRedirect(f"{APP_URL}/auth/jwt/login?{query}#{fragment}")
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response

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
