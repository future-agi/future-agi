# views.py
import time
from datetime import timedelta
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings as django_settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView

from accounts.authentication import (
    INFRASTRUCTURE_ERRORS,
    access_token_cache_digest,
    decrypt_message,
    generate_encrypted_message,
    login_service_unavailable_result,
)
from accounts.middleware.refresh_cookie import cookie_refresh_token
from accounts.middleware.require_2fa import org_2fa_grace_end
from accounts.models import User
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    AuthToken,
    AuthTokenType,
)
from accounts.models.waitlist import WaitlistEntry
from accounts.models.workspace import OrganizationRoles, Workspace, WorkspaceMembership
from accounts.serializers import UserSerializer
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AccountsAccessTokenResponseSerializer,
    AccountsErrorResponseSerializer,
    AccountsTokenPairResponseSerializer,
    LoginRequestSerializer,
    TokenRefreshRequestSerializer,
    UserChecksResponseSerializer,
    UserInfoResponseSerializer,
    UserOnboardingResponseSerializer,
    UserOnboardingSaveResponseSerializer,
)
from accounts.serializers.user import UserOnboardingSerializer
from accounts.services.auth_security_rate import (
    account_attempt_keys,
    account_failure_limit,
    login_attempt_keys,
    peer_signin_failure_count,
    record_login_failure,
    record_peer_signin_failure,
    release_account_attempt,
    reserve_account_attempt,
)
from accounts.services.organization_access import (
    select_login_membership as _select_login_membership,
)
from accounts.services.signin_unlock import (
    consume_owner_signin_pass,
    has_owner_signin_pass,
    request_signin_unlock,
)
from accounts.services.simulate_access import restrict_simulate_to_environments
from accounts.services.token_service import (
    CredentialStateChanged,
    invalidate_password_reset_tokens,
    issue_tokens,
    lock_current_user,
)
from accounts.throttles import TokenRefreshRateThrottle

