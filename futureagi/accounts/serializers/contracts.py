from rest_framework import serializers

from accounts.models.waitlist import (
    WaitlistNeededBy,
    WaitlistRejectionReason,
    WaitlistStage,
    WaitlistStatus,
)
from tfc.utils.api_serializers import ApiErrorResponseSerializer, EmptyRequestSerializer
from tfc.utils.email_fields import IDNAEmailField

ACCOUNTS_ERROR_RESULT_SCHEMA = {
    "type": "object",
    "description": ("String error message or structured account/login error metadata."),
    "x-string-or-object": True,
    "properties": {
        "error": {"type": "string"},
        "error_code": {"type": "string"},
        "message": {"type": "string"},
        "blocked": {"type": "boolean"},
        "block_time": {"type": "integer"},
        "block_time_remaining": {"type": "integer"},
    },
}


class AccountsErrorResultField(serializers.JSONField):
    """Account error result supports legacy strings and coded login objects."""

    class Meta:
        swagger_schema_fields = ACCOUNTS_ERROR_RESULT_SCHEMA


class AccountsErrorResponseSerializer(ApiErrorResponseSerializer):
    """Accounts error envelope; kept named for generated API docs."""

    result = AccountsErrorResultField(required=False, allow_null=True)


class AccountsEmptyRequestSerializer(EmptyRequestSerializer):
    """No-body accounts action request; rejects any submitted body fields."""


class AccountsJSONRequestSerializer(serializers.Serializer):
    class Meta:
        swagger_schema_fields = {
            "type": "object",
            "additionalProperties": True,
        }


class SignupRequestSerializer(serializers.Serializer):
    email = IDNAEmailField()
    full_name = serializers.CharField()
    company_name = serializers.CharField(required=False, allow_blank=True)
    password = serializers.CharField(required=False, allow_blank=True, write_only=True)
    allow_email = serializers.BooleanField(required=False, default=False)
    recaptcha_response = serializers.CharField(required=False, allow_blank=True)


class LogoutRequestSerializer(serializers.Serializer):
    refresh = serializers.CharField(required=False, allow_blank=True)


class AccountsJSONResponseSerializer(serializers.Serializer):
    status = serializers.JSONField(required=False)
    result = serializers.JSONField(required=False, allow_null=True)
    data = serializers.JSONField(required=False, allow_null=True)
    detail = serializers.JSONField(required=False, allow_null=True)
    message = serializers.JSONField(required=False, allow_null=True)
    error = serializers.JSONField(required=False, allow_null=True)


class AccountsTokenPairResponseSerializer(serializers.Serializer):
    access = serializers.CharField(required=False)
    refresh = serializers.CharField(required=False)
    requires_two_factor = serializers.BooleanField(required=False)
    challenge_token = serializers.UUIDField(required=False)
    methods = serializers.ListField(child=serializers.CharField(), required=False)
    requires_org_setup = serializers.BooleanField(required=False)
    message = serializers.CharField(required=False)
    new_org = serializers.BooleanField(required=False)
    org_name = serializers.CharField(required=False)
    is_first_login = serializers.BooleanField(required=False)
    recovery_codes_warning = serializers.CharField(required=False)


class AccountsAccessTokenResponseSerializer(serializers.Serializer):
    access = serializers.CharField()


class LoginRequestSerializer(serializers.Serializer):
    email = IDNAEmailField()
    password = serializers.CharField()
    remember_me = serializers.BooleanField(required=False, default=False)
    recaptcha_response = serializers.CharField(required=False, allow_blank=True)


class TokenRefreshRequestSerializer(serializers.Serializer):
    # The web app sends none: its refresh token is in the fi_refresh cookie
    # (accounts/middleware/refresh_cookie.py).
    refresh = serializers.CharField(required=False, allow_blank=True)
    recaptcha_response = serializers.CharField(required=False, allow_blank=True)
    localhost_bypass = serializers.BooleanField(required=False, default=False)


class TimezoneRequestSerializer(serializers.Serializer):
    timezone = serializers.CharField(max_length=64)


class TimezoneResponseSerializer(serializers.Serializer):
    timezone = serializers.CharField()


class EmailLinkQuerySerializer(serializers.Serializer):
    """Query of an emailed notification link: the token signs who and what."""

    token = serializers.CharField(
        allow_blank=True, help_text="Signed token from the emailed link."
    )


class SnoozeLinkQuerySerializer(EmailLinkQuerySerializer):
    days = serializers.IntegerField(
        required=False, help_text="Days to pause realtime digests, 1 to 30 (default 7)."
    )


class SnoozeRequestSerializer(serializers.Serializer):
    """Form body of the snooze page's Pause button."""

    action = serializers.ChoiceField(choices=["snooze"], required=False)


