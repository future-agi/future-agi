import json
from datetime import datetime

import structlog
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView
from webauthn.helpers import base64url_to_bytes

from accounts.middleware.refresh_cookie import clear_refresh_cookie
from accounts.middleware.require_2fa import org_2fa_grace_end
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import OrgApiKey, User
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.permissions import (
    RefusesSupportSession,
    RefusesWorkspaceBoundKey,
    RequiresIndependentAuth,
    RequiresPersonalSignIn,
    RequiresUserSignIn,
)
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AccountsEmptyRequestSerializer,
    AccountsTokenPairResponseSerializer,
    OrgTwoFactorAffectedKeysResponseSerializer,
    OrgTwoFactorPolicyResponseSerializer,
    PasskeyOptionsResponseSerializer,
    RecoveryCodesRegenerateResponseSerializer,
    RecoveryCodesRemainingResponseSerializer,
    TOTPConfirmResponseSerializer,
    TOTPDisableResponseSerializer,
    TOTPSetupResponseSerializer,
    TwoFactorPasskeyVerifyRequestSerializer,
)
from accounts.serializers.two_factor import (
    OrgTwoFactorPolicySerializer,
    RecoveryCodesRegenerateSerializer,
    TOTPConfirmSerializer,
    TOTPDisableSerializer,
    TwoFactorChallengeTokenSerializer,
    TwoFactorStatusSerializer,
    TwoFactorVerifySerializer,
)
from accounts.services.api_key_user import TWO_FACTOR_EXEMPT_KEY_TYPES
from accounts.services.handoff_exchange import binder_cookie_name
from accounts.services.recovery_service import (
    generate_recovery_codes,
    get_remaining_count,
    verify_recovery_code,
)
from accounts.services.token_service import (
    CredentialStateChanged,
    lock_current_user,
)
from accounts.services.totp_service import (
    confirm_totp_device,
    create_totp_device,
    disable_totp,
    generate_qr_code_base64,
    verify_totp_code,
)
from accounts.services.two_factor_challenge import (
    begun_with_current_password,
    consume_challenge,
    hashed_user_id,
    log_challenge_outcome,
    validate_challenge,
)
from accounts.services.two_factor_login import (
    TwoFactorLogin,
    TwoFactorLoginRefused,
    complete_two_factor_login,
    refuse_two_factor_login,
)
from accounts.services.webauthn_service import (
    get_authentication_options,
    verify_authentication,
)
from accounts.views.handoff_exchange import delete_binder_cookie, presented_binders
from model_hub.models.api_key import mask_key
from tfc.permissions.rbac import IsOrganizationAdmin
from tfc.utils.api_contracts import validated_request
from tfc.utils.client_ip import get_client_ip, trusted_proxies_configured
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# Keyed the same as PasskeyAuthenticateOptionsView stores it; one-time challenge
# for the WebAuthn assertion, resolved via ``session_id`` from the client.
WEBAUTHN_AUTH_CHALLENGE_KEY = "webauthn_auth_challenge:{}"

# Messages create_totp_device raises for the caller to read. Any other
# exception text gets fixed text.
_TOTP_SETUP_ERRORS = frozenset(
    {"A confirmed TOTP device already exists for this user."}
)


def _challenge_binders(request, challenge_id: str) -> tuple[str, ...]:
    """The binder cookies the browser sent for an SSO challenge, if any."""
    return presented_binders(request, binder_cookie_name(challenge_id))


def _drop_challenge_binder(
    response: Response, challenge_id: str, binders: tuple[str, ...]
) -> Response:
    """Delete the challenge's binder cookie once the challenge is spent."""
    if binders:
        delete_binder_cookie(response, challenge_id)
    return response


def _two_factor_login_response(
    request,
    challenge_id: str,
    binders: tuple[str, ...],
    login: TwoFactorLogin,
    extra: dict[str, object] | None = None,
) -> Response:
    """The success response of a verify view. A SAML session has no refresh
    token, so a stale ``fi_refresh`` must not renew it into a regular one."""
    response = Response({**login["tokens"], **(extra or {})})
    _drop_challenge_binder(response, challenge_id, binders)
    if login["is_saml"]:
        clear_refresh_cookie(request, response)
    return response