# from accounts.user_onboard import upload_demo_dataset
from accounts.utils import record_hubspot_login
from accounts.views.signup import verify_recaptcha
from accounts.waitlist import services as waitlist_services
from analytics.utils import (
    MixpanelEvents,
    MixpanelModes,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from tfc.utils.api_contracts import validated_api_request, validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.base_viewset import has_no_workspace_access
from tfc.utils.client_ip import get_auth_peer
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.project import Project, ProjectSourceChoices

logger = structlog.get_logger(__name__)


def _hash_unknown_account_password(password):
    """Hash the submitted password for an address with no account, as a real
    check would, so every case does the same work: one hash."""
    make_password(password)


@transaction.atomic
def _finish_password_step(user, remember_me):
    # A reset takes this same lock before invalidating outstanding challenges.
    # Decide which credential to issue only after the password snapshot matches.
    user = lock_current_user(user)
    if user.has_2fa_enabled:
        from accounts.services.two_factor_challenge import create_challenge

        # A user without a TOTP device reads as None: the reverse accessor's
        # DoesNotExist is also an AttributeError.
        device = getattr(user, "totp_device", None)
        methods = ["totp"] if device is not None and device.confirmed else []
        if user.webauthn_credentials.exists():
            methods.append("passkey")
        methods.append("recovery")
        result = {
            "requires_two_factor": True,
            "challenge_token": create_challenge(user, methods),
            "methods": methods,
        }
    else:
        # The password was checked by the caller of this step.
        result = issue_tokens(user, interactive=True)
    from accounts.views.signup import record_confirmed_signup_domain

    record_confirmed_signup_domain(user)
    try:
        with transaction.atomic():
            user.update_config(remember_me=remember_me)
    except Exception:
        logger.exception("login_config_save_failed", user_id=str(user.pk))
    return result


class CustomTokenObtainPairView(TokenObtainPairView):
    _gm = GeneralMethods()

    def _account_blocked(self, seconds_left):
        """The answer to a sign-in while the account, or this peer for it, is
        blocked for ``seconds_left`` more seconds."""
        return self._gm.bad_request(
            {
                "error": (
                    "Account temporarily blocked. "
                    f"Please try again in {int(seconds_left / 60)} minutes."
                ),
                "error_code": "LOGIN_ACCOUNT_BLOCKED",
                "blocked": True,
                "block_time_remaining": int(seconds_left),
            }
        )

    def _failed_credentials(self, email, client_ip, account_failures):
        # Counted for this peer and email. ``account_failures`` is the account
        # count with this attempt in it, reserved before the password check
        # and kept as this failure, so more peers cannot add guesses on one
        # account. An email with no account is counted the same way. A
        # verified password clears this peer's count and the account count.
        failures = record_login_failure(email, client_ip)
        record_peer_signin_failure(client_ip)
        remaining = django_settings.MAX_LOGIN_ATTEMPTS - failures
        # Only this peer's count is reported: the account count includes others.
        account_blocked = account_failures >= account_failure_limit()
        if remaining <= 0 or account_blocked:
            timeout = django_settings.FAILED_ATTEMPTS_TIMEOUT
            expires = time.time() + timeout
            block = {"blocked": True, "expiry": expires}
            if remaining <= 0:
                _, block_key = login_attempt_keys(email, client_ip)
                cache.set(block_key, block, timeout)
            if account_blocked:
                _, account_block_key = account_attempt_keys(email)
                cache.set(account_block_key, block, timeout)
                try:
                    request_signin_unlock(email)
                except Exception:
                    logger.exception("signin_unlock_email_failed")
            return self._gm.bad_request(
                {
                    "error": (
                        "Too many failed login attempts. Account blocked for 1 hour."
                    ),
                    "error_code": "LOGIN_TOO_MANY_ATTEMPTS",
                    "blocked": True,
                    "block_time": timeout,
                }
            )
        return self._gm.bad_request(
            {
                "error": "Invalid credentials",
                "error_code": "LOGIN_INVALID_CREDENTIALS",
            }
        )

    @validated_request(
        request_serializer=LoginRequestSerializer,
        responses={
            200: AccountsTokenPairResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
            503: AccountsErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        # Log lines name the account by id, never by address.
        account_id = "unknown account"
        # The email of the account attempt this request reserved, until a wrong
        # password keeps it as a failure or a verified password settles it.
        reserved_for = None
        try:
            validated_data = request.validated_data
            raw_email = validated_data["email"]
            email = raw_email.lower()
            remember_me = validated_data.get("remember_me", False)
            client_ip = get_auth_peer(request)

            # Check if user is blocked: for this peer, or for every peer.
            # A verified mailbox owner who redeemed a one-time unlock link gets
            # a single-use pass for this peer while the account-wide block
            # remains in force for all other peers. Peek before reCAPTCHA so a
            # failed reCAPTCHA check never burns the single-use pass.
            attempts_key, block_key = login_attempt_keys(email, client_ip)
            account_attempts_key, account_block_key = account_attempt_keys(email)
            blocks = [cache.get(key) for key in (block_key, account_block_key)]
            block_expiry = max((b.get("expiry", 0) for b in blocks if b), default=0)
            block_active = bool(block_expiry and time.time() < block_expiry)
            if block_active and not has_owner_signin_pass(email, client_ip):
                return self._account_blocked(block_expiry - time.time())

            # Recaptcha verification
            recaptcha_token = validated_data.get("recaptcha_response", "")
            if not verify_recaptcha(recaptcha_token, action="login"):
                logger.warning("login_recaptcha_failed")
                return self._gm.bad_request(
                    {
                        "error": "reCAPTCHA verification failed",
                        "error_code": "LOGIN_RECAPTCHA_FAILED",
                    }
                )

            used_owner_pass = False
            if block_active:
                if consume_owner_signin_pass(email, client_ip):
                    used_owner_pass = True
                else:
                    return self._account_blocked(block_expiry - time.time())

            # One attempt from the account count of the email, every peer's
            # together, reserved before the lookup and the password check.
            # Past the account's limit the sign-in is answered as blocked and
            # no password is checked (unless this peer claimed an owner pass).
            account_failures = reserve_account_attempt(email)
            if account_failures is None:
                if used_owner_pass or consume_owner_signin_pass(email, client_ip):
                    used_owner_pass = True
                    account_failures = account_failure_limit()
                else:
                    try:
                        request_signin_unlock(email)
                    except Exception:
                        logger.exception("signin_unlock_email_failed")
                    return self._account_blocked(
                        django_settings.FAILED_ATTEMPTS_TIMEOUT
                    )
            else:
                reserved_for = email

            try:
                # Query without an is_active filter: a deactivated account is
                # reported only once its password has been verified.
                from accounts.services.invite_identity import resolve_account_by_email

                user = resolve_account_by_email(raw_email)
                account_id = str(user.id)
            except User.DoesNotExist:
                _hash_unknown_account_password(validated_data["password"])
                # The reserved attempt stays in the account count as this
                # failure.
                reserved_for = None
                return self._failed_credentials(email, client_ip, account_failures)

            # --- Password check (must come before any token issuance) ---
            password_entered = validated_data["password"]
            if not check_password(password_entered, user.password):
                # The reserved attempt stays in the account count as this
                # failure.
                reserved_for = None
                return self._failed_credentials(email, client_ip, account_failures)

            # The account state is reported, and settings saved, only after the
            # password has been verified, so every account answers a wrong
            # password the same way.
            if not user.is_active:
                # A verified password is no failed guess: its attempt is given
                # back.
                reserved_for = None
                release_account_attempt(email)
                logger.warning("login_deactivated_user", user_id=account_id)
                return self._gm.bad_request(
                    {
                        "error": "Account deactivated",
                        "error_code": "LOGIN_ACCOUNT_DEACTIVATED",
                        "message": "Your account has been deactivated. Please contact your organization admin.",
                    }
                )

            try:
                # Starts the two-factor challenge or issues the token pair,
                # then saves remember_me.
                tokens = _finish_password_step(user, remember_me)
            except CredentialStateChanged:
                # The password matched the one it was checked against: its
                # attempt is given back.
                reserved_for = None
                release_account_attempt(email)
                return self._gm.bad_request(
                    {
                        "error": "Credentials changed; sign in again.",
                        "error_code": "LOGIN_INVALID_CREDENTIALS",
                    }
                )

            # A verified password clears this peer's attempts and block, and the
            # account's attempts, for a two-factor challenge and a plain sign-in
            # alike.
            prior_account_peer_failures = int(cache.get(attempts_key) or 0)
            cache.delete_many([block_key, attempts_key, account_attempts_key])
            prior_source_failures = max(
                prior_account_peer_failures,
                peer_signin_failure_count(
                    client_ip,
                    reserved=bool(getattr(request, "_auth_admission_reserved", False)),
                ),
            )
            if prior_source_failures > 0:
                import hashlib

                logger.info(
                    "signin_verified_after_source_failures",
                    account_ref=hashlib.sha256(str(user.id).encode()).hexdigest()[:16],
                    prior_failures=prior_source_failures,
                    requires_two_factor=bool(tokens.get("requires_two_factor")),
                )
            reserved_for = None
            if tokens.get("requires_two_factor"):
                return Response(tokens, status=status.HTTP_200_OK)

            invalidate_password_reset_tokens(user)

            _first_active_membership = _select_login_membership(user)

            # If user has no active org membership, signal frontend for org setup
            if not _first_active_membership:
                return Response(
                    {
                        **tokens,
                        "requires_org_setup": True,
                        "message": "You are not part of any organization.",
                    },
                    status=status.HTTP_200_OK,
                )

            _login_org = _first_active_membership.organization
            user.update_config(
                selected_organization_id=str(_login_org.id),
                currentOrganizationId=str(_login_org.id),
            )

            # Signing in to an organization accepts every invite to it still
            # pending for this address, an expired one too, and records the
            # account that accepted them. The token pair above accepted only
            # the unexpired invites.
            from accounts.models.organization_invite import (
                InviteStatus,
                OrganizationInvite,
            )

            OrganizationInvite.pending_for(user).filter(organization=_login_org).update(
                status=InviteStatus.ACCEPTED, accepted_by=user
            )

            response = Response(tokens, status=status.HTTP_200_OK)

            try:
                new_org = _login_org.is_new
                if new_org:
                    if _first_active_membership.role != OrganizationRoles.OWNER.value:
                        new_org = False
                response.data["new_org"] = new_org  # Add the extra key
            except Exception:
                logger.exception("login_new_org_flag_failed", user_id=str(user.id))

            # No-op without HUBSPOT_API_TOKEN; otherwise runs off the request
            # path, so HubSpot can never slow down or fail a login.
            record_hubspot_login(user)
            from accounts.utils import retry_pending_invite_acceptance_reporting

            retry_pending_invite_acceptance_reporting(user)

            properties = get_mixpanel_properties(
                user=user, mode=MixpanelModes.EMAIL.value
            )
            track_mixpanel_event(MixpanelEvents.LOGIN_CLICK.value, properties)

            # Self-hosted customer analytics uses the same explicit auth
            # boundary as PostHog: queue a content-free journey event and
            # never let telemetry affect login success.
            try:
                from tfc.deployment_telemetry.events import record_event

                record_event(
                    "user_logged_in",
                    actor_type="human_user",
                    actor_id=user.id,
                    source="web",
                    organization_id=_login_org.id,
                )
            except Exception:
                logger.debug("deployment_telemetry_login_event_failed", exc_info=True)

            return response

        except INFRASTRUCTURE_ERRORS as exc:
            # No failure is counted, and the account attempt this request
            # reserved is given back. The store may be what is down: a failed
            # give-back is only logged.
            logger.exception(
                "login_infrastructure_unavailable",
                user_id=account_id,
                error_type=type(exc).__name__,
            )
            if reserved_for is not None:
                release_account_attempt(reserved_for)
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                login_service_unavailable_result(),
            )

        except Exception:
            # Log the full traceback so masked login errors are debuggable.
            # Previously this returned "Invalid credentials" for every
            # exception, hiding the real cause (TH-3463).
            email = request.data.get("email", "").lower()
            logger.exception("login_unexpected_error", user_id=account_id)
            # The account attempt this request reserved is given back.
            if reserved_for is not None:
                release_account_attempt(reserved_for)

            return self._gm.bad_request(
                {
                    "error": "Login failed",
                    "error_code": "LOGIN_UNEXPECTED_ERROR",
                    "message": "An unexpected error occurred. Please try again.",
                }
            )


class CustomTokenRefreshView(APIView):
    _gm = GeneralMethods()
    permission_classes = [AllowAny]
    throttle_classes = [TokenRefreshRateThrottle]

    @validated_request(
        request_serializer=TokenRefreshRequestSerializer,
        responses={
            200: AccountsAccessTokenResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
            503: AccountsErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_data
            # Refresh is authenticated by the refresh token itself; legacy
            # recaptcha_response fields are accepted by the serializer and ignored.

            # The web app's refresh token is in the fi_refresh cookie, which
            # accounts/middleware/refresh_cookie.py reads; other clients send it.
            encrypted_refresh_token = validated_data.get(
                "refresh"
            ) or cookie_refresh_token(request)
            if not encrypted_refresh_token:
                return self._gm.bad_request("Refresh token is required.")

            try:
                decrypted = decrypt_message(encrypted_refresh_token)
                user_id = UUID(decrypted["user_id"])
                token_id = UUID(decrypted["id"])
            except (
                AuthenticationFailed,
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
            ):
                return self._gm.bad_request("Invalid token.")

            token_cache_key = f"refresh_token_{token_id}"
            # The refresh row stays locked until the new access row commits. A
            # logout or password reset retiring it either runs first (and this
            # refresh is refused) or waits for this commit; a password reset
            # then also retires the new access row.
            with transaction.atomic():
                # Match reset and pair issuance: user first, then token rows.
                user = (
                    User.objects.select_for_update(no_key=True)
                    .filter(pk=user_id, is_active=True)
                    .first()
                )
                if user is None:
                    return self._gm.bad_request("User is inactive or not found.")
                refresh_token_obj = (
                    AuthToken.objects.select_for_update()
                    .filter(
                        id=token_id,
                        user=user,
                        auth_type=AuthTokenType.REFRESH.value,
                        is_active=True,
                    )
                    .first()
                )
                if refresh_token_obj is None:
                    return self._gm.bad_request("Invalid token.")

                # Check if refresh token is older than 30 days
                token_time = (
                    refresh_token_obj.created_at
                    if hasattr(refresh_token_obj, "created_at")
                    else refresh_token_obj.last_used_at
                )
                if not token_time:
                    return self._gm.bad_request("Invalid token.")
                if timezone.now() - token_time > timedelta(days=30):
                    # Deactivate the used refresh token (rotation)
                    AuthToken.objects.filter(
                        id=token_id, auth_type=AuthTokenType.REFRESH.value
                    ).update(is_active=False)
                    cache.delete(token_cache_key)
                    return self._gm.bad_request(
                        {"error": "Refresh token expired or invalid."}
                    )

                # Create new access token. It keeps the refresh token's
                # origin, so a support session stays one after a refresh.
                new_access_token = AuthToken.objects.create(
                    user=user,
                    auth_type=AuthTokenType.ACCESS.value,
                    auth_origin=refresh_token_obj.auth_origin,
                    refresh_family=(
                        refresh_token_obj.refresh_family or refresh_token_obj.id
                    ),
                    last_used_at=timezone.now(),
                    is_active=True,
                )
            new_access_token_encrypted = generate_encrypted_message(
                {
                    "user_id": str(user.id),
                    "id": str(new_access_token.id),
                    "refresh_id": str(refresh_token_obj.id),
                }
            )
            cache.set(
                f"access_token_{str(new_access_token.id)}",
                {
                    "token_digest": access_token_cache_digest(
                        new_access_token_encrypted
                    ),
                    "user": user,
                },
                timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
            )

            return Response(
                {
                    "access": new_access_token_encrypted,
                },
                status=status.HTTP_200_OK,
            )

        except Exception:
            logger.exception("token_refresh_unavailable")
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                {
                    "error": "Token refresh temporarily unavailable.",
                    "error_code": "REFRESH_SERVICE_UNAVAILABLE",
                },
            )


def _profile_membership(request, user):
    from accounts.models.organization_membership import OrganizationMembership

    memberships = OrganizationMembership.no_workspace_objects.filter(
        user=user, is_active=True
    ).select_related("organization")
    org = getattr(request, "organization", None)
    if org is not None:
        selected = memberships.filter(organization=org).first()
        if selected:
            return selected
    elif hasattr(request, "organization"):
        return None
    if getattr(request, "auth_scope", None) or getattr(request, "org_api_key", None):
        return None
    return memberships.order_by("created_at", "pk").first()


def _user_info_response(data: dict) -> Response:
    from tfc.middleware.jwt_auth import WS_AUTH_UID_CAPABILITY_HEADER

    response = Response(data)
    response[WS_AUTH_UID_CAPABILITY_HEADER] = "1"
    return response


@swagger_auto_schema(
    method="get",
    responses={200: UserInfoResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_user_info(request):
    try:
        user = User.objects.get(id=request.user.id)
    except User.DoesNotExist:
        return Response(
            build_error_envelope(
                "User not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            ),
            status=status.HTTP_404_NOT_FOUND,
        )

    remember_me = user.config.get("remember_me", False)
    membership = _profile_membership(request, user)
    current_org = membership.organization if membership else None
    # Serialize the resolved profile, not the historical foreign key. This
    # instance is local to this read; neither field is written back.
    user.organization = current_org
    if membership is None:
        user.organization_role = None
    elif membership.level is not None:
        from tfc.constants.levels import Level

        user.organization_role = Level.LEVEL_TO_ORG_STRING.get(
            membership.level_or_legacy, membership.role
        )
    else:
        user.organization_role = membership.role
    user_serializer = UserSerializer(user)
    get_started_completed = bool(membership) and (
        user.invited_by_id is not None
        or all(
            get_user_checks(
                user,
                organization=current_org,
                workspace=getattr(request, "workspace", None),
            ).values()
        )
    )
    # Role/goals onboarding: both role and at least one goal required.
    # Falls back to legacy config storage for users predating the model fields.
    onboarding_completed = (bool(user.role) and bool(user.goals)) or user.config.get(
        "onboarding", {}
    ).get("completed", False)
    data = user_serializer.data
    if data["goals"] is None:
        data["goals"] = []
    data["remember_me"] = remember_me
    data["get_started_completed"] = get_started_completed
    data["onboarding_completed"] = onboarding_completed

    # Launch waitlist state; read from the DB on every call, never from the token.
    data["waitlist_status"] = waitlist_services.waitlist_status(current_org)
    data["profiling_step"] = waitlist_services.profiling_step(user, current_org)
    data["org_setup_pending"] = waitlist_services.org_setup_pending(user, current_org)
    # Handle org-less users (removed from their org)
    if not current_org:
        data["ws_enabled"] = False
        data["requires_org_setup"] = True
        data["default_workspace_id"] = None
        data["default_workspace_name"] = None
        data["default_workspace_display_name"] = None
        data["default_workspace_role"] = None
        data["org_level"] = None
        data["ws_level"] = None
        data["effective_level"] = None
        data["restrict_simulate_to_environments"] = False
        return _user_info_response(data)

    # Override the serialized organization with the resolved current org
    # (UserSerializer always serializes user.organization FK which may differ
    # from the currently-selected org in a multi-org setup)
    data["organization"] = {
        "id": str(current_org.id),
        "name": current_org.name,
        "display_name": current_org.display_name,
        "ws_enabled": current_org.ws_enabled,
    }
    data["restrict_simulate_to_environments"] = restrict_simulate_to_environments(
        current_org
    )

    current_org_role = membership.role

    data["ws_enabled"] = current_org.ws_enabled

    # Helper function to determine workspace role based on hierarchy
    def get_effective_workspace_role(org_role, workspace_role):
        """Determine the effective role showing org-level roles take precedence"""
        from tfc.constants.levels import Level
        from tfc.constants.roles import RoleMapping, RolePermissions

        # If org role is superior (global access), use that
        if org_role in RolePermissions.GLOBAL_ACCESS_ROLES:
            return org_role

        # Otherwise use workspace role if available, or map org role
        if workspace_role:
            return Level.normalize_ws_role(workspace_role)
        else:
            return str(RoleMapping.get_workspace_role(org_role))

    # Explicit authenticated workspace selection also applies to API-key clients.
    selected_workspace = getattr(request, "workspace", None)
    current_workspace_id = (
        selected_workspace.id
        if selected_workspace is not None
        else user.config.get("currentWorkspaceId")
        or user.config.get("defaultWorkspaceId")
    )

    if has_no_workspace_access(request):
        # Authentication resolved no workspace for this caller (below
        # organization Admin, with no seat in a workspace of the organization),
        # so none is named, not even the organization's default workspace.
        data["default_workspace_id"] = None
        data["default_workspace_name"] = None
        data["default_workspace_display_name"] = None
        data["default_workspace_role"] = None
    elif current_workspace_id:
        try:
            current_workspace = Workspace.objects.get(
                id=current_workspace_id, organization=current_org, is_active=True
            )
            if not user.can_access_workspace(current_workspace):
                raise Workspace.DoesNotExist
            data["default_workspace_id"] = str(current_workspace.id)
            data["default_workspace_name"] = current_workspace.name
            data["default_workspace_display_name"] = (
                current_workspace.display_name or current_workspace.name
            )

            # Get user's role in current workspace
            try:
                workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=current_workspace, user=user, is_active=True
                )
                workspace_role = workspace_membership.role
            except WorkspaceMembership.DoesNotExist:
                workspace_role = None

            # Determine effective role based on hierarchy
            data["default_workspace_role"] = get_effective_workspace_role(
                current_org_role, workspace_role
            )

        except Workspace.DoesNotExist:
            # Fallback to an accessible workspace if the pinned workspace was removed.
            fallback_workspace = None
            try:
                default_workspace = Workspace.objects.get(
                    organization=current_org, is_default=True, is_active=True
                )
                if user.can_access_workspace(default_workspace):
                    fallback_workspace = default_workspace
            except Workspace.DoesNotExist:
                pass

            if fallback_workspace is None:
                for ws_mem in (
                    WorkspaceMembership.no_workspace_objects.filter(
                        user=user,
                        workspace__organization=current_org,
                        workspace__is_active=True,
                        workspace__deleted=False,
                        is_active=True,
                    )
                    .select_related("workspace")
                    .order_by("pk")
                ):
                    if user.can_access_workspace(ws_mem.workspace):
                        fallback_workspace = ws_mem.workspace
                        break

            if fallback_workspace is not None:
                data["default_workspace_id"] = str(fallback_workspace.id)
                data["default_workspace_name"] = fallback_workspace.name
                data["default_workspace_display_name"] = (
                    fallback_workspace.display_name or fallback_workspace.name
                )

                try:
                    workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                        workspace=fallback_workspace, user=user, is_active=True
                    )
                    workspace_role = workspace_membership.role
                except WorkspaceMembership.DoesNotExist:
                    workspace_role = None

                data["default_workspace_role"] = get_effective_workspace_role(
                    current_org_role, workspace_role
                )
            else:
                data["default_workspace_id"] = None
                data["default_workspace_name"] = None
                data["default_workspace_display_name"] = None
                data["default_workspace_role"] = None
    else:
        # No current workspace set — prefer a workspace the user actually
        # has membership in, falling back to the org's default workspace.
        _user_ws_mem = (
            WorkspaceMembership.no_workspace_objects.filter(
                user=user,
                workspace__organization=current_org,
                workspace__is_active=True,
                is_active=True,
            )
            .select_related("workspace")
            .first()
        )
        _fallback_ws = _user_ws_mem.workspace if _user_ws_mem else None

        if _fallback_ws is None and user.has_global_workspace_access(current_org):
            # Global roles may use the default without a workspace membership.
            try:
                _fallback_ws = Workspace.objects.get(
                    organization=current_org, is_default=True, is_active=True
                )
            except Workspace.DoesNotExist:
                _fallback_ws = None

        if _fallback_ws:
            data["default_workspace_id"] = str(_fallback_ws.id)
            data["default_workspace_name"] = _fallback_ws.name
            data["default_workspace_display_name"] = (
                _fallback_ws.display_name or _fallback_ws.name
            )

            # Get user's role in this workspace
            try:
                workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=_fallback_ws, user=user, is_active=True
                )
                workspace_role = workspace_membership.role
            except WorkspaceMembership.DoesNotExist:
                workspace_role = None

            data["default_workspace_role"] = get_effective_workspace_role(
                current_org_role, workspace_role
            )
        else:
            data["default_workspace_id"] = None
            data["default_workspace_name"] = None
            data["default_workspace_display_name"] = None
            data["default_workspace_role"] = None

    # Add integer RBAC levels alongside existing string roles
    try:
        from tfc.permissions.utils import get_effective_workspace_level

        data["org_level"] = membership.level_or_legacy
        ws_id = data.get("default_workspace_id")
        if ws_id:
            data["ws_level"] = get_effective_workspace_level(user, ws_id)
        else:
            data["ws_level"] = None

        if data.get("org_level") is not None and data.get("ws_level") is not None:
            data["effective_level"] = max(data["org_level"], data["ws_level"])
        else:
            data["effective_level"] = data.get("org_level") or data.get("ws_level")
    except Exception:
        data["org_level"] = None
        data["ws_level"] = None
        data["effective_level"] = None

    # 2FA status
    data["has_2fa_enabled"] = user.has_2fa_enabled
    try:
        has_totp = user.totp_device.confirmed
    except Exception:
        has_totp = False
    data["two_factor_methods"] = {
        "totp": has_totp,
        "passkey": user.webauthn_credentials.exists(),
    }

    # Org 2FA enforcement info
    if (
        current_org
        and getattr(current_org, "require_2fa", False)
        and not user.has_2fa_enabled
    ):
        data["org_2fa_required"] = True
        grace_end = org_2fa_grace_end(current_org)
        if grace_end is not None:
            data["org_2fa_grace_ends_at"] = grace_end.isoformat()

    return _user_info_response(data)


def _workspace_scope_q(workspace, *, relation_prefix="", organization_id=None):
    if not workspace:
        return Q()

    workspace_field = f"{relation_prefix}workspace"
    if not getattr(workspace, "is_default", False):
        return Q(**{workspace_field: workspace})

    q = Q(**{workspace_field: workspace}) | Q(
        **{
            f"{workspace_field}__is_default": True,
            f"{workspace_field}__organization_id": workspace.organization_id,
        }
    )
    if organization_id:
        organization_field = f"{relation_prefix}organization_id"
        q |= Q(
            **{
                f"{workspace_field}__isnull": True,
                organization_field: organization_id,
            }
        )
    return q


def _workspace_scope_queryset(
    queryset, workspace, *, relation_prefix="", organization_id=None
):
    if not workspace:
        return queryset
    return queryset.filter(
        _workspace_scope_q(
            workspace,
            relation_prefix=relation_prefix,
            organization_id=organization_id,
        )
    )


_CHECK_NAMES = ("keys", "dataset", "evaluation", "experiment", "observe", "invite")


def _is_usable_provider_api_key(row) -> bool:
    if row.auth_failed_at is not None or (row.auth_error_class or "").strip():
        return False
    provider = (row.provider or "").strip().lower()
    if not provider:
        return False
    from model_hub.utils.custom_model_credentials import (
        custom_model_credential_error,
        disallowed_credential_fields,
        plain_key_credential_error,
    )

    try:
        if row.key:
            actual_key = row.actual_key
            return (
                isinstance(actual_key, str)
                and plain_key_credential_error(provider, actual_key) is None
            )
        actual_json = row.actual_json
        if isinstance(actual_json, dict) and actual_json:
            if disallowed_credential_fields(actual_json):
                return False
            return custom_model_credential_error(provider, actual_json) is None
    except (ValueError, TypeError, RuntimeError):
        return False
    return False


def _effective_provider_api_keys(rows, workspace) -> dict[str, Any]:
    """Resolve one effective ApiKey per provider with workspace rows shadowing org rows."""
    workspace_pk = getattr(workspace, "pk", None)

    def _scope_rank(row) -> int:
        if workspace_pk is not None and row.workspace_id == workspace_pk:
            return 0
        if row.workspace_id is not None:
            return 1
        return 2

    effective: dict[str, Any] = {}
    for row in sorted(rows, key=_scope_rank):
        provider = (row.provider or "").strip().lower()
        if provider and provider not in effective:
            effective[provider] = row
    return effective


def _is_usable_gateway_credential(
    cred, shadowed_providers: frozenset[str] = frozenset()
) -> bool:
    raw = getattr(cred, "encrypted_credentials", None)
    if not raw:
        return False
    raw_bytes = bytes(raw)
    if not raw_bytes.strip():
        return False
    extra = cred.extra_config if isinstance(cred.extra_config, dict) else {}
    if (
        extra.get("auth_rejected")
        or extra.get("auth_failed_at")
        or (
            isinstance(extra.get("auth_error_class"), str)
            and extra["auth_error_class"].strip()
        )
    ):
        return False
    try:
        from integrations.services.credentials import CredentialManager

        decrypted = CredentialManager.decrypt(raw_bytes)
    except (ImportError, ValueError, TypeError, RuntimeError):
        return False
    if not isinstance(decrypted, dict) or not decrypted:
        return False
    from model_hub.services.gateway_provider_keys import (
        _GATEWAY_TO_MODEL_HUB_PROVIDERS,
        _canonical_gateway_name,
        _usable_model_hub_credential,
    )

    gw_name = _canonical_gateway_name(getattr(cred, "provider_name", ""))
    if not gw_name:
        return False
    for mh_provider in _GATEWAY_TO_MODEL_HUB_PROVIDERS.get(gw_name, (gw_name,)):
        if mh_provider in shadowed_providers:
            continue
        try:
            plain_key, config_json = _usable_model_hub_credential(
                mh_provider, cred, decrypted
            )
        except (ValueError, TypeError, AttributeError):
            continue
        if plain_key or config_json:
            return True
    return False


def _effective_gateway_credentials(rows, workspace) -> dict[str, Any]:
    """Resolve one effective gateway credential per provider (workspace wins over org)."""
    from model_hub.services.gateway_provider_keys import _canonical_gateway_name

    workspace_pk = getattr(workspace, "pk", None)

    def _scope_rank(cred) -> int:
        if workspace_pk is not None and cred.workspace_id == workspace_pk:
            return 0
        if cred.workspace_id is not None:
            return 1
        return 2

    effective: dict[str, Any] = {}
    for cred in sorted(rows, key=_scope_rank):
        gw_name = _canonical_gateway_name(getattr(cred, "provider_name", ""))
        if gw_name and gw_name not in effective:
            effective[gw_name] = cred
    return effective


def _is_usable_custom_model(row) -> bool:
    """A model card alone does not prove that the model has credentials."""
    from agentcc.serializers.provider_credential import masked_value_error
    from agentcc.services.credential_manager import is_secret_name
    from model_hub.models.choices import LiteLlmModelProvider
    from model_hub.utils.custom_model_credentials import (
        api_base_url_error,
        api_key_is_json_text,
        custom_model_credential_error,
        disallowed_credential_fields,
        is_filled_secret,
        openai_base_url_is_misspelled,
    )
    from model_hub.utils.model_endpoints import (
        normalize_custom_model_config,
        submitted_config_not_valid,
    )

    provider = (row.provider or "").strip().lower()
    try:
        config = row.actual_json
        if (
            not isinstance(config, dict)
            or not config
            or disallowed_credential_fields(config)
            or submitted_config_not_valid(config, provider=provider)
            or api_key_is_json_text(config)
            or openai_base_url_is_misspelled(provider, config)
        ):
            return False

        # Reject saved display masks, including nested service accounts and
        # HTTP headers. A nonempty string alone would pass provider validation.
        placeholders = {"placeholder", "[redacted]", "your_api_key"}
        for layer in (config, config.get("config_json"), config.get("headers")):
            if not isinstance(layer, dict):
                continue
            if masked_value_error(layer) or any(
                "***" in value
                or "•••" in value
                or value.strip().lower() in placeholders
                for value in layer.values()
                if isinstance(value, str)
            ):
                return False

        if provider == "custom":
            # Plain HTTP models bypass the provider validator. An endpoint
            # alone is not a provider key.
            endpoint = normalize_custom_model_config(config)
            has_key = any(is_filled_secret(config.get(k)) for k in ("key", "api_key"))
            has_auth = any(
                is_secret_name(name) and is_filled_secret(value)
                for name, value in endpoint["headers"].items()
            )
            if not (has_key or has_auth):
                return False
            return api_base_url_error(endpoint["api_base"]) is None

        provider_id = LiteLlmModelProvider(provider).value
        return custom_model_credential_error(provider_id, config) is None
    except (ValueError, TypeError, RuntimeError):
        return False


def get_user_checks(user, *, organization=None, workspace=None):
    if (
        organization is None
        or user.get_membership(organization) is None
        or (
            workspace is not None
            and (
                workspace.organization_id != organization.pk
                or workspace.deleted
                or not workspace.is_active
                or not user.can_access_workspace(workspace)
            )
        )
        or (workspace is None and not user.has_global_workspace_access(organization))
    ):
        return dict.fromkeys(_CHECK_NAMES, False)
    organization_id = organization.pk

    # Provider keys are organization/workspace credentials (matching
    # GetProviderStatusView's workspace visibility), not per-user records.
    # Resolve the effective credential per provider first (workspace rows
    # shadow org rows), then require that effective credential to be usable
    # and not auth-rejected.
    key_order = ("-updated_at", "-created_at", "-id")
    keys_qs = _workspace_scope_queryset(
        ApiKey.no_workspace_objects.filter(organization_id=organization_id),
        workspace,
        organization_id=organization_id,
    ).order_by(*key_order)
    datasets_qs = Dataset.no_workspace_objects.filter(user=user)
    evaluations_qs = UserEvalMetric.no_workspace_objects.filter(user=user)
    experiments_qs = ExperimentsTable.no_workspace_objects.filter(user=user)
    # SDK and OTLP projects belong to the workspace and can have no creator.
    observe_qs = Project.no_workspace_objects.filter(
        organization_id=organization_id, trace_type="observe"
    ).exclude(source=ProjectSourceChoices.DEMO.value)
    live_workspace = Q(workspace__isnull=True) | Q(
        workspace__organization_id=organization_id,
        workspace__is_active=True,
        workspace__deleted=False,
    )
    if workspace is None:
        observe_qs = observe_qs.filter(live_workspace)

    if organization_id:
        datasets_qs = datasets_qs.filter(organization_id=organization_id)
        evaluations_qs = evaluations_qs.filter(organization_id=organization_id)
        experiments_qs = experiments_qs.filter(dataset__organization_id=organization_id)

    effective_keys = _effective_provider_api_keys(list(keys_qs), workspace)
    has_provider_key = any(
        _is_usable_provider_api_key(row) for row in effective_keys.values()
    )
    if not has_provider_key and organization_id:
        from agentcc.models.provider_credential import AgentccProviderCredential

        gateway_qs = AgentccProviderCredential.no_workspace_objects.filter(
            organization_id=organization_id,
            is_active=True,
            deleted=False,
        )
        if workspace is not None:
            gateway_qs = gateway_qs.filter(
                Q(workspace=workspace) | Q(workspace__isnull=True)
            )
        else:
            gateway_qs = gateway_qs.filter(workspace__isnull=True)
        effective_gateway = _effective_gateway_credentials(
            list(gateway_qs.order_by(*key_order)), workspace
        )
        shadowed_set = set(effective_keys.keys())
        if workspace is not None:
            org_level_providers = ApiKey.no_workspace_objects.filter(
                organization_id=organization_id,
                workspace__isnull=True,
            ).values_list("provider", flat=True)
            shadowed_set.update(
                (p or "").strip().lower() for p in org_level_providers if p
            )
        shadowed_providers = frozenset(shadowed_set)
        has_provider_key = any(
            _is_usable_gateway_credential(cred, shadowed_providers=shadowed_providers)
            for cred in effective_gateway.values()
        )
    if not has_provider_key and organization_id:
        # Custom model cards include organization models in every workspace.
        # The unscoped manager still filters out soft-deleted models.
        models_qs = CustomAIModel.no_workspace_objects.filter(
            organization_id=organization_id, key_config__isnull=False
        )
        if workspace is not None:
            models_qs = models_qs.filter(
                _workspace_scope_q(workspace) | Q(workspace__isnull=True)
            )
        else:
            models_qs = models_qs.filter(live_workspace)
        has_provider_key = any(
            _is_usable_custom_model(model)
            for model in models_qs.only("provider", "key_config").iterator()
        )

    datasets_qs = _workspace_scope_queryset(
        datasets_qs, workspace, organization_id=organization_id
    )
    evaluations_qs = _workspace_scope_queryset(
        evaluations_qs, workspace, organization_id=organization_id
    )
    experiments_qs = _workspace_scope_queryset(
        experiments_qs,
        workspace,
        relation_prefix="dataset__",
        organization_id=organization_id,
    )
    observe_qs = _workspace_scope_queryset(
        observe_qs, workspace, organization_id=organization_id
    )

    if workspace:
        invite_exists = (
            WorkspaceMembership.no_workspace_objects.filter(
                workspace=workspace,
                is_active=True,
            )
            .filter(Q(invited_by=user) | Q(user__invited_by=user))
            .exists()
        )
    else:
        invite_qs = User.objects.filter(invited_by=user)
        if organization_id:
            invite_qs = invite_qs.filter(organization_id=organization_id)
        invite_exists = invite_qs.exists()

    return {
        "keys": has_provider_key,
        "dataset": datasets_qs.exists(),
        "evaluation": evaluations_qs.exists(),
        "experiment": experiments_qs.exists(),
        "observe": observe_qs.exists(),
        "invite": invite_exists,
    }


class FirstChecksView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: UserChecksResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def get(self, request):
        try:
            user = request.user
            membership = _profile_membership(request, user)
            if membership is None:
                result = dict.fromkeys(_CHECK_NAMES, False)
            elif user.invited_by_id is not None:
                result = dict.fromkeys(_CHECK_NAMES, True)
            else:
                result = get_user_checks(
                    user,
                    organization=membership.organization,
                    workspace=getattr(request, "workspace", None),
                )
            return self._gm.success_response(result)
        except Exception as e:
            logger.exception(f"Error in get started api: {e}")
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_CHECKS")
            )


def _onboarding_context(request) -> dict[str, bool]:
    """Waitlist profiling mode: the env is on and the user has an entry for the request org."""
    entry = waitlist_services.profiling_entry(
        request.user, getattr(request, "organization", None)
    )
    return {"waitlist_profiling": entry is not None}


def _build_fields(entry) -> dict[str, str]:
    return {
        "building": entry.building,
        "stage": entry.stage,
        "needed_by": entry.needed_by,
    }


@swagger_auto_schema(
    method="get",
    responses={200: UserOnboardingResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@swagger_auto_schema(
    method="post",
    request_body=UserOnboardingSerializer,
    responses={200: UserOnboardingSaveResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@api_view(["POST", "GET"])
@permission_classes([IsAuthenticated])
@validated_api_request(
    serializer_context=_onboarding_context,
    request_serializer=UserOnboardingSerializer,
    responses={
        200: UserOnboardingSaveResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
    request_methods=["POST"],
    document=False,
    reject_unknown_fields=True,
)
def user_onboarding(request):
    """
    Handle user onboarding data (role and goals)
    POST: Save user role and goals
    GET: Retrieve user role and goals
    """
    _gm = GeneralMethods()

    if request.method == "GET":
        try:
            user = User.objects.get(id=request.user.id)

            # Check if data exists in model fields (new way) or config (legacy)
            role = user.role
            goals = user.goals if user.goals is not None else []
            # Onboarding requires both role and at least one goal.
            completed = bool(role) and bool(goals)

            # Fallback to config if model fields are empty (for backward compatibility)
            if not role:
                onboarding_data = user.config.get("onboarding", {})
                role = role or onboarding_data.get("role", "")
                goals = goals if goals else onboarding_data.get("goals", [])
                completed = onboarding_data.get("completed", False)

            result = {
                "role": role or "",
                "goals": goals or [],
                "completed": completed,
            }
            # Prefill for the build step; only for the user's own waitlist entry.
            entry = waitlist_services.profiling_entry(
                user, getattr(request, "organization", None)
            )
            if entry is not None:
                result.update(_build_fields(entry))
            return _gm.success_response(result)
        except User.DoesNotExist:
            return _gm.bad_request("User not found")
        except Exception as e:
            logger.exception(f"Error fetching onboarding data: {e}")
            return _gm.internal_server_error_response("Failed to fetch onboarding data")

    elif request.method == "POST":
        try:
            validated_data = request.validated_data

            # Get the user
            user = User.objects.get(id=request.user.id)

            if request.validated_serializer.context.get("waitlist_profiling"):
                return _save_waitlist_profiling(request, user, validated_data)

            # Save to model fields
            user.role = validated_data.get("role")
            user.goals = validated_data.get("goals", [])

            user.save(update_fields=["role", "goals"])
            # Also update config for tracking completion timestamp
            user.update_config(onboarding_completed_at=timezone.now().isoformat())

            # Track event
            try:
                properties = get_mixpanel_properties(user=user)
                properties["role"] = user.role
                properties["goals"] = user.goals
                track_mixpanel_event("Onboarding Completed", properties)
            except Exception as e:
                logger.warning("onboarding_event_track_failed", error=str(e))

            return _gm.success_response(
                {
                    "message": "Onboarding data saved successfully",
                    "data": {
                        "role": user.role,
                        "goals": user.goals,
                    },
                }
            )

        except User.DoesNotExist:
            return _gm.bad_request("User not found")
        except Exception as e:
            logger.exception(f"Error saving onboarding data: {e}")
            return _gm.internal_server_error_response("Failed to save onboarding data")


def _save_waitlist_profiling(request, user, validated_data):
    """Waitlist profiling save: only keys present are written, nothing is cleared."""
    user.role = validated_data["role"]
    update_fields = ["role"]
    has_goals = "goals" in validated_data
    if has_goals:
        user.goals = validated_data["goals"]
        update_fields.append("goals")
    user.save(update_fields=update_fields)
    if has_goals:
        user.update_config(onboarding_completed_at=timezone.now().isoformat())
        try:
            properties = get_mixpanel_properties(user=user)
            properties["role"] = user.role
            properties["goals"] = user.goals
            track_mixpanel_event("Onboarding Completed", properties)
        except Exception as e:  # noqa: BLE001 - best-effort analytics event
            logger.warning("onboarding_event_track_failed", error=str(e))

    entry: WaitlistEntry | None
    if "building" in validated_data:
        entry = waitlist_services.save_build_fields(
            user,
            request.organization,
            validated_data["building"],
            validated_data["stage"],
            validated_data["needed_by"],
        )
    else:
        entry = waitlist_services.profiling_entry(user, request.organization)
    data = {"role": user.role, "goals": user.goals or []}
    if entry is not None:
        data.update(_build_fields(entry))
    return GeneralMethods().success_response(
        {"message": "Onboarding data saved successfully", "data": data}
    )