class EmailUnsubscribeRequestSerializer(serializers.Serializer):
    """Form body of the unsubscribe page's buttons, or a mail client's RFC 8058
    one-click POST, which sends ``List-Unsubscribe=One-Click`` and no
    ``action`` and means unsubscribe. A POST with neither changes nothing."""

    action = serializers.ChoiceField(
        choices=["unsubscribe", "resubscribe"], required=False
    )


class AccountsMessageResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class AccountsMessageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AccountsMessageResultSerializer()


class SignupResultSerializer(serializers.Serializer):
    """What signup puts inside the success envelope, which differs by deployment.

    Cloud/EE sends ``message`` — the account exists but needs the emailed
    set-password link. OSS has no SMTP for that link, so the password is set on
    the signup form itself and the new owner is logged straight in: the same
    ``{access, refresh, new_org}`` trio ``POST /accounts/token/`` returns, so a
    caller can route on a signup exactly as it routes on a login.

    Every field is optional because no response carries all of them; which set
    arrives is decided by the deployment, not by the request.
    """

    message = serializers.CharField(required=False)
    access = serializers.CharField(required=False)
    refresh = serializers.CharField(required=False)
    new_org = serializers.BooleanField(required=False)


class SignupResponseSerializer(serializers.Serializer):
    """Both deployments share the standard success envelope; only the contents of
    ``result`` differ. See :class:`SignupResultSerializer`."""

    status = serializers.BooleanField()
    result = SignupResultSerializer()


class AccountsStringResultResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.CharField()


class AccountsDirectMessageResponseSerializer(serializers.Serializer):
    message = serializers.CharField()


class AccountsUserProfileResponseSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True, allow_null=True)
    email = IDNAEmailField()
    org_name = serializers.CharField(allow_blank=True, allow_null=True)
    has_password = serializers.BooleanField()
    signs_in_with_sso = serializers.BooleanField()


class CreatedGatewayKeyRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class AccountsBulkUserMutationItemSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    message = serializers.CharField(required=False)
    error = serializers.CharField(required=False)
    created_gateway_keys = CreatedGatewayKeyRefSerializer(many=True, required=False)


class PublicRegionConfigSerializer(serializers.Serializer):
    code = serializers.CharField()
    label = serializers.CharField()
    app_url = serializers.URLField()


class PublicConfigResultSerializer(serializers.Serializer):
    cloud = serializers.BooleanField()
    region = serializers.CharField(allow_null=True)
    available_regions = PublicRegionConfigSerializer(many=True)


class PublicConfigResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PublicConfigResultSerializer()


class UserChecksResultSerializer(serializers.Serializer):
    keys = serializers.BooleanField()
    dataset = serializers.BooleanField()
    evaluation = serializers.BooleanField()
    experiment = serializers.BooleanField()
    observe = serializers.BooleanField()
    invite = serializers.BooleanField()


class UserChecksResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = UserChecksResultSerializer()


class WaitlistBuildFieldsMixin(serializers.Serializer):
    """Present only for a user's own waitlist entry (launch waitlist on)."""

    building = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    stage = serializers.ChoiceField(
        choices=WaitlistStage.choices,
        required=False,
        allow_null=True,
        allow_blank=True,
    )
    needed_by = serializers.ChoiceField(
        choices=WaitlistNeededBy.choices,
        required=False,
        allow_null=True,
        allow_blank=True,
    )


class UserOnboardingResultSerializer(WaitlistBuildFieldsMixin):
    role = serializers.CharField(allow_blank=True)
    goals = serializers.ListField(child=serializers.CharField())
    completed = serializers.BooleanField()


class UserOnboardingResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = UserOnboardingResultSerializer()


class UserOnboardingDataSerializer(WaitlistBuildFieldsMixin):
    role = serializers.CharField()
    goals = serializers.ListField(child=serializers.CharField())


class UserOnboardingSaveResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    data = UserOnboardingDataSerializer()


class UserOnboardingSaveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = UserOnboardingSaveResultSerializer()


class OrganizationSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    display_name = serializers.CharField(allow_blank=True)
    ws_enabled = serializers.BooleanField(required=False)


class WorkspaceSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    display_name = serializers.CharField(allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    is_default = serializers.BooleanField(required=False)
    allow_production_scenarios = serializers.BooleanField(required=False)


class OrganizationSelectionItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    display_name = serializers.CharField(allow_blank=True)
    role = serializers.CharField(allow_blank=True, allow_null=True)
    level = serializers.IntegerField(allow_null=True)
    is_selected = serializers.BooleanField()


class OrganizationSelectionListResultSerializer(serializers.Serializer):
    organizations = OrganizationSelectionItemSerializer(many=True)
    total_count = serializers.IntegerField()


class OrganizationSelectionListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = OrganizationSelectionListResultSerializer()


class OrganizationSelectResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    organization = OrganizationSummarySerializer()


class OrganizationSelectResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = OrganizationSelectResultSerializer()


class OrganizationSwitchResultSerializer(serializers.Serializer):
    organization = OrganizationSummarySerializer()
    org_role = serializers.CharField(allow_blank=True, allow_null=True)
    org_level = serializers.IntegerField(allow_null=True)
    workspace_role = serializers.CharField(allow_blank=True, allow_null=True)
    workspace = WorkspaceSummarySerializer(required=False)


class OrganizationSwitchResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = OrganizationSwitchResultSerializer()


class CurrentOrganizationResultSerializer(serializers.Serializer):
    organization = OrganizationSummarySerializer(allow_null=True)
    role = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    level = serializers.IntegerField(required=False, allow_null=True)
    source = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    message = serializers.CharField(required=False)


class CurrentOrganizationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = CurrentOrganizationResultSerializer()


class OrganizationCreateResultSerializer(serializers.Serializer):
    organization_id = serializers.UUIDField()
    organization_name = serializers.CharField(allow_blank=True)
    workspace_id = serializers.UUIDField()
    message = serializers.CharField()


class OrganizationCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = OrganizationCreateResultSerializer()


class OrganizationUpdateResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    display_name = serializers.CharField(allow_blank=True)


class OrganizationUpdateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = OrganizationUpdateResultSerializer()


class AdditionalOrganizationCreateResultSerializer(serializers.Serializer):
    organization = OrganizationSummarySerializer()
    workspace = WorkspaceSummarySerializer()
    message = serializers.CharField()


class AdditionalOrganizationCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AdditionalOrganizationCreateResultSerializer()


class AWSOnboardingExchangeResponseSerializer(serializers.Serializer):
    onboarding_attempt = serializers.CharField()


class AWSMarketplaceSignupResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    user_email = IDNAEmailField()


class AWSMarketplaceSignupResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AWSMarketplaceSignupResultSerializer()


class AWSMarketplaceLaunchClaimResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    linked = serializers.BooleanField()


class AWSMarketplaceLaunchClaimResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AWSMarketplaceLaunchClaimResultSerializer()


class GCPMarketplaceSignupResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    user_email = IDNAEmailField()


class GCPMarketplaceSignupResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = GCPMarketplaceSignupResultSerializer()


class OrganizationNameRequestSerializer(serializers.Serializer):
    organization_name = serializers.CharField(required=False, allow_blank=True)


class OrganizationCreateRequestSerializer(serializers.Serializer):
    name = serializers.CharField()
    display_name = serializers.CharField(required=False, allow_blank=True)


class OrganizationUpdateRequestSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, allow_blank=True)
    display_name = serializers.CharField(required=False, allow_blank=True)


class OrganizationSwitchRequestSerializer(serializers.Serializer):
    organization_id = serializers.UUIDField()


class UserFullNameUpdateRequestSerializer(serializers.Serializer):
    full_name = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False, allow_blank=True)


class PasswordResetInitiateRequestSerializer(serializers.Serializer):
    email = IDNAEmailField()


class PasswordResetInitiateResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    reset_link = serializers.CharField(
        required=False,
        help_text=(
            "Password-reset link, returned on OSS deployments only, where SMTP "
            "is usually not configured and the emailed link would never arrive. "
            "Never present on Cloud/EE, and never present for an email with no "
            "matching account. Treat as a credential: anyone holding it can set "
            "that account's password."
        ),
    )


class PasswordResetInitiateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PasswordResetInitiateResultSerializer()


class PasswordResetConfirmRequestSerializer(serializers.Serializer):
    new_password = serializers.CharField(write_only=True)
    repeat_password = serializers.CharField(write_only=True)


class ChangePasswordRequestSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True)
    repeat_password = serializers.CharField(write_only=True)


class ChangePasswordResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    access = serializers.CharField(required=False)
    refresh = serializers.CharField(required=False)


class ChangePasswordResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ChangePasswordResultSerializer()


class AcceptInvitationRequestSerializer(serializers.Serializer):
    new_password = serializers.CharField(write_only=True)
    repeat_password = serializers.CharField(write_only=True)


class UserIdsRequestSerializer(serializers.Serializer):
    user_ids = serializers.ListField(child=serializers.UUIDField())