class TOTPRateThrottle(UserRateThrottle):
    scope = "totp"
    rate = "5/min"

    def get_ident(self, request):
        # Anonymous requests are keyed on the client address: the connection's
        # own, or the client's behind a proxy listed in AUTH_TRUSTED_PROXY_CIDRS.
        return get_client_ip(request)[0]

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            _, routable = get_client_ip(request)
            if not trusted_proxies_configured() and not routable:
                return None
        return super().get_cache_key(request, view)


class TwoFactorStatusView(APIView):
    """GET /accounts/2fa/status/ - Current 2FA status."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        responses={200: TwoFactorStatusSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def get(self, request):
        # Re-fetch user from DB to avoid stale cached reverse relations
        user = User.objects.get(pk=request.user.pk)
        try:
            has_totp = user.totp_device.confirmed
            totp_confirmed_at = user.totp_device.created_at
        except Exception:
            has_totp = False
            totp_confirmed_at = None

        passkey_count = user.webauthn_credentials.count()

        recovery_remaining = None
        if user.has_2fa_enabled:
            recovery_remaining = get_remaining_count(user)

        return Response(
            {
                "two_factor_enabled": user.has_2fa_enabled,
                "methods": {
                    "totp": {
                        "enabled": has_totp,
                        "confirmed_at": totp_confirmed_at,
                    },
                    "passkey": {
                        "enabled": passkey_count > 0,
                        "count": passkey_count,
                    },
                },
                "recovery_codes_remaining": recovery_remaining,
            }
        )


class TOTPSetupView(APIView):
    """POST /accounts/2fa/totp/setup/ - Begin TOTP setup."""

    permission_classes = [
        IsAuthenticated,
        RequiresIndependentAuth,
        RequiresPersonalSignIn,
        RequiresUserSignIn,
    ]
    throttle_classes = [TOTPRateThrottle]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=AccountsEmptyRequestSerializer,
        responses={200: TOTPSetupResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            device, provisioning_uri, secret = create_totp_device(request.user)
        except ValueError as e:
            setup_error = str(e)
            if setup_error in _TOTP_SETUP_ERRORS:
                return self._gm.bad_request(setup_error)
            logger.warning(
                "totp_setup_failed",
                user_id_hash=hashed_user_id(request.user.id),
                error_type=type(e).__name__,
            )
            return self._gm.bad_request("Could not complete the two-factor step.")
        qr_code = generate_qr_code_base64(provisioning_uri)

        return Response(
            {
                "qr_code": qr_code,
                "secret": secret,
                "provisioning_uri": provisioning_uri,
            }
        )


class TOTPConfirmView(APIView):
    """POST /accounts/2fa/totp/confirm/ - Confirm TOTP with code."""

    permission_classes = [
        IsAuthenticated,
        RequiresIndependentAuth,
        RequiresPersonalSignIn,
        RequiresUserSignIn,
    ]
    throttle_classes = [TOTPRateThrottle]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=TOTPConfirmSerializer,
        responses={200: TOTPConfirmResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        code = request.validated_data["code"]
        if not confirm_totp_device(request.user, code):
            return self._gm.bad_request("Invalid code. Please try again.")

        # Generate recovery codes
        recovery_codes = generate_recovery_codes(request.user)

        org = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        if org is not None:
            from accounts.models.audit_log import AuditAction, AuditScope
            from tfc.utils.audit import log_audit

            log_audit(
                organization=org,
                action=AuditAction.TOTP_ENABLED,
                scope=AuditScope.ORGANIZATION,
                target_id=request.user.id,
                actor=request.user,
            )

        return Response(
            {
                "success": True,
                "recovery_codes": recovery_codes,
            }
        )


class TOTPDisableView(APIView):
    """DELETE /accounts/2fa/totp/ - Disable TOTP."""

    permission_classes = [
        IsAuthenticated,
        RequiresIndependentAuth,
        RequiresPersonalSignIn,
        RequiresUserSignIn,
    ]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=TOTPDisableSerializer,
        responses={200: TOTPDisableResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def delete(self, request):
        code = request.validated_data["code"]

        # Verify with TOTP or recovery code
        if not (
            verify_totp_code(request.user, code)
            or verify_recovery_code(request.user, code)
        ):
            return self._gm.bad_request(
                "Invalid authentication code. Please try again."
            )

        disable_totp(request.user)
        org = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        if org is not None:
            from accounts.models.audit_log import AuditAction, AuditScope
            from tfc.utils.audit import log_audit

            log_audit(
                organization=org,
                action=AuditAction.TOTP_DISABLED,
                scope=AuditScope.ORGANIZATION,
                target_id=request.user.id,
                actor=request.user,
            )
        return Response({"success": True})


class TwoFactorVerifyTOTPView(APIView):
    """POST /accounts/2fa/verify/totp/ - Verify TOTP during login (Phase 2)."""

    permission_classes = [AllowAny]
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=TwoFactorVerifySerializer,
        responses={
            200: AccountsTokenPairResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        challenge_id = str(request.validated_data["challenge_token"])
        code = request.validated_data["code"]

        binders = _challenge_binders(request, challenge_id)
        challenge_data = validate_challenge(challenge_id, binders=binders)
        if not challenge_data:
            return self._gm.bad_request("Invalid or expired verification session.")

        # Get the user
        try:
            user = User.objects.get(id=challenge_data["user_id"])
        except User.DoesNotExist:
            return self._gm.bad_request("Invalid verification session.")

        if not begun_with_current_password(challenge_data, user):
            consume_challenge(challenge_id)
            log_challenge_outcome("failed", user.id, method="totp")
            return _drop_challenge_binder(
                self._gm.bad_request("Credentials changed; sign in again."),
                challenge_id,
                binders,
            )

        # Verify TOTP code
        if not verify_totp_code(user, code):
            log_challenge_outcome("failed", user.id, method="totp")
            return self._gm.bad_request("Invalid code. Please try again.")

        # Consume challenge and issue tokens
        consume_challenge(challenge_id)
        try:
            login = complete_two_factor_login(user, challenge_data)
        except CredentialStateChanged:
            log_challenge_outcome("failed", user.id, method="totp")
            return _drop_challenge_binder(
                self._gm.bad_request("Credentials changed; sign in again."),
                challenge_id,
                binders,
            )
        except TwoFactorLoginRefused as exc:
            refuse_two_factor_login(challenge_id, exc)
            log_challenge_outcome("failed", user.id, method="totp")
            return _drop_challenge_binder(
                self._gm.bad_request("Invalid or expired verification session."),
                challenge_id,
                binders,
            )
        log_challenge_outcome("passed", user.id, method="totp")
        return _two_factor_login_response(request, challenge_id, binders, login)


class TwoFactorVerifyRecoveryView(APIView):
    """POST /accounts/2fa/verify/recovery/ - Verify recovery code during login."""

    permission_classes = [AllowAny]
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=TwoFactorVerifySerializer,
        responses={
            200: AccountsTokenPairResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        challenge_id = str(request.validated_data["challenge_token"])
        code = request.validated_data["code"]

        binders = _challenge_binders(request, challenge_id)
        challenge_data = validate_challenge(challenge_id, binders=binders)
        if not challenge_data:
            return self._gm.bad_request("Invalid or expired verification session.")

        try:
            user = User.objects.get(id=challenge_data["user_id"])
        except User.DoesNotExist:
            return self._gm.bad_request("Invalid verification session.")

        try:
            with transaction.atomic():
                user = lock_current_user(user)
                if not begun_with_current_password(challenge_data, user):
                    raise CredentialStateChanged("Credentials changed; sign in again.")
                if not verify_recovery_code(user, code):
                    log_challenge_outcome("failed", user.id, method="recovery")
                    return self._gm.bad_request(
                        "Invalid or already used recovery code."
                    )
                consume_challenge(challenge_id)
                login = complete_two_factor_login(user, challenge_data)
        except CredentialStateChanged:
            consume_challenge(challenge_id)
            log_challenge_outcome("failed", user.id, method="recovery")
            return _drop_challenge_binder(
                self._gm.bad_request("Credentials changed; sign in again."),
                challenge_id,
                binders,
            )
        except TwoFactorLoginRefused as exc:
            # The rollback un-burned the recovery code; the refusal is
            # recorded after it, so it is kept.
            refuse_two_factor_login(challenge_id, exc)
            log_challenge_outcome("failed", user.id, method="recovery")
            return _drop_challenge_binder(
                self._gm.bad_request("Invalid or expired verification session."),
                challenge_id,
                binders,
            )
        log_challenge_outcome("passed", user.id, method="recovery")

        # Add warning if low on recovery codes
        remaining = get_remaining_count(user)
        extra: dict[str, object] = {}
        if remaining <= 2:
            extra["recovery_codes_warning"] = (
                f"You have {remaining} recovery codes remaining."
            )

        return _two_factor_login_response(request, challenge_id, binders, login, extra)


class TwoFactorVerifyPasskeyOptionsView(APIView):
    """POST /accounts/2fa/verify/passkey/options/ - Get WebAuthn options for passkey as 2FA."""

    permission_classes = [AllowAny]
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=TwoFactorChallengeTokenSerializer,
        responses={200: PasskeyOptionsResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        challenge_id = str(request.validated_data["challenge_token"])

        # Mints nothing, and its call carries no cookies: the binding is
        # checked by the passkey verify that follows.
        challenge_data = validate_challenge(
            challenge_id, count_attempt=False, check_binding=False
        )
        if not challenge_data:
            return self._gm.bad_request("Invalid or expired verification session.")

        try:
            user = User.objects.get(id=challenge_data["user_id"])
        except User.DoesNotExist:
            return self._gm.bad_request("Invalid verification session.")

        options_json, _ = get_authentication_options(user=user)

        return Response(options_json)


class TwoFactorVerifyPasskeyView(APIView):
    """POST /accounts/2fa/verify/passkey/ - Verify passkey as 2FA during login."""

    permission_classes = [AllowAny]
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=TwoFactorPasskeyVerifyRequestSerializer,
        responses={
            200: AccountsTokenPairResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        challenge_id = str(request.validated_data["challenge_token"])
        credential_response = request.validated_data["credential"]

        binders = _challenge_binders(request, challenge_id)
        challenge_data = validate_challenge(challenge_id, binders=binders)
        if not challenge_data:
            return self._gm.bad_request("Invalid or expired verification session.")

        try:
            user = User.objects.get(id=challenge_data["user_id"])
        except User.DoesNotExist:
            return self._gm.bad_request("Invalid verification session.")

        # DRF JSONField(binary=False) returns JSON-encoded strings unchanged;
        # the browser's WebAuthn ceremony result is stringified on the client,
        # so parse it here before handing it to verify_authentication.
        if isinstance(credential_response, str):
            try:
                credential_response = json.loads(credential_response)
            except (json.JSONDecodeError, TypeError):
                return self._gm.bad_request("Invalid credential data.")
        if not isinstance(credential_response, dict):
            return self._gm.bad_request("Invalid credential data.")

        # ``session_id`` keys the one-time WebAuthn challenge in Redis.
        # Clients send it at the top level; the ``_session_id`` fallback
        # inside ``credential`` exists for an older client shape.
        session_id = request.validated_data.get(
            "session_id", ""
        ) or credential_response.pop("_session_id", "")
        if not begun_with_current_password(challenge_data, user):
            consume_challenge(challenge_id)
            log_challenge_outcome("failed", user.id, method="passkey")
            return _drop_challenge_binder(
                self._gm.bad_request("Credentials changed; sign in again."),
                challenge_id,
                binders,
            )

        challenge_cache_key = WEBAUTHN_AUTH_CHALLENGE_KEY.format(session_id)
        raw_challenge_data = cache.get(challenge_cache_key)
        # Invalidate the challenge atomically the moment we read it — only the
        # request that actually removes the key may proceed with verification.
        if not raw_challenge_data or not cache.delete(challenge_cache_key):
            return self._gm.bad_request("WebAuthn challenge expired.")

        try:
            webauthn_challenge_data = json.loads(raw_challenge_data)
            bound_user_id = webauthn_challenge_data.get("user_id")
            if bound_user_id is not None and str(bound_user_id) != str(user.id):
                raise ValueError("Challenge bound to a different user.")
            expected_challenge = base64url_to_bytes(
                webauthn_challenge_data["challenge"]
            )
            verify_authentication(credential_response, expected_challenge, user=user)
        except Exception as e:  # noqa: BLE001 - verifier raises many types; fixed reply
            logger.warning(
                "passkey_2fa_verification_failed",
                user_id_hash=hashed_user_id(user.id),
                error_type=type(e).__name__,
            )
            log_challenge_outcome("failed", user.id, method="passkey")
            return self._gm.bad_request("Passkey verification failed.")

        consume_challenge(challenge_id)
        try:
            login = complete_two_factor_login(user, challenge_data)
        except CredentialStateChanged:
            log_challenge_outcome("failed", user.id, method="passkey")
            return _drop_challenge_binder(
                self._gm.bad_request("Credentials changed; sign in again."),
                challenge_id,
                binders,
            )
        except TwoFactorLoginRefused as exc:
            refuse_two_factor_login(challenge_id, exc)
            log_challenge_outcome("failed", user.id, method="passkey")
            return _drop_challenge_binder(
                self._gm.bad_request("Invalid or expired verification session."),
                challenge_id,
                binders,
            )
        log_challenge_outcome("passed", user.id, method="passkey")
        return _two_factor_login_response(request, challenge_id, binders, login)


class RecoveryCodesView(APIView):
    """GET /accounts/2fa/recovery-codes/ - Get remaining count."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: RecoveryCodesRemainingResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def get(self, request):
        remaining = get_remaining_count(request.user)
        return Response({"remaining": remaining})


