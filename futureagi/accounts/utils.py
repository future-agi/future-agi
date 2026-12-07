import inspect
import os
import re
import secrets
import string
import threading
import urllib.parse
from typing import Any

import requests
import structlog
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import (
    PasswordResetTokenGenerator,
    default_token_generator,
)
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.exceptions import ValidationError as DRFValidationError
from slack_sdk import WebhookClient

from accounts.disposable_domains import DISPOSABLE_EMAIL_DOMAINS
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.serializers.user import UserSignupSerializer
from analytics.utils import (
    MixpanelEvents,
    get_mixpanel_properties,
    mixpanel_slack_notfy,
    mixpanel_tracker,
    track_mixpanel_event,
)
from saml2_auth.models import SAMLMetadataModel
from tfc.constants.email import FREE_EMAIL_DOMAINS
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_loader import is_cloud_env
from tfc.settings.settings import ssl
from tfc.utils.email import email_helper
from tfc.utils.parse_errors import parse_serialized_errors

logger = structlog.get_logger(__name__)


def _record_signup_api_key_event(key_id, organization_id):
    try:
        from tfc.deployment_telemetry.events import record_event

        record_event(
            "api_key_created",
            actor_type="api_key",
            actor_id=key_id,
            source="system",
            organization_id=organization_id,
        )
    except Exception:
        logger.debug("deployment_telemetry_signup_api_key_event_failed", exc_info=True)


def _fire_deployment_telemetry_registration(user_id=None, source="system"):
    import threading

    try:
        from tfc.deployment_telemetry.config import is_self_hosted_deployment

        if not is_self_hosted_deployment():
            return

        def _register():
            close_old_connections()
            try:
                from tfc.deployment_telemetry.sender import attempt_registration

                attempt_registration()
                from tfc.deployment_telemetry.events import record_event

                if user_id is not None:
                    record_event(
                        "user_created",
                        actor_type="human_user",
                        actor_id=user_id,
                        source=source,
                    )
            finally:
                close_old_connections()

        threading.Thread(target=_register).start()
    except Exception:
        logger.warning("deployment_telemetry_signup_hook_failed", exc_info=True)


def resolve_org(request):
    """Return the organization resolved by auth middleware, falling back to the user FK."""
    return getattr(request, "organization", None) or request.user.organization


def resolve_org_role(user, organization):
    """Return the user's role in the given organization via membership lookup.

    Falls back to user.organization_role only for truly legacy accounts
    (users with no membership records at all for this org).
    """
    mem = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization, is_active=True
    ).first()
    if mem:
        return mem.role

    # Fallback: legacy field (only for truly legacy accounts)
    # Users with deactivated memberships should NOT get this fallback.
    if user.organization_id and user.organization_id == organization.id:
        has_any_membership = OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).exists()
        if not has_any_membership:
            return user.organization_role
    return None


def is_owner_membership(membership):
    """True for an Owner row: level Owner or above, or no level and the
    legacy Owner role. Matches the filter in ``lock_owner_memberships``."""
    if membership.level is not None:
        return membership.level >= Level.OWNER
    return membership.role == OrganizationRoles.OWNER


def lock_owner_memberships(organization, target_membership_id):
    """Lock the organization's active Owner memberships and the target row.

    One ``SELECT ... FOR UPDATE`` ordered by id takes every lock, so callers
    that change Owner rows always lock in the same order and cannot deadlock
    each other. The target row is included whatever its state; it is ``None``
    when it no longer exists (soft-deleted rows are skipped).

    Returns ``(target, active_owner_count)``, both read under the lock.
    """
    owner_q = Q(level__gte=Level.OWNER)
    owner_q |= Q(level__isnull=True, role=OrganizationRoles.OWNER)
    rows = list(
        OrganizationMembership.no_workspace_objects.select_for_update()
        .filter(organization=organization)
        .filter((Q(is_active=True) & owner_q) | Q(pk=target_membership_id))
        .order_by("id")
    )
    target_key = str(target_membership_id)
    target = next((row for row in rows if str(row.pk) == target_key), None)
    active_owner_count = sum(
        1 for row in rows if row.is_active and is_owner_membership(row)
    )
    return target, active_owner_count


def lock_account_and_membership(organization, target_user):
    """Lock ``target_user``'s account row, then their membership row in
    ``organization``, and return that row (active or not) or ``None``.

    For callers that read neither the Owner rows nor the legacy role: nothing
    else is locked, so two of them working on different members never wait on
    each other's rows. The order, account row then membership, is the one
    ``lock_account_and_owner_memberships`` takes.
    """
    target_user.lock_row()
    return (
        OrganizationMembership.no_workspace_objects.select_for_update()
        .filter(user=target_user, organization=organization)
        .order_by("pk")
        .first()
    )


