# views.py
from datetime import datetime, timedelta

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
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView

from accounts.authentication import (
    INFRASTRUCTURE_ERRORS,
    decrypt_message,
    generate_encrypted_message,
    get_client_ip,
    login_service_unavailable_result,
)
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
from accounts.services.simulate_access import restrict_simulate_to_environments

# from accounts.user_onboard import upload_demo_dataset
from accounts.utils import record_hubspot_login
from accounts.views.signup import verify_recaptcha
from accounts.waitlist import services as waitlist_services
from accounts.waitlist.gate import org_is_gated, waitlist_env_enabled
from analytics.utils import (
    MixpanelEvents,
    MixpanelModes,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from tfc.settings import settings
from tfc.utils.api_contracts import validated_api_request, validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.project import Project

logger = structlog.get_logger(__name__)


def _hash_unknown_account_password(password):
    """Hash the submitted password for an address with no account, as a real
    check would, so every case does the same work: one hash."""
    make_password(password)


def _local_host_request(request):
    """A request to a local install (Host contains "localhost").

    Never true on a hosted deployment (CLOUD_DEPLOYMENT set), so the Host
    header cannot turn reCAPTCHA off there.
    """
    if str(getattr(django_settings, "CLOUD_DEPLOYMENT", "") or "").strip():
        return False
    return "localhost" in request.get_host()


class CustomTokenObtainPairView(TokenObtainPairView):
    _gm = GeneralMethods()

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
        try:
            validated_data = request.validated_data
            email = validated_data["email"].lower()
            remember_me = validated_data.get("remember_me", False)
            client_ip, _ = get_client_ip(request)

            # Check if user is blocked
            block_key = f"user_blocked_{email}"
            block_data = cache.get(block_key)
            if block_data:
                current_time = datetime.now().timestamp()
                block_expiry = block_data.get("expiry", 0)

                if current_time < block_expiry:
                    minutes_left = int((block_expiry - current_time) / 60)
                    return self._gm.bad_request(
                        {
                            "error": f"Account temporarily blocked. Please try again in {minutes_left} minutes.",
                            "error_code": "LOGIN_ACCOUNT_BLOCKED",
                            "blocked": True,
                            "block_time_remaining": int(block_expiry - current_time),
                        }
                    )

            # Get failed attempts
            attempts_key = f"login_attempts_{email}"
            failed_attempts = cache.get(attempts_key, 0)

            # Recaptcha verification
            recaptcha_token = validated_data.get("recaptcha_response", "")
            if not _local_host_request(request):
                if not verify_recaptcha(recaptcha_token, action="login"):
                    # A refused token is the client's outcome, not a server
                    # fault; verify_recaptcha already logs outages at error.
                    logger.warning("login_recaptcha_failed")
                    return self._gm.bad_request(
                        {
                            "error": "reCAPTCHA verification failed",
                            "error_code": "LOGIN_RECAPTCHA_FAILED",
                        }
                    )
                else:
                    logger.debug("recaptcha verification passed")
            else:
                logger.info("login_recaptcha_skipped", reason="local_host")

            try:
                # Query without an is_active filter: a deactivated account is
                # reported only once its password has been verified.
                user = User.objects.select_related("organization").get(email=email)
            except User.DoesNotExist:
                _hash_unknown_account_password(validated_data["password"])
                failed_attempts += 1
                cache.set(
                    attempts_key, failed_attempts, settings.FAILED_ATTEMPTS_TIMEOUT
                )
                if failed_attempts >= settings.MAX_LOGIN_ATTEMPTS:
                    block_key = f"user_blocked_{email}"
                    block_data = {
                        "blocked": True,
                        "expiry": datetime.now().timestamp()
                        + settings.FAILED_ATTEMPTS_TIMEOUT,
                    }
                    cache.set(block_key, block_data, settings.FAILED_ATTEMPTS_TIMEOUT)
                    return self._gm.bad_request(
                        {
                            "error": "Too many failed login attempts. Account blocked for 1 hour.",
                            "error_code": "LOGIN_TOO_MANY_ATTEMPTS",
                            "blocked": True,
                            "block_time": settings.FAILED_ATTEMPTS_TIMEOUT,
                        }
                    )
                remaining_attempts = settings.MAX_LOGIN_ATTEMPTS - failed_attempts
                return self._gm.bad_request(
                    {
                        "error": "Invalid credentials",
                        "error_code": "LOGIN_INVALID_CREDENTIALS",
                        "remaining_attempts": remaining_attempts,
                    }
                )

            # --- Password check (must come before any token issuance) ---
            password_entered = validated_data["password"]
            if password_entered and not check_password(password_entered, user.password):
                failed_attempts += 1
                cache.set(
                    attempts_key, failed_attempts, settings.FAILED_ATTEMPTS_TIMEOUT
                )
                if failed_attempts >= settings.MAX_LOGIN_ATTEMPTS:
                    block_key = f"user_blocked_{email}"
                    block_data = {
                        "blocked": True,
                        "expiry": datetime.now().timestamp()
                        + settings.FAILED_ATTEMPTS_TIMEOUT,
                    }
                    cache.set(block_key, block_data, settings.FAILED_ATTEMPTS_TIMEOUT)
                    return self._gm.bad_request(
                        {
                            "error": "Too many failed login attempts. Account blocked for 1 hour.",
                            "error_code": "LOGIN_TOO_MANY_ATTEMPTS",
                            "blocked": True,
                            "block_time": settings.FAILED_ATTEMPTS_TIMEOUT,
                        }
                    )
                remaining_attempts = settings.MAX_LOGIN_ATTEMPTS - failed_attempts
                return self._gm.bad_request(
                    {
                        "error": "Invalid credentials",
                        "error_code": "LOGIN_INVALID_CREDENTIALS",
                        "remaining_attempts": remaining_attempts,
                    }
                )

            # The account state is reported, and settings saved, only after the
            # password has been verified, so every account answers a wrong
            # password the same way.
            if not user.is_active:
                logger.warning(
                    "login_deactivated_user",
                    email=email,
                    user_id=str(user.id),
                )
                return self._gm.bad_request(
                    {
                        "error": "Account deactivated",
                        "error_code": "LOGIN_ACCOUNT_DEACTIVATED",
                        "message": "Your account has been deactivated. Please contact your organization admin.",
                    }
                )

            try:
                user.update_config(remember_me=remember_me)
            except Exception:
                logger.exception("login_config_save_failed", email=email)

            # --- 2FA check ---
            if user.has_2fa_enabled:
                methods = []
                try:
                    if user.totp_device.confirmed:
                        methods.append("totp")
                except Exception:
                    pass
                if user.webauthn_credentials.exists():
                    methods.append("passkey")
                methods.append("recovery")

                from accounts.services.two_factor_challenge import create_challenge

                challenge_id = create_challenge(user, methods)

                # Clear login attempts on successful credential validation
                cache.delete(block_key)
                cache.delete(attempts_key)

                return Response(
                    {
                        "requires_two_factor": True,
                        "challenge_token": challenge_id,
                        "methods": methods,
                    },
                    status=status.HTTP_200_OK,
                )

            # --- Org membership check (after credentials verified) ---
            from accounts.models.organization_membership import (
                OrganizationMembership as _OrgMembership,
            )
            from accounts.services.token_service import accept_pending_invites

            # Signing in is the accept. Run it before the membership check so
            # a user whose only membership is a pending invite gets into it.
            accept_pending_invites(user)

            _active_memberships = (
                _OrgMembership.no_workspace_objects.filter(user=user, is_active=True)
                .select_related("organization")
                .order_by("created_at")
            )
            _first_active_membership = _active_memberships.first()
            if _first_active_membership is not None and waitlist_env_enabled():
                # The gate is per org: prefer an org this user can work in.
                _first_active_membership = next(
                    (
                        m
                        for m in _active_memberships
                        if not org_is_gated(m.organization)
                    ),
                    _first_active_membership,
                )

            # Deactivate all previous refresh tokens for this user
            AuthToken.objects.filter(
                user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
            ).update(is_active=False)

            # Create new refresh token
            refresh_token = AuthToken.objects.create(
                user=user,
                auth_type=AuthTokenType.REFRESH.value,
                last_used_at=timezone.now(),
                is_active=True,
            )
            refresh_token_encrypted = generate_encrypted_message(
                {"user_id": str(user.id), "id": str(refresh_token.id)}
            )
            cache.set(
                f"refresh_token_{str(refresh_token.id)}",
                {"token": refresh_token_encrypted, "user": user},
                timeout=7 * 24 * 60 * 60,  # 7 days in seconds
            )

            # Create new access token
            access_token = AuthToken.objects.create(
                user=user,
                auth_type=AuthTokenType.ACCESS.value,
                last_used_at=timezone.now(),
                is_active=True,
            )
            access_token_encrypted = generate_encrypted_message(
                {"user_id": str(user.id), "id": str(access_token.id)}
            )
            cache.set(
                f"access_token_{str(access_token.id)}",
                {"token": access_token_encrypted, "user": user},
                timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
            )

            # If user has no active org membership, signal frontend for org setup
            if not _first_active_membership:
                cache.delete(block_key)
                cache.delete(attempts_key)
                return Response(
                    {
                        "access": access_token_encrypted,
                        "refresh": refresh_token_encrypted,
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

            # Auto-accept any pending invites for this active user.
            from accounts.models.organization_invite import (
                InviteStatus,
                OrganizationInvite,
            )

            OrganizationInvite.objects.filter(
                target_email__iexact=user.email,
                organization=_login_org,
                status=InviteStatus.PENDING,
            ).update(status=InviteStatus.ACCEPTED, accepted_by=user)

            response = Response(
                {
                    "access": access_token_encrypted,
                    "refresh": refresh_token_encrypted,
                },
                status=status.HTTP_200_OK,
            )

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
            cache.delete(block_key)
            cache.delete(attempts_key)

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
            # The cache may be what is down, so don't touch the attempt counter.
            logger.exception(
                "login_infrastructure_unavailable",
                email=request.data.get("email", "").lower(),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                login_service_unavailable_result(),
            )

        except Exception:
            # Log the full traceback so masked login errors are debuggable.
            # Previously this returned "Invalid credentials" for every
            # exception, hiding the real cause (TH-3463).
            email = request.data.get("email", "").lower()
            client_ip, _ = get_client_ip(request)
            logger.exception(
                "login_unexpected_error",
                email=email,
                client_ip=client_ip,
            )

            block_key = f"user_blocked_{email}"
            attempts_key = f"login_attempts_{email}"
            failed_attempts = cache.get(attempts_key, 0)

            failed_attempts += 1
            remaining_attempts = settings.MAX_LOGIN_ATTEMPTS - failed_attempts
            cache.set(attempts_key, failed_attempts, settings.FAILED_ATTEMPTS_TIMEOUT)

            if failed_attempts >= settings.MAX_LOGIN_ATTEMPTS:
                block_data = {
                    "blocked": True,
                    "expiry": datetime.now().timestamp()
                    + settings.FAILED_ATTEMPTS_TIMEOUT,
                }
                cache.set(block_key, block_data, settings.FAILED_ATTEMPTS_TIMEOUT)

                return self._gm.bad_request(
                    {
                        "error": "Too many failed login attempts. Account blocked for 1 hour.",
                        "error_code": "LOGIN_TOO_MANY_ATTEMPTS",
                        "blocked": True,
                        "block_time": settings.FAILED_ATTEMPTS_TIMEOUT,
                    }
                )

            return self._gm.bad_request(
                {
                    "error": "Login failed",
                    "error_code": "LOGIN_UNEXPECTED_ERROR",
                    "message": "An unexpected error occurred. Please try again.",
                    "remaining_attempts": remaining_attempts,
                }
            )


class CustomTokenRefreshView(APIView):
    _gm = GeneralMethods()
    permission_classes = [AllowAny]

    @validated_request(
        request_serializer=TokenRefreshRequestSerializer,
        responses={
            200: AccountsAccessTokenResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_data
            # Recaptcha verification
            recaptcha_token = validated_data.get("recaptcha_response", "")
            is_localhost = _local_host_request(request)
            # Only allow localhost_bypass in DEBUG mode
            localhost_bypass = (
                validated_data.get("localhost_bypass", False) and settings.DEBUG
            )

            if not (is_localhost or localhost_bypass):
                if not verify_recaptcha(recaptcha_token, action="refresh"):
                    # Client outcome; outages are logged by verify_recaptcha.
                    logger.warning("refresh_recaptcha_failed")
                    return self._gm.bad_request("Verification failed.")
                else:
                    logger.debug("Refresh recaptcha verification passed")
            else:
                logger.info("refresh_recaptcha_skipped", reason="local_host")

            encrypted_refresh_token = validated_data["refresh"]
            if not encrypted_refresh_token:
                return self._gm.bad_request("Refresh token is required.")

            try:
                decrypted = decrypt_message(encrypted_refresh_token)
                user_id = decrypted.get("user_id")
                token_id = decrypted.get("id")
            except Exception as e:
                logger.error(f"Token decryption failed: {str(e)}")
                return self._gm.bad_request("Invalid token.")

            token_cache_key = f"refresh_token_{token_id}"
            # The refresh row stays locked until the new access row commits. A
            # logout or password reset retiring it either runs first (and this
            # refresh is refused) or waits for this commit; a password reset
            # then also retires the new access row.
            with transaction.atomic():
                refresh_token_obj = (
                    AuthToken.objects.select_for_update()
                    .filter(
                        id=token_id,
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

                cached_token = cache.get(token_cache_key)
                try:
                    user = cached_token.get("user") if cached_token else None
                except AttributeError:
                    user = None

                if not user:
                    user = User.objects.get(id=user_id)

                if not user or not user.is_active:
                    return self._gm.bad_request("User is inactive or not found.")

                # Create new access token
                new_access_token = AuthToken.objects.create(
                    user=user,
                    auth_type=AuthTokenType.ACCESS.value,
                    last_used_at=timezone.now(),
                    is_active=True,
                )
            new_access_token_encrypted = generate_encrypted_message(
                {"user_id": str(user.id), "id": str(new_access_token.id)}
            )
            cache.set(
                f"access_token_{str(new_access_token.id)}",
                {"token": new_access_token_encrypted, "user": user},
                timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
            )

            return Response(
                {
                    "access": new_access_token_encrypted,
                },
                status=status.HTTP_200_OK,
            )

        except Exception as e:
            logger.error(f"Token refresh failed: {str(e)}")
            return self._gm.bad_request("Failed to refresh token.")


@swagger_auto_schema(
    method="get",
    responses={200: UserInfoResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_user_info(request):
    try:
        # Use select_related to avoid N+1 queries when accessing user.organization
        user = User.objects.select_related("organization").get(id=request.user.id)
    except User.DoesNotExist:
        return Response(
            build_error_envelope(
                "User not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            ),
            status=status.HTTP_404_NOT_FOUND,
        )

    remember_me = user.config.get("remember_me", False)
    user_serializer = UserSerializer(user)
    user_checks = get_user_checks(user)
    # Invited users (who joined an existing org) should skip onboarding
    # since the org is already set up with datasets, keys, etc.
    is_invited_user = user.invited_by is not None
    get_started_completed = is_invited_user or all(user_checks.values())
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

    # Resolve current organization from middleware (respects X-Organization-Id
    # header, user.config, etc.) instead of using user.organization FK directly.
    # This is essential for multi-org switching to work correctly.
    from accounts.models.organization_membership import OrganizationMembership as _OM

    current_org = getattr(request, "organization", None)

    # Validate the resolved org against active membership
    if (
        current_org
        and not _OM.no_workspace_objects.filter(
            user=user, organization=current_org, is_active=True
        ).exists()
    ):
        current_org = None

    # Fallback: first active membership
    if not current_org:
        _first_membership = (
            _OM.no_workspace_objects.filter(user=user, is_active=True)
            .select_related("organization")
            .first()
        )
        if _first_membership:
            current_org = _first_membership.organization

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
        return Response(data)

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

    # Get the user's role in the current org (not necessarily the FK org)
    from accounts.models.organization_membership import (
        OrganizationMembership as OrgMembership,
    )

    current_membership = OrgMembership.no_workspace_objects.filter(
        user=user, organization=current_org, is_active=True
    ).first()
    current_org_role = (
        current_membership.role if current_membership else user.organization_role
    )
    data["organization_role"] = current_org_role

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

    if current_workspace_id:
        try:
            current_workspace = Workspace.objects.get(
                id=current_workspace_id, organization=current_org, is_active=True
            )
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
            # Fallback to default workspace if current workspace not found
            try:
                default_workspace = Workspace.objects.get(
                    organization=current_org, is_default=True, is_active=True
                )
                data["default_workspace_id"] = str(default_workspace.id)
                data["default_workspace_name"] = default_workspace.name
                data["default_workspace_display_name"] = (
                    default_workspace.display_name or default_workspace.name
                )

                # Get user's role in default workspace
                try:
                    workspace_membership = WorkspaceMembership.no_workspace_objects.get(
                        workspace=default_workspace, user=user, is_active=True
                    )
                    workspace_role = workspace_membership.role
                except WorkspaceMembership.DoesNotExist:
                    workspace_role = None

                # Determine effective role based on hierarchy
                data["default_workspace_role"] = get_effective_workspace_role(
                    current_org_role, workspace_role
                )

            except Workspace.DoesNotExist:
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

        if _fallback_ws is None:
            # No membership found — try the org's default workspace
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
        from accounts.models.organization_membership import OrganizationMembership
        from tfc.permissions.utils import get_effective_workspace_level

        org_membership = OrganizationMembership.objects.filter(
            user=user,
            organization=current_org,
            is_active=True,
        ).first()
        if org_membership:
            data["org_level"] = org_membership.level_or_legacy
        else:
            data["org_level"] = None

        ws_id = data.get("default_workspace_id")
        if ws_id and org_membership:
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
        if current_org.require_2fa_enforced_at:
            from datetime import timedelta

            grace_end = current_org.require_2fa_enforced_at + timedelta(
                days=current_org.require_2fa_grace_period_days
            )
            data["org_2fa_grace_ends_at"] = grace_end.isoformat()

    return Response(data)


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


def get_user_checks(user, *, organization=None, workspace=None):
    # Use exists() instead of count() > 0 for better performance
    organization = organization or user.organization
    organization_id = getattr(organization, "id", None)

    keys_qs = ApiKey.no_workspace_objects.filter(user=user)
    datasets_qs = Dataset.no_workspace_objects.filter(user=user)
    evaluations_qs = UserEvalMetric.no_workspace_objects.filter(user=user)
    experiments_qs = ExperimentsTable.no_workspace_objects.filter(user=user)
    observe_qs = Project.no_workspace_objects.filter(trace_type="observe", user=user)

    if organization_id:
        keys_qs = keys_qs.filter(organization_id=organization_id)
        datasets_qs = datasets_qs.filter(organization_id=organization_id)
        evaluations_qs = evaluations_qs.filter(organization_id=organization_id)
        experiments_qs = experiments_qs.filter(dataset__organization_id=organization_id)
        observe_qs = observe_qs.filter(organization_id=organization_id)

    keys_qs = _workspace_scope_queryset(
        keys_qs, workspace, organization_id=organization_id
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
        "keys": keys_qs.exists(),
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
            # Invited users (who joined an existing org) should skip onboarding
            # since the org is already set up with datasets, keys, etc.
            if user.invited_by is not None:
                result = {
                    "keys": True,
                    "dataset": True,
                    "evaluation": True,
                    "experiment": True,
                    "observe": True,
                    "invite": True,
                }
            else:
                result = get_user_checks(
                    user,
                    organization=getattr(request, "organization", None)
                    or user.organization,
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