class RecoveryCodesRegenerateView(APIView):
    """POST /accounts/2fa/recovery-codes/regenerate/ - Generate new codes."""

    permission_classes = [
        IsAuthenticated,
        RequiresIndependentAuth,
        RequiresPersonalSignIn,
        RequiresUserSignIn,
    ]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=RecoveryCodesRegenerateSerializer,
        responses={
            200: RecoveryCodesRegenerateResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        user = request.user
        has_totp = False
        try:
            has_totp = user.totp_device.confirmed
        except ObjectDoesNotExist:
            pass
        has_passkey = user.webauthn_credentials.exists()

        code = request.validated_data.get("code")
        password = request.validated_data.get("password")

        if has_totp:
            # User has TOTP — require code verification
            if not code:
                return self._gm.bad_request(
                    "Authenticator or recovery code is required."
                )
            if not (verify_totp_code(user, code) or verify_recovery_code(user, code)):
                return self._gm.bad_request("Invalid code.")
        elif has_passkey and not user.has_usable_password():
            # Signed up through a provider, so there is no password to ask
            # for: one of the remaining recovery codes proves the same.
            if not code:
                return self._gm.bad_request(
                    "This account has no password. Enter one of your remaining "
                    "recovery codes, or set a password with Reset Password first."
                )
            if not verify_recovery_code(user, code):
                return self._gm.bad_request("Invalid code.")
        elif has_passkey:
            # Passkey-only user — require password verification
            if not password:
                return self._gm.bad_request(
                    "Password is required to regenerate recovery codes."
                )
            if not user.check_password(password):
                return self._gm.bad_request("Invalid password.")
        else:
            return self._gm.bad_request(
                "Enable a two-factor authentication method before generating recovery codes."
            )

        recovery_codes = generate_recovery_codes(user)
        org = getattr(request, "organization", None) or getattr(
            user, "organization", None
        )
        if org is not None:
            from accounts.models.audit_log import AuditAction, AuditScope
            from tfc.utils.audit import log_audit

            log_audit(
                organization=org,
                action=AuditAction.RECOVERY_CODES_REGENERATED,
                scope=AuditScope.ORGANIZATION,
                target_id=user.id,
                actor=user,
            )
        return Response({"recovery_codes": recovery_codes})


class OrgTwoFactorPolicyView(APIView):
    """GET/PUT /accounts/organization/2fa-policy/ - Org 2FA policy.

    GET is available to all authenticated members (read policy).
    PUT is admin-gated inline (Level.ADMIN+) rather than via a permission
    class so that a single view can serve both roles without splitting.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def get_permissions(self):
        permission_classes: list[type[BasePermission]] = [IsAuthenticated]
        if self.request.method == "PUT":
            # Changing the policy needs the admin's own interactive sign-in;
            # API keys and support sessions may not alter org-wide 2FA policy.
            permission_classes.extend(
                [
                    RequiresIndependentAuth,
                    RequiresPersonalSignIn,
                    RequiresUserSignIn,
                    RefusesSupportSession,
                ]
            )
        return [permission() for permission in permission_classes]

    @validated_request(
        responses={
            200: OrgTwoFactorPolicyResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def get(self, request):
        org = getattr(request, "organization", None)
        if not org:
            return self._gm.bad_request("No organization context.")

        return Response(
            {
                "require_2fa": org.require_2fa,
                "require_2fa_grace_period_days": org.require_2fa_grace_period_days,
                "require_2fa_enforced_at": org.require_2fa_enforced_at,
            }
        )

    @validated_request(
        request_serializer=OrgTwoFactorPolicySerializer,
        responses={
            200: OrgTwoFactorPolicyResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def put(self, request):
        org = getattr(request, "organization", None)
        if not org:
            return self._gm.bad_request("No organization context.")

        # Check admin permissions using integer level system
        from tfc.constants.levels import Level

        user_level = request.user.get_membership_level(org)
        if user_level is None or user_level < Level.ADMIN:
            return self._gm.forbidden_response(
                "Only organization owners and admins can update 2FA policy."
            )

        require_2fa = request.validated_data["require_2fa"]

        # Cannot enforce 2FA for the org unless your own 2FA is enabled
        if require_2fa and not request.user.has_2fa_enabled:
            return self._gm.bad_request(
                "You must enable two-factor authentication on your own account before requiring it for the organization."
            )
        prev_require_2fa = org.require_2fa
        prev_grace_days = org.require_2fa_grace_period_days
        grace_days = request.validated_data.get("require_2fa_grace_period_days")

        update_fields = ["require_2fa"]

        if require_2fa and not org.require_2fa:
            # Newly enabling — set enforcement timestamp
            org.require_2fa_enforced_at = timezone.now()
            update_fields.append("require_2fa_enforced_at")
        elif not require_2fa and org.require_2fa_enforced_at is not None:
            org.require_2fa_enforced_at = None
            update_fields.append("require_2fa_enforced_at")

        org.require_2fa = require_2fa

        if grace_days is not None:
            org.require_2fa_grace_period_days = grace_days
            update_fields.append("require_2fa_grace_period_days")

        org.save(update_fields=update_fields)

        from accounts.models.audit_log import AuditAction, AuditScope
        from tfc.utils.audit import log_audit

        log_audit(
            organization=org,
            action=AuditAction.ORG_2FA_POLICY_UPDATED,
            scope=AuditScope.ORGANIZATION,
            target_id=org.id,
            changes={
                "require_2fa": {"old": prev_require_2fa, "new": org.require_2fa},
                "require_2fa_grace_period_days": {
                    "old": prev_grace_days,
                    "new": org.require_2fa_grace_period_days,
                },
            },
            actor=request.user,
        )

        return Response(
            {
                "require_2fa": org.require_2fa,
                "require_2fa_grace_period_days": org.require_2fa_grace_period_days,
                "require_2fa_enforced_at": org.require_2fa_enforced_at,
            }
        )


# Personal key types: the Require-2FA policy checks the user each one acts as.
TWO_FACTOR_CHECKED_KEY_TYPES = ("user", "mcp")
# Bound the preview payload so large organizations stay fast without pagination churn.
AFFECTED_KEYS_MAX_ROWS = 200


class OrgTwoFactorAffectedKeysView(APIView):
    """GET /accounts/organization/2fa-policy/affected-keys/ - 2FA affected keys.

    Lists the organization's usable personal API keys whose user has no second
    factor (no confirmed authenticator app and no passkey) in ``keys``, along
    with machine keys (system, coding_agent, rl_trainer) created or read
    without a second factor (or legacy system keys with no audit history) in
    ``machine_keys`` and non-2FA reads of the active system key in
    ``system_key_reads``. Once the grace period ends personal keys get
    ``2fa_required`` on the REST API and over Langfuse Basic auth. Keys are
    listed whether or not the policy is on, so admins can preview it.
    Organization admins and owners only, from an organization-wide caller: a
    workspace-bound key and a support session cannot read it.
    """

    permission_classes = [
        IsAuthenticated,
        IsOrganizationAdmin,
        RefusesWorkspaceBoundKey,
        RefusesSupportSession,
    ]
    _gm = GeneralMethods()

    @validated_request(
        responses={
            200: OrgTwoFactorAffectedKeysResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        }
    )
    def get(self, request):
        org = getattr(request, "organization", None)
        if not org:
            return self._gm.bad_request("No organization context.")

        now = timezone.now()
        grace_end = org_2fa_grace_end(org) if org.require_2fa else None
        if not org.require_2fa:
            policy_status = "off"
        elif grace_end is not None and now < grace_end:
            policy_status = "grace"
        else:
            policy_status = "enforced"

        # The same active-membership and second-factor tests as APIKeyAuthentication.
        is_active_member = OrganizationMembership.no_workspace_objects.filter(
            user_id=OuterRef("user_id"),
            organization=org,
            is_active=True,
            deleted=False,
        )
        has_totp = UserTOTPDevice.objects.filter(
            user_id=OuterRef("user_id"), confirmed=True
        )
        has_passkey = WebAuthnCredential.objects.filter(user_id=OuterRef("user_id"))
        keys = (
            OrgApiKey.no_workspace_objects.filter(
                organization=org,
                deleted=False,
                enabled=True,
                type__in=TWO_FACTOR_CHECKED_KEY_TYPES,
                user__is_active=True,
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .filter(Exists(is_active_member), ~Exists(has_totp), ~Exists(has_passkey))
            .select_related("user", "workspace")
            .order_by("user__email", "created_at", "id")[:AFFECTED_KEYS_MAX_ROWS]
        )

        rows: list[dict[str, object]] = []
        for key in keys:
            user = key.user
            if user is None:
                continue
            workspace = key.workspace
            workspace_name = (
                (workspace.display_name or workspace.name)
                if workspace is not None
                else None
            )
            rows.append(
                {
                    "id": key.id,
                    "name": key.name,
                    "type": key.type,
                    "api_key": mask_key(key.api_key),
                    "workspace_id": key.workspace_id,
                    "workspace_name": workspace_name,
                    "created_at": key.created_at,
                    "expires_at": key.expires_at,
                    "user_id": user.id,
                    "user_name": user.name,
                    "user_email": user.email,
                }
            )

        active_system_key = (
            OrgApiKey.no_workspace_objects.filter(
                organization=org,
                deleted=False,
                enabled=True,
                type="system",
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .select_related("minted_by", "workspace")
            .order_by("created_at", "id")
            .first()
        )
        has_active_system_key = active_system_key is not None

        non_system_machine_types = tuple(
            key_type for key_type in TWO_FACTOR_EXEMPT_KEY_TYPES if key_type != "system"
        )
        is_active_minter_member = OrganizationMembership.no_workspace_objects.filter(
            user_id=OuterRef("minted_by_id"),
            organization=org,
            is_active=True,
            deleted=False,
        )
        other_machine_candidates = list(
            OrgApiKey.no_workspace_objects.filter(
                organization=org,
                deleted=False,
                enabled=True,
                type__in=non_system_machine_types,
                minted_by__is_active=True,
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .filter(Exists(is_active_minter_member))
            .select_related("minted_by", "workspace")
            .order_by("created_at", "id")[:AFFECTED_KEYS_MAX_ROWS]
        )
        machine_candidates = (
            [active_system_key, *other_machine_candidates]
            if active_system_key is not None
            else other_machine_candidates
        )

        candidate_ids = [key.id for key in machine_candidates]
        mint_audit_2fa: dict[object, bool] = {}
        mint_audit_actor: dict[object, User] = {}
        if candidate_ids:
            for entry in (
                AuditLog.objects.filter(
                    organization=org,
                    action__in=(
                        AuditAction.API_KEY_CREATED,
                        AuditAction.SYSTEM_KEY_ROTATED,
                    ),
                    target_id__in=candidate_ids,
                )
                .select_related("actor")
                .order_by("created_at")
            ):
                if entry.actor is not None:
                    mint_audit_actor[entry.target_id] = entry.actor
                changes = entry.changes
                if not isinstance(changes, dict):
                    continue
                minted_with_2fa = changes.get("minted_with_2fa")
                if isinstance(minted_with_2fa, bool):
                    mint_audit_2fa[entry.target_id] = minted_with_2fa

        fallback_minter_ids = {
            key.minted_by_id
            for key in machine_candidates
            if key.id not in mint_audit_2fa and key.minted_by_id is not None
        }
        earliest_2fa_by_user: dict[object, datetime] = {}
        if fallback_minter_ids:
            for user_id, created_at in UserTOTPDevice.objects.filter(
                user_id__in=fallback_minter_ids, confirmed=True
            ).values_list("user_id", "created_at"):
                prev = earliest_2fa_by_user.get(user_id)
                if prev is None or created_at < prev:
                    earliest_2fa_by_user[user_id] = created_at
            for user_id, created_at in WebAuthnCredential.objects.filter(
                user_id__in=fallback_minter_ids
            ).values_list("user_id", "created_at"):
                prev = earliest_2fa_by_user.get(user_id)
                if prev is None or created_at < prev:
                    earliest_2fa_by_user[user_id] = created_at

        system_key_read_rows: list[dict[str, object]] = []
        if active_system_key is not None:
            masked_system_key = mask_key(active_system_key.api_key)
            read_logs = (
                AuditLog.objects.filter(
                    organization=org,
                    action=AuditAction.SYSTEM_KEY_READ,
                    target_id=active_system_key.id,
                    changes__had_2fa=False,
                )
                .select_related("actor")
                .order_by("-created_at", "-id")[:AFFECTED_KEYS_MAX_ROWS]
            )
            for entry in read_logs:
                actor = entry.actor
                system_key_read_rows.append(
                    {
                        "id": entry.id,
                        "key_id": active_system_key.id,
                        "api_key": masked_system_key,
                        "read_at": entry.created_at,
                        "user_id": actor.id if actor is not None else None,
                        "user_name": actor.name if actor is not None else None,
                        "user_email": actor.email if actor is not None else None,
                    }
                )

        machine_rows: list[dict[str, object]] = []
        for key in machine_candidates:
            has_audit = key.id in mint_audit_2fa
            if has_audit:
                minted_without_2fa = not mint_audit_2fa[key.id]
            elif key.minted_by_id is None:
                minted_without_2fa = False
            else:
                earliest = earliest_2fa_by_user.get(key.minted_by_id)
                minted_without_2fa = earliest is None or earliest > key.created_at

            reason: str | None = None
            if minted_without_2fa:
                reason = "minted_without_2fa"
            elif key.type == "system":
                if system_key_read_rows:
                    reason = "read_without_2fa"
                elif not has_audit:
                    reason = "untraced_history"

            if reason is None:
                continue

            minter = key.minted_by or mint_audit_actor.get(key.id)
            workspace = key.workspace
            machine_rows.append(
                {
                    "id": key.id,
                    "name": key.name,
                    "type": key.type,
                    "api_key": mask_key(key.api_key),
                    "workspace_id": key.workspace_id,
                    "workspace_name": (
                        (workspace.display_name or workspace.name)
                        if workspace is not None
                        else None
                    ),
                    "created_at": key.created_at,
                    "expires_at": key.expires_at,
                    "minted_by_id": minter.id if minter is not None else None,
                    "minted_by_name": minter.name if minter is not None else None,
                    "minted_by_email": minter.email if minter is not None else None,
                    "reason": reason,
                    "can_rotate": key.type == "system",
                }
            )
            if len(machine_rows) >= AFFECTED_KEYS_MAX_ROWS:
                break

        return Response(
            {
                "require_2fa": org.require_2fa,
                "status": policy_status,
                "grace_ends_at": grace_end,
                "keys": rows,
                "machine_keys": machine_rows,
                "system_key_reads": system_key_read_rows,
                "has_active_system_key": has_active_system_key,
            }
        )