def lock_account_and_owner_memberships(organization, target_user):
    """Lock ``target_user``'s account row, then the organization's active
    Owner memberships and the target's membership.

    The account row comes first and the membership rows after it, the order
    ``User.lock_row`` documents, and the membership rows are taken by
    ``lock_owner_memberships``.

    Returns ``(target_membership, target_is_owner, owner_count)``, read under
    the locks. ``target_membership`` is the target's row here, active or not,
    or ``None``. The target is an Owner through an active Owner membership.
    Only an account with no membership row here at all is read from the
    legacy ``organization_role``; then ``owner_count`` also counts the other
    such accounts. Someone removed from the organization keeps their row, so
    the legacy role they keep is never counted.
    """
    target_user.lock_row()
    target_id = (
        OrganizationMembership.no_workspace_objects.filter(
            user=target_user, organization=organization
        )
        .values_list("id", flat=True)
        .first()
    )
    target_membership, owner_count = lock_owner_memberships(organization, target_id)
    if target_membership is not None:
        target_is_owner = target_membership.is_active and is_owner_membership(
            target_membership
        )
        return target_membership, target_is_owner, owner_count

    has_any_membership = OrganizationMembership._base_manager.filter(
        user=target_user, organization=organization
    ).exists()
    if (
        has_any_membership
        or not target_user.is_active
        or target_user.organization_role != OrganizationRoles.OWNER
    ):
        return None, False, owner_count
    # The other such accounts are locked too, in id order as the membership
    # rows are, so two of them removing each other cannot both read the
    # other as still there.
    legacy_owner_ids = list(
        User.objects.select_for_update()
        .filter(
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
            is_active=True,
        )
        .exclude(organization_memberships__organization=organization)
        .order_by("id")
        .values_list("id", flat=True)
    )
    return None, True, owner_count + len(legacy_owner_ids)


def get_user_organization(user):
    """Get the user's active organization from membership (not the FK)."""
    from accounts.models.organization_membership import OrganizationMembership

    membership = (
        OrganizationMembership.no_workspace_objects.filter(user=user, is_active=True)
        .select_related("organization")
        .first()
    )
    return membership.organization if membership else None


def get_request_organization(request):
    """Get org from middleware (X-Organization-Id header) or user's active membership."""
    org = getattr(request, "organization", None)
    if not org:
        org = get_user_organization(request.user)
    return org


def generate_password(
    length=12,
    include_uppercase=True,
    include_lowercase=True,
    include_digits=True,
    include_special=True,
):
    # Define character sets
    uppercase_letters = string.ascii_uppercase
    lowercase_letters = string.ascii_lowercase
    digits = string.digits
    special_characters = string.punctuation

    # Create a pool of characters based on inclusion criteria
    character_pool = ""
    if include_uppercase:
        character_pool += uppercase_letters
    if include_lowercase:
        character_pool += lowercase_letters
    if include_digits:
        character_pool += digits
    if include_special:
        character_pool += special_characters

    # Ensure at least one character from each included set
    password = []
    if include_uppercase:
        password.append(secrets.choice(uppercase_letters))
    if include_lowercase:
        password.append(secrets.choice(lowercase_letters))
    if include_digits:
        password.append(secrets.choice(digits))
    if include_special:
        password.append(secrets.choice(special_characters))

    # Fill the rest of the password length with cryptographically secure random characters
    for _ in range(length - len(password)):
        password.append(secrets.choice(character_pool))

    # Shuffle the password to mix up the guaranteed characters
    # Using secrets.SystemRandom for cryptographically secure shuffling
    secrets.SystemRandom().shuffle(password)

    # Convert the list of characters to a string
    return "".join(password)


WORK_EMAIL_REQUIRED_MESSAGE = "Please sign up with your work email address."


class WorkEmailRequired(Exception):
    """Raised when a managed-cloud signup uses a free email provider."""

    def __init__(self, message=WORK_EMAIL_REQUIRED_MESSAGE):
        super().__init__(message)


# Throwaway providers we have seen at signup but upstream has not picked up.
# accounts/disposable_domains.py is regenerated wholesale every Thursday, so an
# entry added there by hand disappears at the next refresh -- this set is the
# durable place for them. Drop one once upstream ships it; keeping it is
# harmless, just noise.
EXTRA_DISPOSABLE_EMAIL_DOMAINS = frozenset(
    {
        "insight-travel.my.id",
        "uberip.com",
        # Used only for bulk throwaway sign-ups, never by a customer.
        "acme-corp.io",
        "euploading.com",
        "futureagi-probe.com",
        "securitytest.net",
        # Inboxes of email-testing services: receive-only test addresses.
        "ethereal.email",
        "inbox.mailtrap.io",
        "mailosaur.net",
        "testmail.app",
    }
)


# Real mail providers the upstream list has wrongly marked as throwaway. These
# win over both lists above, for the domain and its subdomains, so a weekly
# refresh cannot start rejecting their users.
NEVER_DISPOSABLE_EMAIL_DOMAINS = frozenset(
    {
        "agent.qq.com",  # Tencent Agent Mail
    }
)


def is_disposable_email_domain(domain):
    """True if the domain, or any parent of it, is a known throwaway provider.

    Walks the suffixes so a single blocklist entry also covers a provider's
    subdomains -- Mailinator hands out `anything.mailinator.com`, and an exact
    match on `mailinator.com` would miss every one of them. The bare TLD is
    never tested, so a stray entry there can't take out a whole namespace.
    """
    domain_parts = domain.split(".")
    for i in range(len(domain_parts) - 1):
        suffix = ".".join(domain_parts[i:])
        if suffix in NEVER_DISPOSABLE_EMAIL_DOMAINS:
            return False
        if (
            suffix in DISPOSABLE_EMAIL_DOMAINS
            or suffix in EXTRA_DISPOSABLE_EMAIL_DOMAINS
        ):
            return True
    return False