class WorkspaceCreateRequestSerializer(serializers.Serializer):
    name = serializers.CharField()
    display_name = serializers.CharField(required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    emails = serializers.ListField(child=IDNAEmailField(), required=False, default=list)
    role = serializers.CharField(required=False, allow_blank=True)


class WorkspaceUpdateRequestSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, allow_blank=True)
    display_name = serializers.CharField(required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    allow_production_scenarios = serializers.BooleanField(required=False)


class WorkspaceMembersRequestSerializer(serializers.Serializer):
    users = serializers.ListField(child=serializers.DictField())


class AWSMarketplaceTokenFormSerializer(serializers.Serializer):
    x_amzn_marketplace_token = serializers.CharField()
    x_amzn_marketplace_product_id = serializers.CharField(required=False)
    x_amzn_marketplace_agreement_id = serializers.CharField(required=False)


class AWSOnboardingExchangeRequestSerializer(serializers.Serializer):
    code = serializers.CharField()


class AWSMarketplaceSignupRequestSerializer(serializers.Serializer):
    onboarding_token = serializers.CharField()
    email = IDNAEmailField()
    full_name = serializers.CharField()


class AWSMarketplaceLaunchRequestSerializer(serializers.Serializer):
    x_amzn_marketplace_token = serializers.CharField()


class AWSMarketplaceLaunchClaimRequestSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=128, trim_whitespace=True)


class GCPMarketplaceTokenFormSerializer(serializers.Serializer):
    x_gcp_marketplace_token = serializers.CharField()


class GCPMarketplaceSignupRequestSerializer(serializers.Serializer):
    onboarding_token = serializers.CharField()
    email = IDNAEmailField()
    full_name = serializers.CharField()


class WebAuthnRelyingPartySerializer(serializers.Serializer):
    id = serializers.CharField(required=False)
    name = serializers.CharField(required=False)


class WebAuthnUserSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    displayName = serializers.CharField(required=False)


class WebAuthnCredentialDescriptorSerializer(serializers.Serializer):
    type = serializers.CharField()
    id = serializers.CharField()
    transports = serializers.ListField(child=serializers.CharField(), required=False)


class WebAuthnPublicKeyCredentialParamSerializer(serializers.Serializer):
    type = serializers.CharField()
    alg = serializers.IntegerField()


class WebAuthnAuthenticatorSelectionSerializer(serializers.Serializer):
    authenticatorAttachment = serializers.CharField(required=False)
    residentKey = serializers.CharField(required=False)
    requireResidentKey = serializers.BooleanField(required=False)
    userVerification = serializers.CharField(required=False)


class WebAuthnExtensionsSerializer(serializers.Serializer):
    appid = serializers.CharField(required=False)
    credProps = serializers.BooleanField(required=False)
    uvm = serializers.BooleanField(required=False)


class PasskeyOptionsResponseSerializer(serializers.Serializer):
    challenge = serializers.CharField()
    timeout = serializers.IntegerField(required=False)
    rp = WebAuthnRelyingPartySerializer(required=False)
    user = WebAuthnUserSerializer(required=False)
    pubKeyCredParams = WebAuthnPublicKeyCredentialParamSerializer(
        many=True, required=False
    )
    excludeCredentials = WebAuthnCredentialDescriptorSerializer(
        many=True, required=False
    )
    allowCredentials = WebAuthnCredentialDescriptorSerializer(many=True, required=False)
    authenticatorSelection = WebAuthnAuthenticatorSelectionSerializer(required=False)
    attestation = serializers.CharField(required=False)
    rpId = serializers.CharField(required=False)
    userVerification = serializers.CharField(required=False)
    extensions = WebAuthnExtensionsSerializer(required=False)
    session_id = serializers.UUIDField(required=False)


class PasskeyCredentialRequestSerializer(serializers.Serializer):
    credential = serializers.JSONField()
    session_id = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(max_length=255, required=False, allow_blank=True)


class TwoFactorPasskeyVerifyRequestSerializer(serializers.Serializer):
    challenge_token = serializers.UUIDField()
    credential = serializers.JSONField()
    session_id = serializers.CharField(required=False, allow_blank=True)


class PasskeyRenameRequestSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)


class PasskeyListResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    created_at = serializers.DateTimeField()
    last_used_at = serializers.DateTimeField(allow_null=True)


class TOTPSetupResponseSerializer(serializers.Serializer):
    qr_code = serializers.CharField()
    secret = serializers.CharField()
    provisioning_uri = serializers.CharField()


class TOTPConfirmResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField()
    recovery_codes = serializers.ListField(child=serializers.CharField())


class TOTPDisableResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField()


class RecoveryCodesRemainingResponseSerializer(serializers.Serializer):
    remaining = serializers.IntegerField()


class RecoveryCodesRegenerateResponseSerializer(serializers.Serializer):
    recovery_codes = serializers.ListField(child=serializers.CharField())


