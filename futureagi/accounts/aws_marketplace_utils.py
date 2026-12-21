import hashlib
import json
import secrets
import uuid as _uuid
from datetime import date, datetime

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils.functional import SimpleLazyObject

from accounts.models.aws_marketplace import AWSMarketplaceCustomer, SubscriptionStatus
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.services.aws_marketplace import (
    AWSMarketplaceNotConfigured,
    AWSMarketplaceService,
)
from accounts.utils import (
    SIGNUP_DOMAIN_BLOCKED_MESSAGE,
    is_blocked_email_domain,
    is_disposable_email_domain,
    process_post_registration,
)
from tfc.constants.email import normalize_email_domain
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import restored_workspace_context

logger = structlog.get_logger(__name__)
try:
    from ee.usage.models.usage import (
        OrganizationSubscription,
        SubscriptionTier,
        SubscriptionTierChoices,
    )
except ImportError:
    OrganizationSubscription = None
    SubscriptionTier = None
    SubscriptionTierChoices = None
try:
    from ee.usage.utils.usage_entries import (
        create_organization_subscription_if_not_exists,
    )
except ImportError:
    create_organization_subscription_if_not_exists = None

# Lazy: building boto3 clients at import costs ~8 MB RSS in every process
# and only AWS Marketplace deployments use them.
aws_marketplace_service = SimpleLazyObject(AWSMarketplaceService)


class AWSMarketplaceUserError(ValueError):
    """A sign-up refusal whose message is a fixed literal written here.

    Views may show ``user_message`` to the caller. Any other exception's text
    stays in the server log only.
    """

    def __init__(self, user_message):
        super().__init__(user_message)
        self.user_message = user_message


ONBOARDING_TOKEN_INVALID = "Invalid or expired onboarding token"
ACCOUNT_EMAIL_EXISTS = "An account with this email already exists"
CUSTOMER_HAS_ACCOUNT = "This AWS Marketplace customer already has an account"
DISPOSABLE_EMAIL_NOT_ACCEPTED = "Disposable email addresses are not accepted"
LAUNCH_TOKEN_INVALID = "Invalid or expired AWS Marketplace token"
LAUNCH_PROCESSING_FAILED = "Could not process the marketplace launch."


def registration_token_ref(registration_token):
    """A short sha256 prefix of the registration token, for log correlation.

    Never log the token itself or any of its characters.
    """
    if not isinstance(registration_token, str) or not registration_token:
        return None
    return hashlib.sha256(registration_token.encode("utf-8")).hexdigest()[:12]


def get_aws_customer_defaults(
    customer_aws_account_id, product_code, product_id, agreement_id
):
    defaults = {
        "customer_aws_account_id": customer_aws_account_id,
        "product_code": product_code,
        "product_id": product_id,
        "agreement_id": agreement_id,
        "subscription_status": SubscriptionStatus.SUBSCRIBE_PENDING,
    }

    return defaults


def get_or_create_aws_customer(
    customer_identifier, customer_aws_account_id, product_code, product_id, agreement_id
):
    """
    Return the customer record, creating it (as SUBSCRIBE_PENDING) the first
    time this marketplace customer is seen.

    An existing record is returned unchanged. verify-token is anonymous and its
    product and agreement ids come from the form body, so it must not rewrite
    them or move the subscription status. The status changes only through the
    entitlement path (process_aws_entitlements), which reads AWS itself.
    """
    defaults = get_aws_customer_defaults(
        customer_aws_account_id, product_code, product_id, agreement_id
    )

    # Create the customer unlinked regardless of any ambient request
    # organization/workspace context (e.g., if verify-token is called with a
    # Bearer session). BaseModel.save and post_save signals would otherwise
    # auto-fill organization from the caller's context.
    with restored_workspace_context(workspace=None, organization=None):
        aws_customer, _created = AWSMarketplaceCustomer.objects.get_or_create(
            customer_identifier=customer_identifier,
            defaults=defaults,
        )

    return aws_customer


def create_organization_for_aws_customer(aws_customer, customer_aws_account_id):
    organization_name = f"AWS Account {customer_aws_account_id}"

    organization = Organization.objects.create(
        name=organization_name,
        display_name=organization_name,
        region=settings.REGION,
    )

    aws_customer.organization = organization
    aws_customer.save(update_fields=["organization", "updated_at"])

    create_organization_subscription_if_not_exists(organization)