def is_work_email(email):
    """
    Returns True if the email appears to be a work email,
    i.e. its domain is not one of the common free providers.
    """
    # Normalize the email
    email = email.strip().lower()

    # Basic email format validation
    if not re.match(r"^[^@]+@[^@]+\.[^@]+$", email):
        return False

    # List of free email domains (modify as needed)
    free_domains = {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "yahoo.com",
        "aol.com",
        "icloud.com",
        "me.com",
        "protonmail.com",
        "proton.me",
        "zoho.com",
        "yandex.com",
        "mail.com",
        "gmx.com",
        "rediffmail.com",
        "qq.com",
        "foxmail.com",
        "rocketmail.com",
        "yandex.ru",
        "mailinator.com",
        "yopmail.com",
        "web-library.net",
        "example.com",
        "noreply.github.com",  # GitHub's no-reply emails
        "github.com",  # In case GitHub emails are used
    }

    saml_org_ids = SAMLMetadataModel.objects.values_list("organization_id", flat=True)
    logger.info(f"ORG IDS: {saml_org_ids}")
    saml_user_ids = OrganizationMembership.no_workspace_objects.filter(
        organization_id__in=saml_org_ids, is_active=True
    ).values_list("user_id", flat=True)
    users = User.objects.filter(id__in=saml_user_ids).values_list("email", flat=True)
    if email in users:
        raise Exception(
            "SAML authentication is required for your organization. Please log in using SAML."
        )

    # Extract the domain part from the email, in the form sign-up counts it
    # under (accounts.views.signup._signup_email_domain): a full-width or
    # other compatibility spelling of a free provider is that provider.
    domain = email.split("@")[-1]
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError:
        pass

    if domain in free_domains:
        return False

    return not is_disposable_email_domain(domain)


@transaction.atomic
def first_signup(data, mode=None, telemetry_source="web", *, seed_demo_data=True):
    if not data.get("email"):
        raise Exception("Email not provided")

    data["email"] = data["email"].lower()
    # Defensive stripping of deprecated account-update parameters
    data.pop("old_email", None)
    data.pop("update_true", None)
    user_provided_password = data.get("password") or ""
    if user_provided_password:
        generated_password = None
    else:
        generated_password = generate_password()
        data["password"] = generated_password
    data.pop("allow_email", False)  # Remove but don't store
    # Extract domain from email
    email_parts = data["email"].split("@")
    domain = email_parts[1]

    if domain in FREE_EMAIL_DOMAINS:
        data["company_name"] = ""
    else:
        # For work emails, use domain as before
        data["company_name"] = domain.split(".")[0]

    # Only managed cloud requires a work address. A self-hosted install — EE
    # licensed or not — is run by people signing up on whatever address they
    # have, and the operator already controls who can reach the instance.
    is_cloud = is_cloud_env(settings.CLOUD_DEPLOYMENT)
    allow_any_email = (
        os.getenv("ALLOW_ANY_EMAIL", "false" if is_cloud else "true").lower() == "true"
    )
    if not allow_any_email and not is_work_email(data.get("email")):
        raise WorkEmailRequired()

    serializer = UserSignupSerializer(data=data)
    if serializer.is_valid():
        user = serializer.save()
        organization = Organization.objects.create(
            name=data["company_name"], region=settings.REGION
        )
        user.organization = organization
        user.organization_role = "Owner"
        user.is_active = True
        user.save()

        # Create OrganizationMembership for RBAC (1-user-1-org invariant)
        from accounts.models.organization_membership import OrganizationMembership
        from tfc.constants.levels import Level

        OrganizationMembership.objects.get_or_create(
            user=user,
            organization=organization,
            defaults={
                "role": "Owner",
                "level": Level.OWNER,
                "is_active": True,
            },
        )

        # Create billing subscription (Free plan default).
        # Skip when ee is absent — no subscription model.
        try:
            from ee.usage.utils.usage_entries import (
                create_organization_subscription_if_not_exists,
            )

            create_organization_subscription_if_not_exists(organization)
        except ImportError:
            pass
    else:
        raise DRFValidationError(serializer.errors)

    email = data.get("email", None)
    organization = get_user_organization(user)

    if email:
        user = User.objects.get(email=email)
        apiKeys = OrgApiKey.no_workspace_objects.filter(
            organization=organization, type="system", enabled=True
        )
        properties = get_mixpanel_properties(user=user, mode=mode)
        if mode:
            event_name = MixpanelEvents.SSO_SIGNUP.value
        else:
            event_name = MixpanelEvents.SIGNUP.value
        mixpanel_tracker.set_details(user)
        track_mixpanel_event(event_name, properties)

        if len(apiKeys) == 0:
            system_key = OrgApiKey.no_workspace_objects.create(
                organization=organization, type="system"
            )
            transaction.on_commit(
                lambda key_id=system_key.id, org_id=organization.id: (
                    _record_signup_api_key_event(key_id, org_id)
                )
            )
        # The intent and account commit together. Only the E2E image's explicit
        # clean-actor endpoint opts out; public signup always uses the default.
        if seed_demo_data:
            from accounts.models.demo_seed import DemoSeedRequest

            DemoSeedRequest.objects.create(user=user, organization=organization)
            transaction.on_commit(
                lambda user_id=user.id, password=generated_password: (
                    process_post_registration(user_id, password)
                ),
                robust=True,
            )

        transaction.on_commit(
            lambda user_id=user.id, source=telemetry_source: (
                _fire_deployment_telemetry_registration(user_id, source)
            )
        )
        return user

    else:
        error_messages = parse_serialized_errors(serializer)
        raise Exception(str(error_messages))