class OrgTwoFactorPolicyResponseSerializer(serializers.Serializer):
    require_2fa = serializers.BooleanField()
    require_2fa_grace_period_days = serializers.IntegerField()
    require_2fa_enforced_at = serializers.DateTimeField(allow_null=True)


class OrgTwoFactorAffectedKeySerializer(serializers.Serializer):
    """A personal API key whose user has no second factor."""

    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)
    type = serializers.CharField()
    api_key = serializers.CharField(help_text="The key's public part, masked.")
    workspace_id = serializers.UUIDField(allow_null=True)
    workspace_name = serializers.CharField(allow_null=True, allow_blank=True)
    created_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField(allow_null=True)
    user_id = serializers.UUIDField()
    user_name = serializers.CharField(allow_blank=True)
    user_email = serializers.CharField()


class OrgTwoFactorAffectedMachineKeySerializer(serializers.Serializer):
    """A machine API key minted or read without two-factor authentication."""

    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)
    type = serializers.ChoiceField(choices=["system", "coding_agent", "rl_trainer"])
    api_key = serializers.CharField(help_text="The key's public part, masked.")
    workspace_id = serializers.UUIDField(allow_null=True)
    workspace_name = serializers.CharField(allow_null=True, allow_blank=True)
    created_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField(allow_null=True)
    minted_by_id = serializers.UUIDField(allow_null=True)
    minted_by_name = serializers.CharField(allow_null=True, allow_blank=True)
    minted_by_email = serializers.CharField(allow_null=True, allow_blank=True)
    reason = serializers.ChoiceField(
        choices=["minted_without_2fa", "read_without_2fa", "untraced_history"]
    )
    can_rotate = serializers.BooleanField()


class OrgTwoFactorSystemKeyReadSerializer(serializers.Serializer):
    """A recorded read of the active system key by a user without 2FA."""

    id = serializers.UUIDField()
    key_id = serializers.UUIDField()
    api_key = serializers.CharField(help_text="The key's public part, masked.")
    read_at = serializers.DateTimeField()
    user_id = serializers.UUIDField(allow_null=True)
    user_name = serializers.CharField(allow_null=True, allow_blank=True)
    user_email = serializers.CharField(allow_null=True, allow_blank=True)


class OrgTwoFactorAffectedKeysResponseSerializer(serializers.Serializer):
    """API keys relevant to the organization's Require-2FA policy.

    Personal keys are listed whatever the policy's state, so admins can preview
    it; machine keys minted without 2FA and recorded non-2FA reads of the active
    system key are included alongside them.
    """

    require_2fa = serializers.BooleanField()
    status = serializers.ChoiceField(choices=["off", "grace", "enforced"])
    grace_ends_at = serializers.DateTimeField(allow_null=True)
    keys = OrgTwoFactorAffectedKeySerializer(many=True)
    machine_keys = OrgTwoFactorAffectedMachineKeySerializer(many=True)
    system_key_reads = OrgTwoFactorSystemKeyReadSerializer(many=True)
    has_active_system_key = serializers.BooleanField()


class PasskeyRegisterVerifyResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    created_at = serializers.DateTimeField()
    recovery_codes = serializers.ListField(
        child=serializers.CharField(), required=False
    )


class PasskeyRenameResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class SecretKeyDataResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    api_key = serializers.CharField()
    secret_key = serializers.CharField()


class SecretKeysResponseSerializer(serializers.Serializer):
    status = serializers.CharField()
    data = SecretKeyDataResponseSerializer()


class SystemKeyRotateDataSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    api_key = serializers.CharField()
    secret_key = serializers.CharField()
    previous_key_id = serializers.UUIDField()
    rotated_at = serializers.DateTimeField()


class SystemKeyRotateResponseSerializer(serializers.Serializer):
    status = serializers.CharField()
    data = SystemKeyRotateDataSerializer()  # type: ignore[assignment]


class SecretKeyListMetadataSerializer(serializers.Serializer):
    total_rows = serializers.IntegerField()
    total_pages = serializers.IntegerField()
    page_number = serializers.IntegerField()
    page_size = serializers.IntegerField()


class SecretKeyListItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    key_name = serializers.CharField(allow_blank=True, allow_null=True)
    api_key = serializers.CharField()
    secret_key = serializers.CharField()
    created_by = serializers.CharField(allow_null=True)
    created_at = serializers.DateTimeField()
    enabled = serializers.BooleanField()
    type = serializers.CharField()
    can_switch = serializers.BooleanField()
    expires_at = serializers.DateTimeField(allow_null=True)
    is_expired = serializers.BooleanField()
    scope = serializers.CharField(required=False)
    retired_at = serializers.DateTimeField(allow_null=True, required=False)