def create_onboarding_token(aws_customer, customer_identifier, product_code):
    onboarding_token = _uuid.uuid4().hex

    cache_data = {
        "customer_identifier": customer_identifier,
        "organization_id": (
            str(aws_customer.organization.id) if aws_customer.organization else None
        ),
        "product_code": product_code,
    }

    cache.set(
        f"aws_onboard:{onboarding_token}",
        cache_data,
        timeout=15 * 60,
    )

    return onboarding_token


def has_user_in_organization(aws_customer):
    organization = aws_customer.organization
    if not organization:
        return False

    from django.db.models import Q

    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    has_membership_owner = (
        OrganizationMembership.no_workspace_objects.filter(
            organization=organization,
            is_active=True,
            deleted=False,
            user__is_active=True,
        )
        .filter(
            Q(level__gte=Level.OWNER)
            | Q(level__isnull=True, role=OrganizationRoles.OWNER)
        )
        .exists()
    )
    if has_membership_owner:
        return True

    return (
        User.objects.filter(
            organization=organization,
            is_active=True,
            organization_role=OrganizationRoles.OWNER,
        )
        .exclude(organization_memberships__organization=organization)
        .exists()
    )


def onboard_aws_customer(
    customer_identifier, customer_aws_account_id, product_code, product_id, agreement_id
):
    aws_customer = get_or_create_aws_customer(
        customer_identifier,
        customer_aws_account_id,
        product_code,
        product_id,
        agreement_id,
    )

    if not aws_customer.organization:
        with transaction.atomic():
            locked = (
                AWSMarketplaceCustomer.objects.using("default")
                .select_for_update()
                .get(pk=aws_customer.pk)
            )
            if not locked.organization:
                create_organization_for_aws_customer(locked, customer_aws_account_id)
            aws_customer = locked

    onboarding_token = create_onboarding_token(
        aws_customer, customer_identifier, product_code
    )

    has_user = has_user_in_organization(aws_customer)

    return onboarding_token, has_user


def get_onboarding_session(onboarding_token):
    """
    Get the onboarding session from the cache
    """
    onboarding_session = None
    if onboarding_token:
        onboarding_session = cache.get(f"aws_onboard:{onboarding_token}")
        if not onboarding_session:
            raise AWSMarketplaceUserError(ONBOARDING_TOKEN_INVALID)

    customer_identifier = (onboarding_session or {}).get("customer_identifier")
    product_code = (onboarding_session or {}).get("product_code")

    if not product_code:
        raise AWSMarketplaceUserError(ONBOARDING_TOKEN_INVALID)

    return customer_identifier, product_code


def _normalize_email(email):
    return (email or "").strip().lower()


def _reject_disposable_email(email):
    domain = normalize_email_domain(email.rsplit("@", 1)[-1])
    if is_disposable_email_domain(domain):
        raise AWSMarketplaceUserError(DISPOSABLE_EMAIL_NOT_ACCEPTED)
    if is_blocked_email_domain(domain):
        raise AWSMarketplaceUserError(SIGNUP_DOMAIN_BLOCKED_MESSAGE)


def check_if_user_exists(email):
    """
    Check if a user with this email already exists, ignoring case
    """
    if User.objects.filter(email__iexact=_normalize_email(email)).exists():
        raise AWSMarketplaceUserError(ACCOUNT_EMAIL_EXISTS)