def create_owner_account(email, full_name, password, telemetry_source=None):
    """An account that owns a new organization, as a first signup creates it:
    ``manage.py create_user`` and the Helm chart's first admin
    (``bootstrap_install``). Raises ValidationError, with messages for the
    operator, for a missing field, a malformed or taken email, or a password
    AUTH_PASSWORD_VALIDATORS reject, before anything is created."""
    if not email or not full_name or not password:
        raise ValidationError("Email, name, and password are all required.")
    validate_email(email)
    # Before the password: ./bin/install counts "already exists" as success.
    if User.objects.filter(email__iexact=email).exists():
        raise ValidationError(f"A user with the email {email} already exists.")
    # UserSignupSerializer trims the password before it validates and stores it.
    validate_password(password.strip())
    signup_data = {
        "email": email,
        "full_name": full_name,
        "password": password,
        "allow_email": True,
    }
    if telemetry_source is None:
        return first_signup(signup_data)
    # Keep compatibility with callers that replace first_signup with a simple
    # one-argument callback (management-command tests and downstream hooks),
    # while passing the source to the real implementation.
    if "telemetry_source" not in inspect.signature(first_signup).parameters:
        return first_signup(signup_data)
    return first_signup(signup_data, telemetry_source=telemetry_source)


def persist_pending_org_invite(
    organization, target_email, org_role, workspace_role, workspaces, invited_by
):
    """Create or refresh the PENDING OrganizationInvite for a newly invited user.

    The accept-invite flow (accept_invitation_mail) rejects any link that has
    no pending invite, and invite.accept() materializes the org + workspace
    memberships from level/workspace_access. Without this row the invite email
    link always renders as "expired or invalid".

    Keyed on (organization, target_email, status=PENDING) to match the
    unique_pending_invite_per_org_email constraint. org_role may be None for
    workspace-only invites (falls back to Level.VIEWER).

    The sender's rank here as it is now, at send time, is stored with the
    sender (``sent_by_org_admin``).
    """
    org_level = Level.from_string(org_role) if org_role else Level.VIEWER
    ws_level = Level.from_string(Level.normalize_ws_role(workspace_role))
    sender_level = invited_by.get_membership_level(organization) if invited_by else None
    invite, created = OrganizationInvite.objects.update_or_create(
        organization=organization,
        target_email=target_email,
        status=InviteStatus.PENDING,
        defaults={
            "level": org_level,
            "workspace_access": [
                {"workspace_id": str(w.id), "level": ws_level} for w in workspaces
            ],
            "invited_by": invited_by,
            "sent_by_org_admin": (
                sender_level is not None and sender_level >= Level.ADMIN
            ),
        },
    )
    if not created:
        # A re-invite: the link it sends must be one the accept view takes.
        invite.refresh_expiration()


def refresh_pending_invite_expiration(organization, email, resent_by=None):
    """Reset the expiry of the matching PENDING OrganizationInvite for this
    email, if one exists (#2437).

    Every place that resends an invitation email must call this, or the
    invite still reads as expired anywhere OrganizationInvite.is_expired is
    checked (e.g. the members list), even though a fresh email went out.
    A no-op when there's no matching invite row — not every legacy invitee
    has one, and that's fine; resending still just re-sends their email.

    ``resent_by`` is the account resending it: an invite an org Admin
    resends is stored as theirs (``OrganizationInvite.stamp_resent_by``).
    Below org Admin an invite with no stored rank, or one stored False whose
    accept would be a readmit, is left exactly as it is, its expiry included
    (``OrganizationInvite.resend_refused``).
    """
    invite = OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=email,
        status=InviteStatus.PENDING,
    ).first()
    if invite and not invite.resend_refused(resent_by):
        invite.stamp_resent_by(resent_by)
        invite.refresh_expiration()


class _InviteAcceptTokenGenerator(PasswordResetTokenGenerator):
    """Accept-link tokens for an account created for an invite.

    Each token is bound to one invite, its id and its organization, as well
    as to the account, so a link answers for that invite only and never for
    another organization's.
    """

    key_salt = "accounts.utils.InviteAcceptTokenGenerator"

    def __init__(self, invite):
        super().__init__()
        self._invite = invite

    def _make_hash_value(self, user, timestamp):
        base = super()._make_hash_value(user, timestamp)
        return f"{base}{self._invite.pk}{self._invite.organization_id}"


def make_invite_accept_token(user, invite):
    """``user``'s accept token for ``invite``, bound to that invite."""
    return _InviteAcceptTokenGenerator(invite).make_token(user)


def invite_accept_token_matches(user, invite, token):
    """Whether ``token`` is ``user``'s accept token for ``invite``."""
    return _InviteAcceptTokenGenerator(invite).check_token(user, token)


def build_invite_accept_link(user, invite=None):
    """Build the accept-invite link for an inactive invited user.

    Same URL that goes out in invite_user.html — OSS deployments surface it in
    the API so an admin can share it manually when SMTP isn't configured.

    An account created for an invite gets a link bound to ``invite``, which
    must be a live invite of the organization the link is for; the accept
    view takes that link for that invite only. So does an active account
    given ``invite``: its link records nothing and carries the token the
    accept needs under a normal sign-in. Any other account keeps the link
    its legacy organization answers for.
    """
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    if created_for_invite(user) or (user.is_active and invite is not None):
        if invite is None:
            raise ValueError("An invite-created account's link needs its invite.")
        token = make_invite_accept_token(user, invite)
    else:
        token = default_token_generator.make_token(user)
    return f"{settings.APP_BASE_URL}/auth/jwt/invitation/accept/{uid}/{token}"


def live_pending_invite(organization, email):
    """The pending invite of ``organization`` for ``email`` that has not
    expired, or None."""
    invite = OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=email,
        status=InviteStatus.PENDING,
    ).first()
    if invite is None or invite.is_expired:
        return None
    return invite