class SecretKeyListResultSerializer(serializers.Serializer):
    metadata = SecretKeyListMetadataSerializer()
    table = SecretKeyListItemSerializer(many=True)


class SecretKeyListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SecretKeyListResultSerializer()


class SecretKeyCreateResultSerializer(serializers.Serializer):
    key_id = serializers.UUIDField()
    key_name = serializers.CharField()
    api_key = serializers.CharField()
    masked_api_key = serializers.CharField()
    secret_key = serializers.CharField()
    masked_secret_key = serializers.CharField()
    expires_at = serializers.DateTimeField(allow_null=True)
    scope = serializers.CharField(required=False)


class SecretKeyCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SecretKeyCreateResultSerializer()


class AcceptInvitationPreviewResponseSerializer(serializers.Serializer):
    valid = serializers.BooleanField()
    email = IDNAEmailField()
    org_name = serializers.CharField()


class UserInfoOrganizationSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    display_name = serializers.CharField(allow_blank=True)
    ws_enabled = serializers.BooleanField(required=False)


class UserInfoTwoFactorMethodsSerializer(serializers.Serializer):
    totp = serializers.BooleanField()
    passkey = serializers.BooleanField()


class UserInfoResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = IDNAEmailField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    organization_role = serializers.CharField(allow_blank=True, allow_null=True)
    organization = UserInfoOrganizationSerializer(allow_null=True)
    created_at = serializers.DateTimeField()
    status = serializers.CharField()
    role = serializers.CharField(allow_blank=True, allow_null=True)
    goals = serializers.ListField(child=serializers.CharField(), required=False)
    remember_me = serializers.BooleanField()
    get_started_completed = serializers.BooleanField()
    onboarding_completed = serializers.BooleanField()
    ws_enabled = serializers.BooleanField()
    requires_org_setup = serializers.BooleanField(required=False)
    default_workspace_id = serializers.UUIDField(allow_null=True)
    default_workspace_name = serializers.CharField(allow_null=True, allow_blank=True)
    default_workspace_display_name = serializers.CharField(
        allow_null=True, allow_blank=True
    )
    default_workspace_role = serializers.CharField(allow_null=True, allow_blank=True)
    org_level = serializers.IntegerField(allow_null=True)
    ws_level = serializers.IntegerField(allow_null=True)
    effective_level = serializers.IntegerField(allow_null=True)
    has_2fa_enabled = serializers.BooleanField(required=False)
    two_factor_methods = UserInfoTwoFactorMethodsSerializer(required=False)
    org_2fa_required = serializers.BooleanField(required=False)
    org_2fa_grace_ends_at = serializers.DateTimeField(required=False)
    restrict_simulate_to_environments = serializers.BooleanField()
    waitlist_status = serializers.ChoiceField(
        choices=WaitlistStatus.choices, allow_null=True
    )
    profiling_step = serializers.ChoiceField(
        choices=["role", "goals", "building", "done"]
    )
    org_setup_pending = serializers.BooleanField(allow_null=True)


class WaitlistStateSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=WaitlistStatus.choices)
    post_url = serializers.CharField(allow_null=True)
    rejection_reason = serializers.ChoiceField(
        choices=WaitlistRejectionReason.choices, allow_null=True
    )
    call_url = serializers.CharField(allow_null=True)
    building = serializers.CharField(allow_blank=True)


class WaitlistStateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WaitlistStateSerializer()


class WaitlistPostRequestSerializer(serializers.Serializer):
    url = serializers.CharField(max_length=512, trim_whitespace=True)


class AccountOrganizationDetailSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    created_at = serializers.DateTimeField(required=False)
    name = serializers.CharField()
    display_name = serializers.CharField(allow_blank=True)
    is_new = serializers.BooleanField(required=False)
    ws_enabled = serializers.BooleanField(required=False)
    region = serializers.CharField(required=False)
    require_2fa = serializers.BooleanField(required=False)
    require_2fa_grace_period_days = serializers.IntegerField(required=False)
    require_2fa_enforced_at = serializers.DateTimeField(required=False, allow_null=True)


class AccountUserItemResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = IDNAEmailField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    organization_role = serializers.CharField(allow_blank=True, allow_null=True)
    organization = AccountOrganizationDetailSerializer(allow_null=True)
    created_at = serializers.DateTimeField()
    status = serializers.CharField()
    role = serializers.CharField(allow_blank=True, allow_null=True)
    goals = serializers.ListField(child=serializers.CharField(), required=False)


class WorkspaceAdminSummarySerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True, allow_null=True)
    id = serializers.UUIDField()


class WorkspaceListItemResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    display_name = serializers.CharField(allow_blank=True)
    admin_names = WorkspaceAdminSummarySerializer(many=True, required=False)
    start_data = serializers.CharField(required=False, allow_blank=True)
    last_update_date = serializers.CharField(required=False, allow_blank=True)
    invite_link = serializers.CharField(required=False, allow_blank=True)
    user_ws_level = serializers.IntegerField(required=False, allow_null=True)
    user_ws_role = serializers.CharField(required=False, allow_null=True)


class WorkspaceListPaginatedResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    results = WorkspaceListItemResponseSerializer(many=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()


class WorkspaceInviteResultItemSerializer(serializers.Serializer):
    email = IDNAEmailField()
    status = serializers.CharField()
    workspaces = serializers.ListField(child=serializers.UUIDField())
    select_all = serializers.BooleanField()
    total_workspaces = serializers.IntegerField()


class WorkspaceInviteErrorItemSerializer(serializers.Serializer):
    email = IDNAEmailField(required=False)
    error = serializers.CharField()


class WorkspaceInviteResultSerializer(serializers.Serializer):
    results = WorkspaceInviteResultItemSerializer(many=True)
    total_invited = serializers.IntegerField()
    select_all = serializers.BooleanField()
    total_workspaces = serializers.IntegerField()
    errors = WorkspaceInviteErrorItemSerializer(many=True, required=False)


class WorkspaceInviteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WorkspaceInviteResultSerializer()


class UserListItemResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    email = IDNAEmailField()
    role = serializers.CharField(allow_blank=True, allow_null=True)
    status = serializers.CharField()
    start_date = serializers.CharField(allow_blank=True)
    last_updated_date = serializers.CharField(allow_blank=True)
    workspace_role = serializers.CharField(required=False, allow_null=True)
    workspace_member_since = serializers.CharField(required=False, allow_blank=True)
    invited_by = serializers.CharField(required=False, allow_null=True)


class UserListPaginatedResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    results = UserListItemResponseSerializer(many=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()


class UserRoleUpdateResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    user_id = serializers.UUIDField()
    new_role = serializers.CharField()
    workspace_role = serializers.CharField(required=False, allow_null=True)
    workspace = serializers.CharField(required=False, allow_null=True)
    level = serializers.CharField()


class UserRoleUpdateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = UserRoleUpdateResultSerializer()


class ResendInviteResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    user_id = serializers.UUIDField()
    workspace = serializers.CharField(required=False)


class ResendInviteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ResendInviteResultSerializer()


class DeleteUserResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    user_id = serializers.UUIDField()
    workspace = serializers.CharField(required=False)
    level = serializers.CharField()


class DeleteUserResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DeleteUserResultSerializer()


class DeactivateUserResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    user_id = serializers.UUIDField()
    user_email = IDNAEmailField()
    user_name = serializers.CharField(allow_blank=True, allow_null=True)


class DeactivateUserResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DeactivateUserResultSerializer()


class SwitchWorkspaceResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    workspace = WorkspaceSummarySerializer()
    user_role = serializers.CharField()
    access_type = serializers.CharField()
    organization = serializers.CharField()


class SwitchWorkspaceResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SwitchWorkspaceResultSerializer()


class TeamWorkspaceSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    role = serializers.CharField()


class TeamUserItemResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = IDNAEmailField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    organization_role = serializers.CharField(allow_blank=True, allow_null=True)
    organization = AccountOrganizationDetailSerializer(required=False, allow_null=True)
    created_at = serializers.CharField()
    status = serializers.CharField()
    role = serializers.CharField(allow_blank=True, allow_null=True)
    goals = serializers.ListField(child=serializers.CharField(), required=False)
    membership_type = serializers.CharField(required=False)
    workspace_role = serializers.CharField(required=False, allow_null=True)
    workspace_member = serializers.BooleanField(required=False)
    workspaces = TeamWorkspaceSummarySerializer(many=True, required=False)


class TeamUsersResultSerializer(serializers.Serializer):
    org_name = serializers.CharField()
    workspace_name = serializers.CharField(required=False)
    results = TeamUserItemResponseSerializer(many=True)
    total = serializers.IntegerField()


class TeamUsersResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TeamUsersResultSerializer()


class TeamCreateErrorItemSerializer(serializers.Serializer):
    index = serializers.IntegerField(required=False)
    email = IDNAEmailField(required=False)
    error = serializers.CharField()


class TeamCreatedMemberResponseSerializer(AccountUserItemResponseSerializer):
    goals = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True
    )
    invite_email_warning = serializers.CharField(
        required=False,
        help_text="Member was added, but the invitation email could not be sent.",
    )


class TeamCreateResultSerializer(serializers.Serializer):
    created_members = TeamCreatedMemberResponseSerializer(many=True)
    workspace = WorkspaceSummarySerializer()
    errors = TeamCreateErrorItemSerializer(many=True, required=False)


class TeamCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TeamCreateResultSerializer()


class TeamCreateErrorResultField(AccountsErrorResultField):
    """Preserve validation strings and structured per-member partial outcomes."""

    class Meta:
        swagger_schema_fields = {
            **ACCOUNTS_ERROR_RESULT_SCHEMA,
            "properties": {
                **ACCOUNTS_ERROR_RESULT_SCHEMA["properties"],
                "created_members": {
                    "type": "array",
                    "items": {"$ref": "#/definitions/TeamCreatedMemberResponse"},
                },
                "workspace": {"$ref": "#/definitions/WorkspaceSummary"},
                "errors": {
                    "type": "array",
                    "items": {"$ref": "#/definitions/TeamCreateErrorItem"},
                },
            },
        }


class TeamCreateErrorResponseSerializer(AccountsErrorResponseSerializer):
    result = TeamCreateErrorResultField(required=False, allow_null=True)


class TeamRemoveResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    removed_from = serializers.CharField()


class TeamRemoveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TeamRemoveResultSerializer()


class WorkspaceManagementItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    display_name = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    is_default = serializers.BooleanField()
    allow_production_scenarios = serializers.BooleanField()
    member_count = serializers.IntegerField()
    created_at = serializers.CharField()
    created_by = serializers.CharField(allow_blank=True, allow_null=True)


class WorkspaceManagementListResultSerializer(serializers.Serializer):
    organization = serializers.CharField()
    workspaces = WorkspaceManagementItemSerializer(many=True)
    total = serializers.IntegerField()


class WorkspaceManagementListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WorkspaceManagementListResultSerializer()


class WorkspaceCreateUserErrorSerializer(serializers.Serializer):
    email = IDNAEmailField()
    error = serializers.CharField()


class WorkspaceCreateResultSerializer(serializers.Serializer):
    workspace = WorkspaceSummarySerializer()
    message = serializers.CharField()
    added_users = serializers.ListField(child=IDNAEmailField())
    created_users = serializers.ListField(child=IDNAEmailField())
    total_users_added = serializers.IntegerField()
    total_users_created = serializers.IntegerField()
    failed_users = WorkspaceCreateUserErrorSerializer(many=True)
    other_org_users = WorkspaceCreateUserErrorSerializer(many=True)


class WorkspaceCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WorkspaceCreateResultSerializer()


class WorkspaceUpdateResultSerializer(serializers.Serializer):
    workspace = WorkspaceSummarySerializer()
    message = serializers.CharField()


class WorkspaceUpdateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WorkspaceUpdateResultSerializer()


class WorkspaceDeleteResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class WorkspaceDeleteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WorkspaceDeleteResultSerializer()


class WorkspaceMemberItemSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    email = IDNAEmailField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    role = serializers.CharField()
    joined_at = serializers.CharField()
    invited_by = serializers.CharField(allow_null=True)


class WorkspaceMembersListResultSerializer(serializers.Serializer):
    workspace = WorkspaceSummarySerializer()
    members = WorkspaceMemberItemSerializer(many=True)
    total = serializers.IntegerField()


class WorkspaceMembersListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WorkspaceMembersListResultSerializer()


class WorkspaceMemberAddedItemSerializer(serializers.Serializer):
    email = IDNAEmailField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    role = serializers.CharField()
    action = serializers.CharField()


class WorkspaceMemberAddErrorSerializer(serializers.Serializer):
    email = IDNAEmailField(required=False, allow_blank=True)
    error = serializers.CharField()


class WorkspaceMembersAddResultSerializer(serializers.Serializer):
    workspace = WorkspaceSummarySerializer()
    added_users = WorkspaceMemberAddedItemSerializer(many=True)
    errors = WorkspaceMemberAddErrorSerializer(many=True, required=False)


class WorkspaceMembersAddResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = WorkspaceMembersAddResultSerializer()


class WorkspaceMemberRemoveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AccountsMessageResultSerializer()


class AccountsPaginatedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(required=False)
    result = serializers.JSONField(required=False, allow_null=True)
    metadata = serializers.JSONField(required=False, allow_null=True)
    table = serializers.JSONField(required=False, allow_null=True)


ACCOUNTS_ERROR_RESPONSES = {
    400: AccountsErrorResponseSerializer,
    401: AccountsErrorResponseSerializer,
    403: AccountsErrorResponseSerializer,
    404: AccountsErrorResponseSerializer,
    500: AccountsErrorResponseSerializer,
}