def _create_user_account(email, full_name, aws_customer):
    """
    Create a user account. It has no usable password until the owner sets
    one through the link in the welcome email.
    """
    email = _normalize_email(email)

    user = User.objects.create_user(
        email=email,
        name=full_name,
        password=None,
        organization=aws_customer.organization,
        organization_role=OrganizationRoles.OWNER,
    )
    user.set_unusable_password()
    user.save(update_fields=["password"])

    from accounts.models.organization_membership import OrganizationMembership

    OrganizationMembership.objects.get_or_create(
        user=user,
        organization=aws_customer.organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    return user


def process_aws_signup(email, full_name, customer_identifier):
    """
    Process the AWS signup process
    """
    email = _normalize_email(email)
    _reject_disposable_email(email)

    with transaction.atomic():
        aws_customer = (
            AWSMarketplaceCustomer.objects.using("default")
            .select_for_update()
            .get(customer_identifier=customer_identifier)
        )
        if aws_customer.organization_id is not None:
            Organization.objects.using("default").select_for_update(no_key=True).filter(
                pk=aws_customer.organization_id
            ).first()

        if aws_customer.organization is not None and (
            aws_customer.organization.members.exists()
            or has_user_in_organization(aws_customer)
        ):
            raise AWSMarketplaceUserError(CUSTOMER_HAS_ACCOUNT)

        check_if_user_exists(email)
        user = _create_user_account(email, full_name, aws_customer)

    process_post_registration(user.id)

    return aws_customer, user.email


def delete_onboarding_token(onboarding_token):
    """
    Delete the onboarding token from the cache
    """
    cache.delete(f"aws_onboard:{onboarding_token}")


def _serialize_entitlements(entitlements):
    """
    Serialize entitlements to JSON format, handling datetime objects
    """

    serialized = json.loads(
        json.dumps(
            entitlements,
            default=lambda o: o.isoformat() if isinstance(o, datetime | date) else o,
        )
    )

    return serialized


def _get_tier_mapping():
    """
    Get the mapping between AWS dimensions and subscription tiers
    """

    tier_map = {
        "enterprise_plan": SubscriptionTierChoices.CUSTOM.value,
        "pro_plan": SubscriptionTierChoices.BUSINESS.value,
    }

    return tier_map


def _extract_entitlement_info(entitlements):
    """
    Extract dimension and expiration date from the first entitlement
    """

    if not entitlements:
        return None, None

    first_entitlement = entitlements[0]
    dimension = first_entitlement.get("Dimension")
    expiration_date_str = first_entitlement.get("ExpirationDate")

    return dimension, expiration_date_str


def _parse_expiration_date(expiration_date_str):
    """
    Parse expiration date string to date object
    """

    if not expiration_date_str:
        return None

    try:
        if isinstance(expiration_date_str, datetime):
            parsed_date = expiration_date_str.date()
            return parsed_date

        elif isinstance(expiration_date_str, date):
            return expiration_date_str

        elif isinstance(expiration_date_str, str):
            parsed_date = datetime.fromisoformat(expiration_date_str).date()
            return parsed_date

        else:
            logger.error(
                f"Unexpected type for expiration date: {type(expiration_date_str)}"
            )
            return None

    except ValueError as e:
        logger.error(f"Failed to parse expiration date '{expiration_date_str}': {e}")
        return None
    except Exception as e:
        logger.exception(
            f"Unexpected error parsing expiration date '{expiration_date_str}': {e}"
        )
        return None


# The plan each legacy tier stands for, as the billing backfill (usage
# migration 0015) mapped them.
_TIER_NAME_TO_PLAN = {
    "basic": "payg",
    "basic_yearly": "payg",
    "custom": "enterprise",
}


def _refresh_plan_caches_on_commit(organization_id, plan=None):
    """Drop the cached plan and entitlements once the new plan is committed."""

    def _refresh():
        from ee.usage.services.entitlements import invalidate_plan_caches
        from ee.usage.services.metering import publish_quotas_for_org

        try:
            invalidate_plan_caches(str(organization_id))
            publish_quotas_for_org(str(organization_id), plan=plan)
        except Exception:
            # The plan is committed; the caches expire on their own.
            logger.exception(
                "aws_marketplace_plan_cache_refresh_failed",
                organization_id=str(organization_id),
            )

    transaction.on_commit(_refresh)


def _update_organization_subscription(aws_customer, tier_name, expiration_date):
    """
    Put the organization on ``tier_name`` and on the plan that tier stands for,
    billed through AWS Marketplace. The wallet is set only when the tier
    changes, so applying the same tier again keeps the current balance.
    """
    from ee.usage.models.usage import BillingMethodChoices

    try:
        subscription_tier = SubscriptionTier.objects.get(name=tier_name)
    except SubscriptionTier.DoesNotExist:
        logger.error(
            f"SubscriptionTier '{tier_name}' not found. Organization will remain on default tier."
        )
        return False

    plan = _TIER_NAME_TO_PLAN.get(tier_name)
    if plan is None:
        logger.error("aws_marketplace_tier_without_plan", tier=tier_name)
        return False

    organization = aws_customer.organization
    current = OrganizationSubscription.objects.filter(organization=organization).first()
    defaults = {
        "subscription_tier": subscription_tier,
        "next_renewal_date": expiration_date,
        "plan": plan,
        "billing_method": BillingMethodChoices.AWS_MARKETPLACE,
    }
    if current is None or current.subscription_tier_id != subscription_tier.id:
        defaults["wallet_balance"] = subscription_tier.wallet_refill_amount

    OrganizationSubscription.objects.update_or_create(
        organization=organization,
        defaults=defaults,
    )
    _refresh_plan_caches_on_commit(organization.id, plan=plan)
    logger.info(
        "aws_marketplace_organization_tier_updated",
        organization_id=str(organization.id),
        tier=tier_name,
    )
    return True


def _process_entitlement_tier(aws_customer, entitlements):
    """
    Process entitlements to determine and apply subscription tier
    """
    tier_map = _get_tier_mapping()
    dimension, expiration_date_str = _extract_entitlement_info(entitlements)

    if not dimension or dimension not in tier_map:
        logger.warning(f"Invalid or missing dimension '{dimension}' in entitlements")
        return False

    tier_name = tier_map[dimension]
    aws_customer.subscription_status = SubscriptionStatus.SUBSCRIBE_SUCCESS

    expiration_date = _parse_expiration_date(expiration_date_str)
    result = _update_organization_subscription(aws_customer, tier_name, expiration_date)

    return result


def _fetch_entitlements(customer_identifier, product_code):
    """
    The customer's current entitlements as AWS reports them. Empty when AWS
    has none or the lookup fails.
    """
    return aws_marketplace_service.get_customer_entitlements(
        customer_identifier, product_code
    )


def _apply_entitlements(aws_customer, entitlements):
    """
    Store ``entitlements`` on the customer and apply its tier. Returns True
    only when a recognised tier was applied to the organization.
    """
    # Serialize entitlements and save to customer
    serialized_entitlements = _serialize_entitlements(entitlements)
    aws_customer.entitlements = serialized_entitlements

    # Process entitlements to update subscription
    applied = _process_entitlement_tier(aws_customer, entitlements)

    aws_customer.save()
    return applied


def process_aws_entitlements(customer_identifier, product_code):
    """
    Process the AWS entitlements for a customer. Returns True only when a
    recognised tier was applied.
    """
    try:
        aws_customer = AWSMarketplaceCustomer.objects.get(
            customer_identifier=customer_identifier
        )
    except AWSMarketplaceCustomer.DoesNotExist:
        logger.error(f"AWS customer with identifier '{customer_identifier}' not found")
        return False

    entitlements = _fetch_entitlements(customer_identifier, product_code)

    if not entitlements:
        logger.warning(f"No entitlements found for customer {customer_identifier}")
        return False

    return _apply_entitlements(aws_customer, entitlements)


def _create_onboarding_token_for_launch(
    customer_identifier, aws_customer, product_code
):
    """
    Create onboarding token for users who need to sign up
    """
    onboarding_token = _uuid.uuid4().hex

    cache_data = {
        "customer_identifier": customer_identifier,
        "organization_id": (
            str(aws_customer.organization.id) if aws_customer.organization else None
        ),
        "product_code": product_code,
    }

    cache.set(
        f"aws_onboard:{onboarding_token}",
        cache_data,
        timeout=15 * 60,
    )

    return onboarding_token


# A pending marketplace link waits in the cache between the AWS "Launch
# software" redirect and the user's own sign-in. The cache key holds only the
# sha256 of the code, never the code itself, and the value names only the
# marketplace customer.
LAUNCH_LINK_CODE_TTL_SECONDS = 15 * 60
_LAUNCH_LINK_CACHE_PREFIX = "aws_launch_link:"


def _launch_link_cache_key(code):
    digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
    return f"{_LAUNCH_LINK_CACHE_PREFIX}{digest}"


def create_launch_link_code(customer_identifier):
    """
    Store a short-lived, single-use code naming the marketplace customer and
    return the raw code. Only its sha256 is kept.
    """
    code = secrets.token_urlsafe(32)
    cache.set(
        _launch_link_cache_key(code),
        {"customer_identifier": customer_identifier},
        timeout=LAUNCH_LINK_CODE_TTL_SECONDS,
    )
    return code


def _take_launch_link_code(code):
    """
    Return the pending link stored for ``code`` and remove it, or None.

    Only the caller whose delete removes the key gets the link, so two claims
    racing for one code cannot both succeed.
    """
    if not isinstance(code, str) or not code:
        return None
    key = _launch_link_cache_key(code)
    pending = cache.get(key)
    if not isinstance(pending, dict):
        return None
    if not cache.delete(key):
        return None
    return pending


def _is_active_owner(user, organization):
    """
    Whether ``user`` is an active Owner of ``organization``: an active account
    with an active membership at Owner level (the legacy role field counts
    only for accounts with no membership rows, as in User.get_membership_level).
    """
    if organization is None or not getattr(user, "is_active", False):
        return False
    level = user.get_membership_level(organization)
    return level is not None and level >= Level.OWNER


# Launch issues a link code only in these states, and a claim honours one
# only while the customer is still in them.
LAUNCH_ELIGIBLE_STATUSES = (
    SubscriptionStatus.SUBSCRIBE_SUCCESS,
    SubscriptionStatus.SUBSCRIBE_PENDING,
)


class _ClaimRefused(Exception):
    """Ends a claim inside its transaction, so none of its writes are kept."""


def _is_active_owner_from_locked(locked_user, organization, locked_memberships):
    """
    Decide active Owner status strictly from the locked primary rows so a
    demotion committed on the primary cannot be missed on a lagging replica.
    """
    from accounts.models.organization_membership import OrganizationMembership

    if organization is None or not getattr(locked_user, "is_active", False):
        return False
    if locked_memberships:
        return any(
            m.is_active
            and not getattr(m, "deleted", False)
            and (m.level_or_legacy or 0) >= Level.OWNER
            for m in locked_memberships
        )
    if locked_user.organization_id and locked_user.organization_id == organization.id:
        has_any_membership = (
            OrganizationMembership._base_manager.using("default")
            .filter(user_id=locked_user.pk, organization_id=organization.id)
            .exists()
        )
        if not has_any_membership:
            return (
                Level.ORG_STRING_TO_LEVEL.get(
                    locked_user.organization_role, Level.VIEWER
                )
                >= Level.OWNER
            )
    return False


def _claim_allowed(aws_customer, user, organization, *, locked_memberships=None):
    """
    Whether ``user`` may apply ``aws_customer``'s entitlements from a request
    resolved to ``organization``: the customer already belongs to that
    organization, its subscription is still eligible, and ``user`` is an
    active Owner there.
    """
    owner_ok = (
        _is_active_owner(user, organization)
        if locked_memberships is None
        else _is_active_owner_from_locked(user, organization, locked_memberships)
    )
    return (
        aws_customer is not None
        and aws_customer.organization_id is not None
        and str(aws_customer.organization_id) == str(organization.id)
        and aws_customer.subscription_status in LAUNCH_ELIGIBLE_STATUSES
        and owner_ok
    )


def claim_launch_link(code, user, organization):
    """
    Apply the entitlements of the marketplace customer named by ``code`` to
    ``organization``, the organization the signed-in request resolved to.
    Returns True only when AWS reports a recognised entitlement and it was
    applied.

    The first claim uses the code up, whatever its outcome. A claim succeeds
    only for a customer already linked to ``organization`` (launch sends a
    customer with no organization to sign-up instead), while its subscription
    is in a state launch accepts, and when ``user`` is an active Owner of
    ``organization``. Requests refused by authentication (401/403) never
    reach this function and leave the code unused.
    """
    from accounts.models.organization_membership import OrganizationMembership

    pending = _take_launch_link_code(code)
    if not pending:
        return False
    customer_identifier = pending.get("customer_identifier")
    if not customer_identifier or organization is None:
        return False

    aws_customer = AWSMarketplaceCustomer.objects.filter(
        customer_identifier=customer_identifier
    ).first()
    if aws_customer is None or not _claim_allowed(aws_customer, user, organization):
        return False

    initial_updated_at = aws_customer.updated_at
    initial_entitlements = aws_customer.entitlements

    # AWS is read before any row is locked; the checks run again under the
    # locks, so a role or status change made during the lookup is honoured.
    entitlements = _fetch_entitlements(customer_identifier, aws_customer.product_code)
    if not entitlements:
        return False

    try:
        with transaction.atomic():
            # The account row, then its membership rows, as every
            # member-changing path takes them, then the customer row.
            locked_user = (
                User.objects.using("default")
                .select_for_update(no_key=True)
                .filter(pk=user.pk)
                .first()
            )
            locked_memberships = list(
                OrganizationMembership.no_workspace_objects.using("default")
                .select_for_update()
                .filter(user_id=user.pk, organization_id=organization.id)
                .order_by("pk")
            )
            aws_customer = (
                AWSMarketplaceCustomer.objects.using("default")
                .select_for_update()
                .filter(customer_identifier=customer_identifier)
                .first()
            )
            if (
                locked_user is None
                or aws_customer is None
                or aws_customer.updated_at != initial_updated_at
                or aws_customer.entitlements != initial_entitlements
                or not _claim_allowed(
                    aws_customer,
                    locked_user,
                    organization,
                    locked_memberships=locked_memberships,
                )
            ):
                raise _ClaimRefused
            if not _apply_entitlements(aws_customer, entitlements):
                raise _ClaimRefused
    except _ClaimRefused:
        return False
    except Exception:
        logger.exception("aws_marketplace_launch_link_failed")
        return False

    logger.info(
        "aws_marketplace_launch_link_claimed",
        customer_identifier=customer_identifier,
        user_id=str(user.id),
    )
    return True


def process_aws_launch_software(registration_token):
    """
    Process AWS Marketplace launch software request

    This function handles the business logic for launching software:
    1. Resolves the registration token to get customer info
    2. Checks if customer exists and has users
    3. Returns either signup info (no user yet) or a single-use link code
       that the user claims after signing in the normal way

    It never signs anyone in and never touches existing sessions.

    Returns:
        dict: Response data with either signup info or a link code
        str: Error message if processing fails
    """
    try:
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
        ) as exc:
            # The error type only: AWS error text can repeat the request.
            logger.warning(
                "aws_marketplace_launch_token_resolve_failed",
                token_ref=registration_token_ref(registration_token),
                error_type=type(exc).__name__,
            )
            return None, LAUNCH_TOKEN_INVALID

        try:
            aws_customer = AWSMarketplaceCustomer.objects.get(
                customer_identifier=customer_identifier
            )
        except AWSMarketplaceCustomer.DoesNotExist:
            return None, "AWS Marketplace customer not found. Please sign up first."

        # Check if an active organization Owner exists
        has_user = has_user_in_organization(aws_customer)

        if not has_user:
            onboarding_token = _create_onboarding_token_for_launch(
                customer_identifier, aws_customer, product_code
            )
            response_data = {
                "valid": True,
                "action": "signup",
                "onboarding_token": onboarding_token,
            }
            return response_data, None

        # Check subscription status
        if aws_customer.subscription_status not in LAUNCH_ELIGIBLE_STATUSES:
            return None, "Your subscription is not active"

        # The customer already has an account. Whoever launched from AWS
        # signs in the normal way (password, 2FA or SSO); the signed-in
        # browser then claims this code to link the subscription.
        response_data = {
            "valid": True,
            "action": "login",
            "link_code": create_launch_link_code(customer_identifier),
        }

        return response_data, None

    except Exception as e:
        # The text can carry the registration token or a provider error body.
        logger.error(
            "aws_marketplace_launch_processing_failed",
            token_ref=registration_token_ref(registration_token),
            error_type=type(e).__name__,
        )
        return None, LAUNCH_PROCESSING_FAILED


def process_aws_onboarding(onboarding_token, email, full_name):
    """
    Process the AWS onboarding process.

    Validates sign-up eligibility before writing any billing state, and
    commits account creation together with the entitlement update so a
    refused sign-up leaves the organization's plan unchanged.
    """
    email = _normalize_email(email)
    customer_identifier, product_code = get_onboarding_session(onboarding_token)
    _reject_disposable_email(email)
    check_if_user_exists(email)
    entitlements = _fetch_entitlements(customer_identifier, product_code)

    with transaction.atomic():
        aws_customer, user_email = process_aws_signup(
            email, full_name, customer_identifier
        )
        if entitlements:
            _apply_entitlements(aws_customer, entitlements)

    # delete the onboarding token after successful onboarding
    delete_onboarding_token(onboarding_token)

    return user_email