# ``User.config`` key naming the organization whose invite created an account
# that has no home organization (``User.organization`` empty) yet. An
# account first activated through an invite link of an organization is given
# that organization here too, when it has none yet. Nothing removes it:
# setting ``User.organization`` later (creating an organization) leaves it.
INVITED_TO_ORGANIZATION_KEY = "invitedToOrganizationId"


def created_for_invite(user):
    """Whether this account was created for an invite and has no home
    organization (``User.organization``) yet."""
    if user.organization_id is not None:
        return False
    return bool((user.config or {}).get(INVITED_TO_ORGANIZATION_KEY))


def invite_link_organization_id(user):
    """The organization an inactive account's accept link answers for first,
    as a string, or None.

    That is its legacy ``User.organization``, or for an account created for
    an invite, which has none, the organization whose invite created it.
    """
    if user.organization_id is not None:
        return str(user.organization_id)
    value = (user.config or {}).get(INVITED_TO_ORGANIZATION_KEY)
    return str(value) if value else None


def invite_bound_organization_id(user):
    """The organization recorded in ``INVITED_TO_ORGANIZATION_KEY``, as a
    string, or None: the one whose invite created the account, or whose
    invite link first activated it. ``User.organization`` plays no part."""
    value = (user.config or {}).get(INVITED_TO_ORGANIZATION_KEY)
    return str(value) if value else None


def _same_address(first, second):
    """Whether two addresses are the same, surrounding spaces aside: equal
    as written, or, when both are ASCII, equal ignoring the case of A-Z.
    An address with any other character is compared exactly, so a lookalike
    letter (the Kelvin sign, a dotless i, a long s) never equals the ASCII
    one it resembles."""
    first = (first or "").strip()
    second = (second or "").strip()
    if first == second:
        return True
    return first.isascii() and second.isascii() and first.lower() == second.lower()


def pending_invites_for_address(address, *, organization=None):
    """The pending invites to ``address``, at most one per organization, or
    only ``organization``'s when given.

    In each organization: the invite to exactly this address; with none, the
    one invite whose address is the same ignoring the case of A-Z, both
    addresses being ASCII (``_same_address``). An organization with more
    than one such invite and none exact gets none, as which one the address
    answers is not known. The database's case-insensitive match only narrows
    the rows read; a wider case folding never makes two addresses the same.
    """
    address = (address or "").strip()
    if not address:
        return []
    invites = OrganizationInvite.objects.filter(
        target_email__iexact=address,
        status=InviteStatus.PENDING,
    )
    if organization is not None:
        invites = invites.filter(organization=organization)
    by_organization: dict[Any, list[OrganizationInvite]] = {}
    for invite in invites:
        by_organization.setdefault(invite.organization_id, []).append(invite)
    found = []
    for candidates in by_organization.values():
        exact = [i for i in candidates if (i.target_email or "").strip() == address]
        if exact:
            if len(exact) == 1:
                found.append(exact[0])
            continue
        same = [i for i in candidates if _same_address(i.target_email, address)]
        if len(same) == 1:
            found.append(same[0])
    return found


def sign_in_proves_mailbox(user, invite, *, idp_verified_email=None):
    """Whether this sign-in by ``user`` shows that its holder holds the
    address ``invite`` was sent to, so that the sign-in may count as the
    accept (``accept_pending_invites``).

    Only an identity provider's assertion, for this request, that the
    address is verified does: ``idp_verified_email``, which the caller
    passes only when the provider says so (Google's ``email_verified``,
    GitHub's primary verified address, or the email attribute of the SAML
    provider an organization admin configured, for that organization's
    invites only). A Microsoft sign-in passes none: no claim it carries
    shows the mailbox itself. The address is never stored. It must equal
    the invite's address and the account's (``_same_address``).

    A password, a second factor, a passkey or an open session loading its
    organizations pass none and never count: no field records that an
    account's address was verified, and a password may have been set by
    whoever held an invite link. Such an invite stays pending until the
    link mailed to the address is used (``InviteAcceptWithTokenAPIView``, or
    the link accept for an account not active yet).
    """
    if not idp_verified_email:
        return False
    return _same_address(idp_verified_email, invite.target_email) and _same_address(
        idp_verified_email, user.email
    )


def sign_in_accepts_invite_of(user, organization_id):
    """Whether a sign-in that shows the mailbox (``sign_in_proves_mailbox``)
    accepts ``user``'s pending invites of this organization
    (``accept_pending_invites``).

    Every organization's, for an account with no organization recorded
    (``invite_bound_organization_id``): one that set its own password. For
    an account created for an invite, or first activated through an invite
    link, only that organization's: its password may have been set through
    that organization's link by someone who does not hold the address.
    Creating an organization, which sets ``User.organization``, does not
    change this.
    """
    bound_to = invite_bound_organization_id(user)
    if bound_to is None:
        return True
    return bound_to == str(organization_id)


def accept_link_may_be_emailed(user, organization):
    """Whether an account's accept link may be emailed to its address for an
    invite of ``organization``: an inactive account's, or any active one's
    while one is live, as a password sign-in accepts nothing
    (``sign_in_proves_mailbox``). For an active account the link is bound
    to that invite and records nothing: it sends the user to sign in, and
    the accept needs its token under that session
    (``InviteAcceptWithTokenAPIView``).

    For its legacy organization's invites only. For an account created for an
    invite, for any organization with a live invite for the address: the link
    is bound to that invite (``build_invite_accept_link``) and goes to the
    address itself, so it activates the account into that organization only.
    No link is minted for an expired invite.
    """
    if user.is_active:
        return live_pending_invite(organization, user.email) is not None
    if user.organization_id is not None:
        return user.organization_id == organization.id
    if not created_for_invite(user):
        return False
    return live_pending_invite(organization, user.email) is not None


def build_invite_links(emails, organization):
    """Map lowercased email -> accept-invite link for invites of
    ``organization``, OSS only.

    Shared by invite creation and both member lists so they cannot disagree
    about who gets a link. The link activates the account itself, so it is
    built only for an account whose link answers for this organization first
    (``invite_link_organization_id``): an account another organization
    created, or a signup still waiting for its activation, keeps its link to
    itself.

    No link is built for an expired invite here. An account created for an
    invite gets one only while this organization has a live invite for it,
    and that link is bound to the invite, so it activates the account into
    this organization only.
    """
    from django.db.models import Q

    from tfc.ee_gating import is_oss

    if not emails or organization is None or not is_oss():
        return {}

    created_here = {f"config__{INVITED_TO_ORGANIZATION_KEY}": str(organization.id)}
    lowered = {email.lower() for email in emails}
    invites = OrganizationInvite.objects.annotate(
        email_lower=Lower("target_email")
    ).filter(
        organization=organization,
        email_lower__in=lowered,
        status=InviteStatus.PENDING,
    )
    pending = {invite.email_lower: invite for invite in invites}
    links = {}
    for user in User.objects.annotate(email_lower=Lower("email")).filter(
        # A deactivated account gets no link; it comes back only through
        # Reactivate.
        ~User.ever_activated_q(),
        Q(organization=organization) | Q(organization__isnull=True, **created_here),
        email_lower__in=lowered,
        is_active=False,
    ):
        invite = pending.get(user.email_lower)
        if invite is not None and invite.is_expired:
            continue
        if created_for_invite(user):
            if invite is None:
                continue
            links[user.email_lower] = build_invite_accept_link(user, invite)
        else:
            links[user.email_lower] = build_invite_accept_link(user)
    return links


def build_password_reset_link(uidb64, token):
    """Build the password-reset link for an already-issued uid/token pair.

    Same URL reset_password.html renders. The uid and token are passed in rather
    than derived here because the caller has already minted the AuthToken that
    the token encodes — building a second one would leave a stray active token.
    """
    return f"{settings.APP_BASE_URL}/auth/jwt/verify/{uidb64}/{token}"


def send_invite_email(email, organization, inviter):
    """Send invite email to the target user."""
    try:
        org_name = organization.display_name or organization.name

        existing = User.objects.filter(email__iexact=email).first()
        if (
            existing
            and existing.is_active
            and not accept_link_may_be_emailed(existing, organization)
        ):
            # An active account with no live invite here (an active member
            # whose access changed) is told it was invited. One with a live
            # invite here gets the link bound to it (below) instead, as a
            # password sign-in accepts nothing (``sign_in_proves_mailbox``):
            # the link carries the token the accept needs under a normal
            # sign-in.
            template = "existing_user_invite.html"
            extra_context: dict[str, Any] = {}
        elif existing and existing.is_deactivated:
            # A deactivated account gets no link; it comes back only through
            # Reactivate.
            logger.info(
                "invite_email_skipped_deactivated_account", user_id=str(existing.id)
            )
            return
        elif existing and not accept_link_may_be_emailed(existing, organization):
            # An inactive account another organization created: its
            # activation link stays with that organization. The address is
            # told it was invited, with no link.
            template = "existing_user_invite.html"
            extra_context = {}
        elif existing:
            # Inactive user — send invite with activation token. An account
            # created for an invite, active or not, gets a link bound to this
            # organization's live invite (``accept_link_may_be_emailed``
            # found one).
            template = "invite_user.html"
            invite = live_pending_invite(organization, email)
            extra_context = {"invite_link": build_invite_accept_link(existing, invite)}
        else:
            # No user record yet; email will be sent once the user signs up.
            logger.info("invite_email_skipped_no_user", email=email)
            return

        email_helper(
            f"You are invited to join {org_name} - Future AGI",
            template,
            {
                "org_name": org_name,
                "invited_by": inviter.name,
                "app_url": settings.APP_URL,
                "ssl": ssl,
                **extra_context,
            },
            [email],
        )
    except Exception:
        logger.exception("invite_email_failed", email=email)


def send_signup_email(generated_password, user_email, user_name):
    email_helper(
        "Welcome to Future AGI - Your Account is Ready!",
        "user_onboard.html",
        {
            "first_name": user_name.split(" ")[0],
            "generated_password": generated_password,
            # "token": token,
            "app_url": settings.APP_URL,
        },
        [user_email],
    )


def hubspot_is_configured(url_setting="HUBSPOT_URL"):
    """Whether HubSpot lead sync may run on this deployment.

    Lead sync (a contact on signup, ``logged_in`` on login) is a Future AGI
    Cloud integration. It runs only when the operator sets HUBSPOT_API_TOKEN;
    self-hosted installs leave it empty, so signup and login never contact
    HubSpot, log nothing above debug and add no latency. ``url_setting`` names
    the endpoint setting the caller is about to use; an empty one also turns
    the call off.
    """
    token = str(getattr(settings, "HUBSPOT_API_TOKEN", "") or "").strip()
    url = str(getattr(settings, url_setting, "") or "").strip()
    return bool(token and url)


def hubspot_contact_url(email):
    """HUBSPOT_UPDATE_URL for one contact. The address goes into the URL path,
    and a valid one may hold ``?``, ``#`` or ``/``, which would otherwise end
    the path and point the PATCH at another contact."""
    return settings.HUBSPOT_UPDATE_URL.format(urllib.parse.quote(email, safe="@"))


def slack_signup_webhook_is_configured():
    """Whether new-signup Slack notifications have a webhook to post to."""
    return bool(str(getattr(settings, "SLACK_WEBHOOK_CHANNEL", "") or "").strip())


def send_slack_notification(user, updated=False, err=None):
    if not slack_signup_webhook_is_configured():
        logger.debug(
            "signup_slack_notification_skipped",
            reason="SLACK_WEBHOOK_CHANNEL not set",
        )
        return
    try:
        org = get_user_organization(user)
        org_name = (org.display_name or org.name) if org else "Unknown"
        data = f"🎉 New User Joined! \n👤 Name: {user.name} \n📧 Email: {user.email} \n🏢 Company: {org_name} \nEnv: {os.getenv('ENV_TYPE')}"
        if updated:
            data += "\n✅ Contact Updated in HubSpot"
        if err:
            data += f"\n❌ Error (HUBSPOT): {err}"
        webhook = WebhookClient(settings.SLACK_WEBHOOK_CHANNEL, timeout=10)
        webhook.send(text=data)
        logger.info("Slack notification sent successfully")
    except Exception as e:
        logger.error(f"Failed to send Slack notification: {str(e)}")


def send_hubspot_notification(user):
    """Create the new user's HubSpot contact, or update it if it already exists.

    Returns ``(updated, err)``. Without HubSpot configured it returns
    ``(False, None)`` and makes no network call.
    """
    updated = False
    err = None

    if not hubspot_is_configured():
        logger.debug("hubspot_contact_sync_skipped", reason="HUBSPOT_API_TOKEN not set")
        return updated, err

    headers = {
        "Authorization": f"Bearer {settings.HUBSPOT_API_TOKEN}",
        "Content-Type": "application/json",  # Add content type header
    }

    # Initialize variables with default values before try block
    firstname = "Unknown"
    lastname = ""
    company_name = "Unknown Company"

    # Better data validation
    try:
        name_parts = user.name.strip().split() if user.name else ["Unknown"]
        firstname = name_parts[0] if len(name_parts) > 0 else "Unknown"
        lastname = name_parts[-1] if len(name_parts) > 1 else ""

        org = get_user_organization(user)
        if org:
            company_name = org.display_name or org.name or "Unknown Company"
    except Exception as e:
        logger.error(f"Error processing user data: {str(e)}")
        # Variables already have default values, no need to reassign

    contact = {
        "properties": {
            "email": user.email,
            "firstname": firstname,
            "lastname": lastname,
            "company": company_name,
            "in_trial": "Yes",
            "lead_type": (
                user.organization_role
                if hasattr(user, "organization_role")
                else "Unknown"
            ),
            "lead_source": "App",
            "logged_in": "No",
            "sign_up": "Yes",
            # "env": os.getenv("ENV_TYPE")
        }
    }

    logger.debug("hubspot_contact_create", lead_type=contact["properties"]["lead_type"])
    response_text = "No Response"
    response = (
        None  # Initialize before try block to avoid NameError in exception handler
    )

    try:
        response = requests.post(
            settings.HUBSPOT_URL, json=contact, headers=headers, timeout=10
        )
        # Get response text before checking status
        try:
            response_text = response.json()
        except Exception:
            response_text = "No Response"
        response.raise_for_status()
        logger.info("Contact Created Successfully in HubSpot")
        updated = True
    except requests.exceptions.RequestException as e:
        # Only attempt to update if contact already exists (409 Conflict)
        # Other errors (auth, validation, etc.) should not trigger an update attempt
        should_try_update = response is not None and response.status_code == 409

        if not should_try_update:
            logger.error(
                f"Failed to Create Contact in HubSpot: {str(e)}, Response: {response_text}"
            )
            err = f"Create failed: {str(e)}, Response: {response_text}"
            return updated, err

        if not hubspot_is_configured("HUBSPOT_UPDATE_URL"):
            logger.error("hubspot_contact_update_not_configured", status_code=409)
            err = f"Create failed: {str(e)}, and HUBSPOT_UPDATE_URL is not set"
            return updated, err

        logger.info("hubspot_contact_exists", status_code=409, action="update")

        update_contact = {
            "properties": {
                "email": user.email,
                "firstname": firstname,
                "lastname": lastname,
                "company": company_name,
                "in_trial": "Yes",
                "lead_type": (
                    user.organization_role
                    if hasattr(user, "organization_role")
                    else "Unknown"
                ),
                "lead_source": "App",
                "logged_in": "No",
                "sign_up": "Yes",
            }
        }

        # Get response text before checking status
        try:
            response = requests.patch(
                hubspot_contact_url(user.email),
                json=update_contact,
                headers=headers,
                timeout=10,
            )

            try:
                response_text = response.json()
            except Exception:
                response_text = "No Response"
            response.raise_for_status()
            logger.info("Contact Updated Successfully in HubSpot")
            updated = True
        except requests.exceptions.RequestException as e:
            err = f"{str(e)}, Response: {response_text}"
            logger.error(
                f"Failed to Update Contact in HubSpot: {str(e)}, Response: {response_text}"
            )
            mixpanel_slack_notfy(
                f"Failed to Update Contact in HubSpot: {str(e)}, Response: {response_text}"
            )

    return updated, err


def _send_hubspot_login_update(email, lead_type):
    """PATCH the contact's ``logged_in`` flag. Runs on a background thread."""
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {settings.HUBSPOT_API_TOKEN}",
    }
    contact = {"properties": {"lead_type": lead_type, "logged_in": "Yes"}}
    try:
        response = requests.patch(
            hubspot_contact_url(email),
            json=contact,
            headers=headers,
            timeout=10,
        )
        response.raise_for_status()
        logger.info("hubspot_login_recorded")
    except requests.exceptions.RequestException as e:
        logger.error("hubspot_login_update_failed", error=str(e))


def record_hubspot_login(user):
    """Mark the user's HubSpot contact as logged in, off the request path.

    Without HubSpot configured this returns None straight away: no thread, no
    network call, nothing logged above debug. Otherwise the PATCH runs on a
    daemon thread so a slow or unreachable HubSpot never delays the login, and
    the started thread is returned. Never raises.
    """
    try:
        if not hubspot_is_configured("HUBSPOT_UPDATE_URL"):
            logger.debug(
                "hubspot_login_update_skipped", reason="HUBSPOT_API_TOKEN not set"
            )
            return None
        thread = threading.Thread(
            target=_send_hubspot_login_update,
            args=(user.email, getattr(user, "organization_role", None)),
            name="hubspot-login-update",
            daemon=True,
        )
        thread.start()
        return thread
    except Exception:
        logger.warning("hubspot_login_update_not_started", exc_info=True)
        return None


def _dispatch_demo_seeding(organization_id):
    """Hand seeding to its own activity so seeder retries never re-run the
    notifications in ``_run_post_registration``. The seeder raises on
    transient failures by design and the post-registration activity retries;
    sharing that retry boundary would resend the welcome email, HubSpot
    request and Slack notification on every seeding failure. A failed
    dispatch stays safe to swallow here: the DemoSeedRequest row committed by
    the caller is re-dispatched by the recover-demo-seeding schedule."""
    from temporalio.common import WorkflowIDConflictPolicy

    import tfc.temporal.background_tasks.activities  # noqa: F401
    from tfc.temporal.drop_in import start_activity

    try:
        start_activity(
            "seed_demo_data_activity",
            args=(str(organization_id),),
            queue="default",
            task_id=f"seed-demo-data-{organization_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=2,
        )
    except Exception:
        logger.warning(
            "demo_seed_dispatch_deferred_to_recovery",
            organization_id=str(organization_id),
            exc_info=True,
        )


def _run_post_registration(user_id, generated_password, organization_id=None):
    """Process post-registration steps in a separate thread"""
    user = User.objects.get(id=user_id)
    if user:
        if generated_password:
            send_signup_email(generated_password, user.email, user.name)

        # Each of these returns without a network call unless its key is set
        # (HUBSPOT_API_TOKEN, SLACK_WEBHOOK_CHANNEL), so a self-hosted install
        # with ENV_TYPE=production still never contacts HubSpot or Slack.
        if os.getenv("ENV_TYPE") not in ["local"]:
            updated, err = send_hubspot_notification(user)
            send_slack_notification(user, updated=updated, err=err)

        org = get_user_organization(user) if organization_id is None else None
        org_id = organization_id or (org.id if org else None)
        if org_id is None:
            return
        from accounts.models.demo_seed import DemoSeedRequest

        # Also accept workflows dispatched by older app versions.
        DemoSeedRequest.objects.get_or_create(
            organization_id=org_id, defaults={"user": user}
        )
        _dispatch_demo_seeding(org_id)


def existing_member_access_will_change(
    existing_user, organization, org_level, workspace_access
):
    """Check if re-inviting an existing active member would actually grant new access."""
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    existing_membership = OrganizationMembership.no_workspace_objects.filter(
        user=existing_user,
        organization=organization,
        is_active=True,
    ).first()
    if not existing_membership:
        return True

    if org_level > existing_membership.level_or_legacy:
        return True

    for ws_entry in workspace_access:
        ws_id = ws_entry.get("workspace_id")
        ws_level = ws_entry.get("level", Level.WORKSPACE_VIEWER)
        workspace_membership = WorkspaceMembership.no_workspace_objects.filter(
            user=existing_user,
            workspace_id=ws_id,
            workspace__organization=organization,
            is_active=True,
        ).first()
        if not workspace_membership:
            return True
        if workspace_membership.level_or_legacy < ws_level:
            return True

    return False


# TODO: use async views to replace this code. its wrong
def process_post_registration(user_id, generated_password, organization_id=None):
    """Best-effort fast path; the persisted seed request is recovered on a schedule."""
    from temporalio.common import WorkflowIDConflictPolicy

    # Import the activity to register it
    import tfc.temporal.background_tasks.activities  # noqa: F401
    from accounts.models.demo_seed import DemoSeedRequest
    from tfc.temporal.drop_in import start_activity

    if organization_id is None:
        organization = get_user_organization(User.objects.get(id=user_id))
        organization_id = organization.id if organization else None
    # Marketplace / additional-org onboarding also needs a durable intent.
    if organization_id is not None:
        DemoSeedRequest.objects.get_or_create(
            organization_id=organization_id, defaults={"user_id": user_id}
        )
    start_activity(
        "run_post_registration_activity",
        args=(user_id, generated_password),
        kwargs={"organization_id": str(organization_id)} if organization_id else {},
        queue="default",
        task_id=f"post-registration-{organization_id or user_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        dispatch_timeout_seconds=2,
    )
