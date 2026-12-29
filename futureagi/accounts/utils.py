import inspect
import os
import re
import secrets
import string
import threading
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

import requests
import structlog
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.exceptions import ValidationError as DRFValidationError
from slack_sdk import WebhookClient

from accounts.invite_tokens import invite_token_generator, record_accept_link_sent
from accounts.models.blocked_email_domain import BlockedEmailDomain
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.waitlist import WaitlistEntry
from accounts.serializers.user import SignupValuesSerializer, UserSignupSerializer
from accounts.services.invite_grants import (
    INVITE_RESEND,
    check_pending_invite_grant,
    invite_workspace_levels,
)
from accounts.services.invite_identity import (
    InviteAddressRefused,
    resolve_invite_account,
)
from accounts.waitlist.gate import signup_is_gated, waitlist_env_enabled
from analytics.utils import (
    MixpanelEvents,
    get_mixpanel_properties,
    mixpanel_slack_notfy,
    mixpanel_tracker,
    track_mixpanel_event,
)
from saml2_auth.models import SAMLMetadataModel
from tfc.constants.email import (
    EmailDomainKind,
    classify_email_domain,
    default_organization_name,
    normalize_domain_separators,
    normalize_email_domain,
)
from tfc.constants.email import is_disposable_email_domain as is_disposable_email_domain
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_loader import is_cloud_env
from tfc.routers import force_primary
from tfc.settings.settings import ssl
from tfc.utils.email import email_delivery_configured, email_helper
from tfc.utils.email_fields import InternationalizedEmailValidator
from tfc.utils.parse_errors import parse_serialized_errors
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)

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
    (users with no membership records at all for this org, soft-deleted
    rows included).
    """
    mem = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization, is_active=True
    ).first()
    if mem:
        return mem.role

    # Fallback: legacy field (only for truly legacy accounts)
    # Users with deactivated memberships should NOT get this fallback.
    if user.organization_id and user.organization_id == organization.id:
        has_any_membership = OrganizationMembership.all_objects.filter(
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


def lock_account_and_membership(organization, target_user, *, no_key=False):
    """Lock ``target_user``'s account row, then their membership row in
    ``organization``, and return that row (active or not) or ``None``.

    For callers that read neither the Owner rows nor the legacy role: nothing
    else is locked, so two of them working on different members never wait on
    each other's rows. The order, account row then membership, is the one
    ``lock_account_and_owner_memberships`` takes. With ``no_key=True``,
    concurrent grants can reference the membership while its role and active
    state remain stable.
    """
    target_user.lock_row()
    return (
        OrganizationMembership.no_workspace_objects.select_for_update(no_key=no_key)
        .filter(user=target_user, organization=organization)
        .order_by("pk")
        .first()
    )


def lock_account_membership_and_seats(
    organization,
    target_user,
    *,
    workspace_ids=None,
    no_key=False,
):
    """Lock ``target_user``'s account row, organization membership, and
    workspace seats in canonical primary-key order inside a transaction.

    Canonical multi-seat lock hierarchy shared with ``lock_member_role_rows``:
    ``User (pk) -> OrganizationInvite (pk) -> OrganizationMembership (pk) ->
    WorkspaceMembership (pk)``.

    Returns ``(org_membership, workspace_seats)``.
    """
    from accounts.models.workspace import WorkspaceMembership

    org_membership = lock_account_and_membership(
        organization, target_user, no_key=no_key
    )
    seats_qs = WorkspaceMembership._base_manager.select_for_update(of=("self",)).filter(
        user=target_user,
        workspace__organization=organization,
    )
    if workspace_ids is not None:
        seats_qs = seats_qs.filter(workspace_id__in=list(workspace_ids))
    workspace_seats = list(seats_qs.order_by("pk"))
    return org_membership, workspace_seats


def lock_accounts_memberships_and_seats(
    organization,
    target_users,
    *,
    workspace_ids=None,
    no_key=False,
):
    """Batch-lock multiple users' account rows, organization memberships, and
    workspace seats in strict canonical primary-key order inside a transaction.

    Acquires all rows of each table in PK order before moving to the next table:
    ``ALL User (pk) -> ALL OrganizationMembership (pk) -> ALL WorkspaceMembership (pk)``.
    This prevents AB-BA deadlocks when concurrent batch writers touch the same
    set of users in different caller-supplied orders.

    Returns ``(org_memberships_by_user_id, workspace_seats)``.
    """
    from accounts.models.workspace import WorkspaceMembership

    user_ids = sorted({u.pk for u in target_users if u is not None})
    if not user_ids:
        return {}, []

    list(
        User.objects.select_for_update(no_key=True)
        .filter(pk__in=user_ids)
        .order_by("pk")
    )
    org_memberships = list(
        OrganizationMembership.no_workspace_objects.select_for_update(no_key=no_key)
        .filter(user_id__in=user_ids, organization=organization)
        .order_by("pk")
    )
    org_memberships_by_user_id: dict[object, OrganizationMembership] = {}
    for mem in org_memberships:
        org_memberships_by_user_id.setdefault(mem.user_id, mem)

    seats_qs = WorkspaceMembership._base_manager.select_for_update(of=("self",)).filter(
        user_id__in=user_ids,
        workspace__organization=organization,
    )
    if workspace_ids is not None:
        seats_qs = seats_qs.filter(workspace_id__in=list(workspace_ids))
    workspace_seats = list(seats_qs.order_by("pk"))
    return org_memberships_by_user_id, workspace_seats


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


SIGNUP_DOMAIN_BLOCKED_MESSAGE = "Sign-ups from this email domain are not allowed."


class EmailDomainBlocked(Exception):
    """Raised when a new account's email domain is in BlockedEmailDomain."""

    def __init__(self, message=SIGNUP_DOMAIN_BLOCKED_MESSAGE):
        super().__init__(message)


def is_blocked_email_domain(domain_or_email: str) -> bool:
    """True if the domain, or a parent of it, was blocked in Django admin.

    `a.b.example.com` checks itself, `b.example.com` and `example.com`. The bare
    top-level domain is never checked, so no single row can block every
    address under it.
    """
    domain = normalize_email_domain(domain_or_email or "")
    parts = [part for part in domain.split(".") if part]
    suffixes = [".".join(parts[i:]) for i in range(len(parts) - 1)]
    if not suffixes:
        return False
    return BlockedEmailDomain.objects.filter(domain__in=suffixes).exists()


def is_work_email(email: str, *, refuse_saml_members: bool = True) -> bool:
    """Check the address format, SAML requirement and company domain.

    The SAML requirement concerns members who already have an account. Public
    sign-up answers alike for every existing account, so it passes
    ``refuse_saml_members=False``.
    """
    email = email.strip().lower()

    local, separator, domain = email.partition("@")
    address = local + separator + normalize_domain_separators(domain)
    if not re.fullmatch(r"[^@]+@[^@]+\.[^@]+", address):
        return False

    saml_org_ids = SAMLMetadataModel.objects.values_list("organization_id", flat=True)
    logger.info(f"ORG IDS: {saml_org_ids}")
    saml_user_ids = OrganizationMembership.no_workspace_objects.filter(
        organization_id__in=saml_org_ids, is_active=True
    ).values_list("user_id", flat=True)
    users = User.objects.filter(id__in=saml_user_ids).values_list("email", flat=True)
    if email in users and refuse_saml_members:
        raise Exception(
            "SAML authentication is required for your organization. Please log in using SAML."
        )

    domain = normalize_email_domain(domain)
    return classify_email_domain(domain) is EmailDomainKind.COMPANY


def _check_signup_address(
    email: str, *, refuse_saml_members: bool = True
) -> bool | None:
    """Refuse an address that a new account cannot be created for.

    Returns True for a work address, or None where any address is accepted.
    """
    # A domain the team blocked in admin is refused on every deployment,
    # whatever ALLOW_ANY_EMAIL says.
    if is_blocked_email_domain(email):
        raise EmailDomainBlocked()

    # Only managed cloud requires a work address. A self-hosted install — EE
    # licensed or not — is run by people signing up on whatever address they
    # have, and the operator already controls who can reach the instance.
    is_cloud = is_cloud_env(settings.CLOUD_DEPLOYMENT)
    allow_any_email = (
        os.getenv("ALLOW_ANY_EMAIL", "false" if is_cloud else "true").lower() == "true"
    )
    # Public sign-up (refuse_saml_members=False) runs the work address check for
    # every address. Where any address is accepted, its result refuses nothing.
    if allow_any_email and refuse_saml_members:
        return None
    work_email = is_work_email(email, refuse_saml_members=refuse_saml_members)
    if allow_any_email:
        return None
    if not work_email:
        raise WorkEmailRequired()
    return True


def check_signup_values(data: dict) -> None:
    """Refuse the public sign-up values that no new account can be created from.

    A refusal follows from the submitted values alone. The address is looked up
    as an account only once they pass.
    """
    email = data["email"].lower()
    _check_signup_address(email, refuse_saml_members=False)
    values = {**data, "email": email, "company_name": ""}
    if not values.get("password"):
        values.pop("password", None)
    serializer = SignupValuesSerializer(data=values)
    if not serializer.is_valid():
        raise DRFValidationError(serializer.errors)
    # create_user refuses some domain spellings, such as one that folds to ASCII.
    User.objects.normalize_email(email)


@transaction.atomic
def first_signup(
    data,
    mode=None,
    telemetry_source="web",
    *,
    seed_demo_data: bool = True,
    self_serve: bool = False,
    email_verified: bool = False,
):
    """Create a user who owns a new organization.

    ``self_serve``: a public signup (email, Google, GitHub, Microsoft); only these
    can join the launch waitlist. ``email_verified``: the provider or flow proved
    the address; an unverified one never gets the allow-list exemption.
    """
    if not data.get("email"):
        raise Exception("Email not provided")

    data["email"] = data["email"].lower()
    # Defensive stripping of deprecated account-update parameters
    data.pop("old_email", None)
    data.pop("update_true", None)
    # No password supplied: the account is created with an unusable password
    # (UserSignupSerializer.create) and the welcome email carries a link to
    # set one. A password is never generated here to be sent anywhere.
    if not data.get("password"):
        data.pop("password", None)
    data.pop("allow_email", False)  # Remove but don't store
    data["company_name"] = default_organization_name(data["email"])

    # None: any address is accepted here, so none was checked.
    work_email = _check_signup_address(data["email"])

    gated = self_serve and signup_is_gated(data["email"], email_verified=email_verified)

    serializer = UserSignupSerializer(data=data)
    if serializer.is_valid():
        user = serializer.save()
        organization = Organization.objects.create(
            name=data["company_name"], region=settings.REGION, waitlist_gated=gated
        )
        user.organization = organization
        user.organization_role = "Owner"
        user.is_active = True
        try:
            from omega_rollout.service import seed_selfhost_defaults

            seed_selfhost_defaults()
        except Exception:  # noqa: BLE001 - rollout seeding must not block signup
            logger.warning("omega_rollout_signup_seed_failed", exc_info=True)
        from agentcc.services.config_push import OrgConfigRejected
        from agentcc.services.org_config_service import seed_selfhost_mcp_default

        try:
            seed_selfhost_mcp_default(organization)
        except (DatabaseError, OrgConfigRejected, ValueError):
            logger.warning(
                "agentcc_selfhost_mcp_seed_failed",
                org_id=str(organization.id),
                exc_info=True,
            )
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
        from accounts.models.workspace import WorkspaceMembership
        from accounts.services.default_workspace import get_or_create_default_workspace

        default_ws, _ = get_or_create_default_workspace(organization, created_by=user)
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=default_ws,
            defaults={
                "role": "workspace_admin",
                "level": Level.WORKSPACE_ADMIN,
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

        if gated:
            WaitlistEntry.objects.create(
                user=user, organization=organization, work_email=bool(work_email)
            )
    else:
        raise DRFValidationError(serializer.errors)

    email = data.get("email", None)
    organization = get_user_organization(user)

    if email:
        # The stored address is the normalized one (an IDNA domain is kept in
        # its ASCII form), so read the account back by its key.
        user = User.objects.get(pk=user.pk)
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
            # A waitlisted org's only system key stays disabled until the grant.
            system_key = OrgApiKey.no_workspace_objects.create(
                organization=organization, type="system", enabled=not gated
            )
            transaction.on_commit(
                lambda key_id=system_key.id, org_id=organization.id: (
                    _record_signup_api_key_event(key_id, org_id)
                )
            )
        # The intent and account commit together. Only the E2E image's explicit
        # clean-actor endpoint opts out; public signup always uses the default.
        if seed_demo_data:
            ensure_demo_seed_intent(organization.id, user.id, dispatch=False)
            transaction.on_commit(
                lambda user_id=user.id: process_post_registration(user_id),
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
    InternationalizedEmailValidator()(email)
    # Before the password: ./bin/install counts "already exists" as success.
    if User.objects.filter(email__iexact=email).exists():
        raise ValidationError(f"A user with the email {email} already exists.")
    # UserSignupSerializer trims the password before it validates and stores it.
    validate_password(password.strip(), user=User(email=email, name=full_name))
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


def workspace_invite_has_deactivated_account(emails: list[str]) -> bool:
    """Check invitees under account locks held by the caller's write transaction."""
    if not emails:
        return False

    # Match User.save's lock order. Both locks last until the invite transaction ends.
    with cooperative_pg_response_writer():
        accounts = (
            User.objects.select_for_update(no_key=True)
            .alias(email_lower=Lower("email"))
            .filter(email_lower__in=[email.lower() for email in emails])
            .order_by("pk")
        )
        for account in accounts:
            if account.is_deactivated:
                logger.info(
                    "workspace_invite_refused_deactivated_account",
                    user_id=str(account.id),
                )
                return True
    return False


def removed_membership_refusal(user, organization, email):
    """The error code for inviting ``user`` back into ``organization``, if any.

    A membership row in the organization that was removed or deactivated comes
    back only through Reactivate or an organization Admin's invite, which check
    who may restore it and at what level. Returns ``INVITE_PENDING_EXPIRED``
    when the account has never been active and every invite still pending for
    ``email`` has expired, ``INVITE_MEMBERSHIP_REMOVED`` for any other such row,
    and ``None`` for a current member, an account with no membership row here,
    or one that has never been active and holds an invite it can still accept.
    """
    org_memberships = OrganizationMembership.all_objects.filter(
        user=user, organization=organization
    )
    if not org_memberships.exists():
        return None
    live_membership = org_memberships.filter(deleted=False).first()
    if live_membership is not None and live_membership.is_active:
        return None
    # Only an account that has never been active is still waiting to join;
    # any other inactive row was removed or deactivated, whatever invite was
    # left open. The invite must also be one that can still be accepted.
    if live_membership is not None and not user.is_active and not user.ever_activated:
        # Only offers addressed to this account count, not another account's
        # offer for a differently cased spelling of the address.
        pending_invites = list(
            OrganizationInvite.pending_for(user).filter(organization=organization)
        )
        if any(not invite.is_expired for invite in pending_invites):
            return None
        if pending_invites:
            return "INVITE_PENDING_EXPIRED"
    return "INVITE_MEMBERSHIP_REMOVED"


def persist_pending_org_invite(
    organization,
    target_email,
    org_role,
    workspace_role,
    workspaces,
    invited_by,
    workspace_access=None,
    accepted_by=None,
):
    """Create or refresh the PENDING OrganizationInvite for a newly invited user.

    The accept-invite flow (accept_invitation_mail) rejects any link that has
    no pending invite, and invite.accept() materializes the org + workspace
    memberships from level/workspace_access. Without this row the invite email
    link always renders as "expired or invalid".

    Keyed on (organization, target_email, status=PENDING) to match the
    unique_pending_invite_per_org_email constraint. org_role may be None for
    workspace-only invites (falls back to Level.VIEWER). workspace_access,
    when given, is written as is instead of workspace_role in each of
    workspaces. An existing pending invite also gets a fresh expiry, so the
    new email has a full validity period. Returns the invite.
    """
    org_level = Level.from_string(org_role) if org_role else Level.VIEWER
    if workspace_access is None:
        ws_level = Level.from_string(Level.normalize_ws_role(workspace_role))
        workspace_access = [
            {"workspace_id": str(w.id), "level": ws_level} for w in workspaces
        ]
    defaults = {
        "level": org_level,
        "workspace_access": workspace_access,
        "invited_by": invited_by,
    }
    if accepted_by is not None:
        defaults["accepted_by"] = accepted_by
    invite, created = OrganizationInvite.objects.update_or_create(
        organization=organization,
        target_email=target_email,
        status=InviteStatus.PENDING,
        defaults=defaults,
    )
    if not created:
        invite.refresh_expiration()
    return invite


def refresh_pending_invite_expiration(organization, email, *, actor, user=None):
    """Reset the expiry of the matching PENDING OrganizationInvite for this
    email, if one exists (#2437), and return it.

    Every place that resends an invitation email must call this, before the
    email goes out, or the invite still reads as expired anywhere
    OrganizationInvite.is_expired is checked (e.g. the members list), even
    though a fresh email went out.

    ``actor`` must be allowed to resend the invite at its own level, the rule
    InviteResendAPIView applies. Otherwise this raises InviteGrantRefused,
    changes nothing, and the caller sends no email.

    Returns None when there's no matching invite row. Not every legacy
    invitee has one, and that's fine: resending still just re-sends their
    email.
    """
    if user is not None:
        invite = (
            OrganizationInvite.pending_for(user)
            .filter(organization=organization)
            .first()
        )
    else:
        from accounts.services.invite_identity import (
            InviteAddressRefused,
            resolve_invite_account,
        )

        try:
            resolved_user = resolve_invite_account(email)
        except InviteAddressRefused:
            return None
        if resolved_user is not None:
            invite = (
                OrganizationInvite.pending_for(resolved_user)
                .filter(organization=organization)
                .first()
            )
        else:
            matches = list(
                OrganizationInvite.objects.filter(
                    organization=organization,
                    target_email__iexact=email,
                    status=InviteStatus.PENDING,
                )[:2]
            )
            invite = matches[0] if len(matches) == 1 else None
    if invite is None:
        return None
    check_pending_invite_grant(
        actor,
        organization,
        operation=INVITE_RESEND,
        org_level=invite.level,
        workspace_levels=invite_workspace_levels(invite),
        existing_invite=invite,
    )
    invite.refresh_expiration()
    return invite


def invite_resend_skip_event(user, organization):
    """Return the log event for an invitation resend that must send nothing to
    ``user``, or None when the email may go out.

    A fresh invitation link suits only an account still waiting on its invite
    in ``organization``: never a deactivated account (it comes back only
    through Reactivate), never an active account, and never one without a
    pending invitation (the state the accept link needs). The per-member and
    bulk resend routes ask this before they issue a password or a link, and
    answer a skipped recipient exactly as they answer one that was sent it.
    """
    if user.is_deactivated:
        return "invite_email_skipped_deactivated_account"
    if user.is_active:
        return "invite_email_skipped_active_account"
    has_pending_invite = OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=user.email,
        status=InviteStatus.PENDING,
    ).exists()
    if not has_pending_invite:
        return "invite_email_skipped_no_pending_invite"
    return None


def build_invite_accept_link(user, *, offer=None, mailbox_only=False):
    """Build the accept-invite link for an inactive invited user.

    Same URL that goes out in invite_user.html — OSS deployments surface it in
    the API so an admin can share it manually when SMTP isn't configured.
    """
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    if offer is None:
        token = invite_token_generator.make_token(user)
    elif offer.organization_id != user.organization_id:
        token = invite_token_generator.make_token_from_elsewhere(user, offer)
    else:
        kind = "mail" if mailbox_only else "offer"
        generator = invite_token_generator.for_offer(offer, mailbox_only=mailbox_only)
        token = f"{kind}-{generator.make_token(user)}"
    return f"{settings.APP_BASE_URL}/auth/jwt/invitation/accept/{uid}/{token}"


def build_existing_user_invite_accept_link(user, offer):
    """Build the invite-accept link for an existing active user."""
    from accounts.invite_tokens import make_existing_user_invite_token

    token = make_existing_user_invite_token(user, offer)
    return f"{settings.APP_BASE_URL}/auth/jwt/invitation/accept-existing/{token}"


def _is_offer_for(offer, user):
    """Whether this pending offer is ``user``'s, its address in any letter case."""
    return OrganizationInvite.pending_for(user).filter(pk=offer.pk).exists()


def build_invite_links(invites):
    """Map each home organization's exact pending offer to its activation link."""
    from tfc.ee_gating import is_oss

    if not invites or not is_oss():
        return {}

    pending = [invite for invite in invites if invite.status == InviteStatus.PENDING]
    if not pending:
        return {}

    pending_ids = [invite.pk for invite in pending if invite.pk is not None]
    db_lower_by_pk = (
        dict(
            OrganizationInvite.objects.using("default")
            .filter(pk__in=pending_ids)
            .annotate(target_email_lower=Lower("target_email"))
            .values_list("pk", "target_email_lower")
        )
        if pending_ids
        else {}
    )
    # An offer belongs to the account its address names exactly. Only an
    # offer no account is named by exactly is matched on the database's
    # Lower(), and only when that match is to one offer: two accounts whose
    # addresses differ in case each keep their own offer.
    exact_offers = {
        (invite.organization_id, invite.target_email): invite for invite in pending
    }
    offers_by_lower: dict[tuple[object, str], list[OrganizationInvite]] = {}
    for invite in pending:
        key = (
            invite.organization_id,
            db_lower_by_pk.get(invite.pk, invite.target_email.lower()),
        )
        offers_by_lower.setdefault(key, []).append(invite)
    org_ids = {invite.organization_id for invite in pending}
    users = list(
        User.objects.using("default")
        .annotate(email_lower=Lower("email"))
        .filter(
            ~User.ever_activated_q(),
            organization_id__in=org_ids,
            email_lower__in=[email for _, email in offers_by_lower],
            is_active=False,
        )
    )
    named = {(user.organization_id, user.email) for user in users}
    links = {}
    for user in users:
        offer = exact_offers.get((user.organization_id, user.email))
        if offer is None:
            unnamed = [
                invite
                for invite in offers_by_lower.get(
                    (user.organization_id, user.email_lower), []
                )
                if (invite.organization_id, invite.target_email) not in named
            ]
            offer = unnamed[0] if len(unnamed) == 1 else None
            # The rule its link is checked by; the page may not show every offer.
            if offer is not None and not _is_offer_for(offer, user):
                offer = None
        if (
            offer is not None
            and offer.pk not in links
            and offer.accepted_by_id in (None, user.pk)
        ):
            links[offer.pk] = build_invite_accept_link(user, offer=offer)
    return links


def build_password_reset_link(uidb64, token):
    """Build the password-reset link for an already-issued uid/token pair.

    Same URL reset_password.html renders. Prefers the configured public
    frontend origin (``FRONTEND_BASE_URL``) over ``APP_BASE_URL``. The uid and
    token are passed in rather than derived here because the caller has already
    minted the AuthToken that the token encodes — building a second one would
    leave a stray active token.
    """
    base_url = (
        getattr(settings, "FRONTEND_BASE_URL", "") or settings.APP_BASE_URL
    ).rstrip("/")
    return f"{base_url}/auth/jwt/verify/{uidb64}/{token}"


@dataclass(frozen=True)
class InviteEmail:
    """Delivery for one account; link is set only for a shareable home-org offer."""

    account: User
    link: str | None
    deliver: Callable[[], None]


def send_invite_email(
    email, organization, inviter, *, prepare_only=False, offer=None
) -> InviteEmail | None:
    """Prepare mail for the resolved account and deliver it after commit.

    A caller deciding whether to update an existing invite can request the
    prepared message and schedule delivery once that decision is made.
    """
    from tfc.ee_gating import is_oss

    existing = resolve_invite_account(email, allow_new=prepare_only)
    if existing is None:
        if not prepare_only:
            logger.info(
                "invite_email_skipped_no_user",
                user_id="unknown account",
                organization_id=str(organization.id),
            )
        return None
    if existing.is_deactivated:
        logger.info(
            "invite_email_skipped_deactivated_account", user_id=str(existing.id)
        )
        raise InviteAddressRefused

    org_name = organization.display_name or organization.name
    subject = f"You are invited to join {org_name} - Future AGI"
    context = {
        "org_name": org_name,
        "invited_by": inviter.name,
        "app_url": settings.APP_URL,
        "ssl": ssl,
    }
    template = "existing_user_invite.html"
    link = None
    has_accept_link = False
    if not existing.is_active:
        template = "invite_user.html"
        if (
            is_oss()
            and offer is not None
            and offer.organization_id == organization.pk
            and _is_offer_for(offer, existing)
        ):
            context["invite_link"] = build_invite_accept_link(existing, offer=offer)
            # Only the account's home organization may see its link.
            if offer.organization_id == existing.organization_id:
                link = context["invite_link"]
        elif (
            not is_oss()
            and offer is not None
            and offer.status == InviteStatus.PENDING
            and offer.organization_id == existing.organization_id == organization.pk
            and offer.target_email == existing.email
        ):
            context["invite_link"] = build_invite_accept_link(
                existing, offer=offer, mailbox_only=True
            )
        else:
            context["invite_link"] = build_invite_accept_link(existing)
    elif (
        offer is not None
        and offer.status == InviteStatus.PENDING
        and offer.organization_id == organization.pk
        and offer.accepted_by_id in (None, existing.pk)
    ):
        context["invite_link"] = build_existing_user_invite_accept_link(existing, offer)
        has_accept_link = True

    recipient = existing.email
    user_id = str(existing.pk)
    organization_id = str(organization.pk)

    def deliver():
        try:
            email_helper(subject, template, context, [recipient])
            if has_accept_link:
                record_accept_link_sent(offer)
        except Exception as exc:  # noqa: BLE001 - mail failures log the class only
            logger.error(
                "invite_email_failed",
                user_id=user_id,
                organization_id=organization_id,
                error_type=type(exc).__name__,
            )

    if not prepare_only:
        transaction.on_commit(deliver)
    return InviteEmail(existing, link, deliver)


def issue_password_reset_token(user, *, welcome=False):
    """Mint the one-use token behind a password reset link for ``user``.

    Returns ``(token_row, uidb64, token)``; pass the last two to
    build_password_reset_link. A welcome link (``welcome=True``) is a reset
    link with the same purpose, origin and confirm endpoint; its payload also
    carries WELCOME_LINK_CLAIM, so the confirm endpoint gives it
    WELCOME_LINK_EXPIRATION_MINUTES instead of the reset lifetime.
    """
    from django.utils import timezone

    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import (
        PASSWORD_RESET_ORIGIN,
        PASSWORD_RESET_PURPOSE,
        WELCOME_LINK_CLAIM,
        AuthToken,
        AuthTokenType,
    )

    token_row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        auth_origin=PASSWORD_RESET_ORIGIN,
    )
    payload: dict[str, str | bool] = {
        "user_id": str(user.id),
        "id": str(token_row.id),
        "purpose": PASSWORD_RESET_PURPOSE,
    }
    if welcome:
        payload[WELCOME_LINK_CLAIM] = True
    token = generate_encrypted_message(payload)
    uidb64 = urlsafe_base64_encode(force_bytes(user.id))
    return token_row, str(uidb64), token


def send_signup_email(user):
    """Welcome a new account that has no password yet, with a link to set one.

    The link is a welcome reset link (issue_password_reset_token with
    ``welcome=True``); it lives for WELCOME_LINK_EXPIRATION_MINUTES, the
    lifetime the email states, and the email says a fresh link comes from
    "Forgot password". Where mail is not delivered (console or dummy backend)
    no link is minted, so none is printed to a log.
    """
    from accounts.models.auth_token import WELCOME_LINK_EXPIRATION_MINUTES

    if not email_delivery_configured():
        logger.info("signup_email_skipped_no_delivery", user_id=str(user.id))
        return

    token_row, uidb64, token = issue_password_reset_token(user, welcome=True)
    # The link is never logged; the row id ties this email to the confirmation.
    logger.info(
        "signup_set_password_link_issued",
        user_id=str(user.id),
        reset_token_id=str(token_row.id),
    )
    email_helper(
        "Welcome to Future AGI - Your Account is Ready!",
        "user_onboard.html",
        {
            "first_name": (user.name or "").split(" ")[0],
            "set_password_link": build_password_reset_link(uidb64, token),
            "link_valid_days": WELCOME_LINK_EXPIRATION_MINUTES // (24 * 60),
            "app_url": settings.APP_URL,
        },
        [user.email],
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
        return False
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
        return True
    except Exception as e:
        logger.error(f"Failed to send Slack notification: {str(e)}")
        return False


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
        err_response = e.response
        status_code = err_response.status_code if err_response is not None else None
        logger.error(
            "hubspot_login_update_failed",
            error_type=type(e).__name__,
            status_code=status_code,
        )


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


def ensure_demo_seed_intent(organization_id, user_id, *, dispatch: bool) -> bool:
    """Create the durable seed intent unless the org is on the waitlist; optionally dispatch.

    Reads the org's flag, not the gate, so a waitlisted org is seeded only through
    its grant, even while the runtime switch is off.
    """
    from accounts.models.demo_seed import DemoSeedRequest

    if waitlist_env_enabled():
        with force_primary():
            if Organization.objects.filter(
                pk=organization_id, waitlist_gated=True
            ).exists():
                return False
    DemoSeedRequest.objects.get_or_create(
        organization_id=organization_id, defaults={"user_id": user_id}
    )
    if dispatch:
        if transaction.get_connection().in_atomic_block:
            transaction.on_commit(lambda: _dispatch_demo_seeding(organization_id))
        else:
            _dispatch_demo_seeding(organization_id)
    return True


def _run_post_registration(
    user_id,
    organization_id=None,
    send_set_password_link=False,
):
    """Process post-registration steps in a separate thread"""
    user = User.objects.get(id=user_id)
    if user:
        # Only an account created without a password is sent the welcome
        # email; it carries the link that sets the first password. A job from
        # the previous release asks for the link explicitly, because that
        # release had already given the account a password (see
        # run_post_registration_activity). Remove that flag next release.
        if send_set_password_link or not user.has_usable_password():
            send_signup_email(user)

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
        # Also accept workflows dispatched by older app versions.
        ensure_demo_seed_intent(org_id, user.id, dispatch=True)


def existing_member_access_will_change(existing_user, organization, workspace_access):
    """Check if re-inviting an existing active member would actually grant new
    access. Only workspace access counts: an invite keeps their org role."""
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    existing_membership = OrganizationMembership.no_workspace_objects.filter(
        user=existing_user,
        organization=organization,
        is_active=True,
    ).first()
    if not existing_membership:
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


INVITE_SIGNUP_REPORTING_KEY = "invite_signup_reporting"
LEGACY_INVITE_SIGNUP_REPORTED_KEY = "invite_signup_reported"
_INVITE_REPORT_DESTINATIONS = ("hubspot", "slack", "mixpanel")
_INVITE_REPORT_CLAIM_LEASE = timedelta(minutes=15)


class ReportingDeliveryError(RuntimeError):
    """A known destination failure that should make Temporal retry the task."""


def _new_invite_reporting_state():
    return {
        "status": "pending",
        "destinations": dict.fromkeys(_INVITE_REPORT_DESTINATIONS, "pending"),
    }


def _invite_reporting_state(config):
    state = config.get(INVITE_SIGNUP_REPORTING_KEY)
    if isinstance(state, dict):
        state = dict(state)
        destinations = dict(state.get("destinations") or {})
        for name in _INVITE_REPORT_DESTINATIONS:
            destinations.setdefault(name, "pending")
        state["destinations"] = destinations
        state.setdefault("status", "pending")
        return state
    if config.get(LEGACY_INVITE_SIGNUP_REPORTED_KEY) is True:
        return {
            "status": "complete",
            "destinations": dict.fromkeys(_INVITE_REPORT_DESTINATIONS, "sent"),
        }
    return _new_invite_reporting_state()


def _claim_invite_reporting_destination(user_id, destination):
    """Atomically claim one destination with a recoverable lease.

    A Temporal retry can happen after an external provider accepted a request
    but before our database write. A live claim is not replayed; a stale claim
    past the bounded provider lease is reclaimed so a dead worker cannot strand
    the report forever. Known provider failures release the claim immediately.
    """
    with transaction.atomic():
        user = User.objects.select_for_update().get(id=user_id)
        config = dict(user.config) if isinstance(user.config, dict) else {}
        state = _invite_reporting_state(config)
        current = state["destinations"].get(destination, "pending")
        if isinstance(current, dict):
            current_status = current.get("status")
            claimed_at = parse_datetime(current.get("claimed_at", ""))
            if (
                current_status == "claimed"
                and claimed_at
                and timezone.now() - claimed_at < _INVITE_REPORT_CLAIM_LEASE
            ):
                return None, None, True
            current = "pending"
        if current in {"sent", "skipped"}:
            return None, None, False
        claim_token = uuid.uuid4().hex
        state["destinations"][destination] = {
            "status": "claimed",
            "claimed_at": timezone.now().isoformat(),
            "claim_token": claim_token,
        }
        state["status"] = "in_progress"
        config[INVITE_SIGNUP_REPORTING_KEY] = state
        user.config = config
        user.save(update_fields=["config"])
        return user, claim_token, False


def _finish_invite_reporting_destination(user_id, destination, claim_token, result):
    with transaction.atomic():
        user = User.objects.select_for_update().get(id=user_id)
        config = dict(user.config) if isinstance(user.config, dict) else {}
        state = _invite_reporting_state(config)
        current = state["destinations"].get(destination)
        if not isinstance(current, dict) or current.get("claim_token") != claim_token:
            return False
        state["destinations"][destination] = result
        if all(
            state["destinations"].get(name) in {"sent", "skipped"}
            for name in _INVITE_REPORT_DESTINATIONS
        ):
            state["status"] = "complete"
            config[LEGACY_INVITE_SIGNUP_REPORTED_KEY] = True
        else:
            state["status"] = "pending"
        config[INVITE_SIGNUP_REPORTING_KEY] = state
        user.config = config
        user.save(update_fields=["config"])
        return True


def _release_invite_reporting_destination(user_id, destination, claim_token):
    with transaction.atomic():
        user = User.objects.select_for_update().get(id=user_id)
        config = dict(user.config) if isinstance(user.config, dict) else {}
        state = _invite_reporting_state(config)
        current = state["destinations"].get(destination)
        if not isinstance(current, dict) or current.get("claim_token") != claim_token:
            return False
        state["destinations"][destination] = "pending"
        state["status"] = "pending"
        config[INVITE_SIGNUP_REPORTING_KEY] = state
        user.config = config
        user.save(update_fields=["config"])
        return True


def mark_invite_acceptance_reporting_pending(user):
    """Persist the outbox marker in the same transaction as acceptance."""
    config = dict(user.config) if isinstance(user.config, dict) else {}
    state = _invite_reporting_state(config)
    if state.get("status") == "complete":
        return
    config[INVITE_SIGNUP_REPORTING_KEY] = state
    user.config = config
    user.save(update_fields=["config"])


def schedule_invite_acceptance_reporting(user):
    """Persist a pending report, then queue it with a stable per-user id.

    If Temporal is unavailable the pending state remains durable and can be
    retried by a later authenticated login; acceptance itself stays committed.
    """
    with transaction.atomic():
        queued_user = User.objects.select_for_update().get(id=user.id)
        config = (
            dict(queued_user.config) if isinstance(queued_user.config, dict) else {}
        )
        if _invite_reporting_state(config).get("status") == "complete":
            return None
        mark_invite_acceptance_reporting_pending(queued_user)

    from temporalio.common import WorkflowIDConflictPolicy

    import tfc.temporal.background_tasks.activities  # noqa: F401
    from tfc.temporal.drop_in import start_activity

    return start_activity(
        "run_invite_acceptance_reporting_activity",
        args=(str(user.id),),
        queue="default",
        task_id=f"invite-signup-report-{user.id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


def retry_pending_invite_acceptance_reporting(user):
    config = user.config if isinstance(user.config, dict) else {}
    raw_state = config.get(INVITE_SIGNUP_REPORTING_KEY)
    if not isinstance(raw_state, dict):
        return
    if raw_state.get("status") not in {"pending", "in_progress"}:
        return
    try:
        schedule_invite_acceptance_reporting(user)
    except Exception:
        logger.exception(
            "invite_signup_reporting_retry_schedule_failed", user_id=str(user.id)
        )


def report_invite_acceptance(user_id):
    """Deliver each signup destination once, retrying only known failures.

    The row lock makes claims mutually exclusive. A provider exception releases
    only that destination; prior successful destinations stay complete. An
    interrupted claimed call is intentionally not replayed blindly because
    Slack and Mixpanel do not provide a shared idempotency-key API.
    """
    from analytics.utils import (
        MixpanelEvents,
        get_mixpanel_properties,
        track_mixpanel_event,
    )

    user = User.objects.select_related("organization").get(id=user_id)
    config = user.config if isinstance(user.config, dict) else {}
    state = _invite_reporting_state(config)
    if state.get("status") == "complete":
        logger.info("invite_signup_report_already_sent", user_id=str(user_id))
        return

    saw_active_claim = False
    hubspot_updated = False
    for destination in _INVITE_REPORT_DESTINATIONS:
        claimed_user, claim_token, active_claim = _claim_invite_reporting_destination(
            user_id, destination
        )
        if active_claim:
            saw_active_claim = True
            continue
        if claimed_user is None:
            continue
        try:
            if destination == "hubspot":
                if os.getenv("ENV_TYPE") == "local" or not hubspot_is_configured():
                    result = "skipped"
                else:
                    updated, err = send_hubspot_notification(claimed_user)
                    if not updated:
                        raise ReportingDeliveryError(err or "HubSpot delivery failed")
                    hubspot_updated = True
                    result = "sent"
            elif destination == "slack":
                if (
                    os.getenv("ENV_TYPE") == "local"
                    or not slack_signup_webhook_is_configured()
                ):
                    result = "skipped"
                elif not send_slack_notification(
                    claimed_user, updated=hubspot_updated, err=None
                ):
                    raise ReportingDeliveryError("Slack delivery failed")
                else:
                    result = "sent"
            else:
                properties = get_mixpanel_properties(user=claimed_user, mode="invite")
                properties["signup_origin"] = "invite_acceptance"
                if track_mixpanel_event(
                    MixpanelEvents.SIGNUP.value,
                    properties,
                    raise_on_error=True,
                ):
                    result = "sent"
                else:
                    result = "skipped"
        except Exception:
            _release_invite_reporting_destination(user_id, destination, claim_token)
            raise
        _finish_invite_reporting_destination(user_id, destination, claim_token, result)

    if saw_active_claim:
        raise ReportingDeliveryError("Invite reporting destination is already running")


# TODO: use async views to replace this code. its wrong
def process_post_registration(user_id, organization_id=None):
    """Best-effort fast path; the persisted seed request is recovered on a schedule.

    Only ids go into the activity's arguments: they are stored in workflow
    history, so nothing that signs anyone in may travel there. For one release
    the second positional argument is a ``None`` placeholder (see below).
    """
    from temporalio.common import WorkflowIDConflictPolicy

    # Import the activity to register it
    import tfc.temporal.background_tasks.activities  # noqa: F401
    from tfc.temporal.drop_in import start_activity

    if organization_id is None:
        organization = get_user_organization(User.objects.get(id=user_id))
        organization_id = organization.id if organization else None
    # Marketplace / additional-org onboarding also needs a durable intent.
    if organization_id is not None:
        ensure_demo_seed_intent(organization_id, user_id, dispatch=False)
    # For one release the second argument is a None placeholder. A worker
    # still on the previous release takes (user_id, generated_password) and
    # would fail on one argument; with None it runs and skips its email. New
    # workers ignore None. Drop it, with _legacy_arg, next release.
    start_activity(
        "run_post_registration_activity",
        args=(user_id, None),
        kwargs={"organization_id": str(organization_id)} if organization_id else {},
        queue="default",
        task_id=f"post-registration-{organization_id or user_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        dispatch_timeout_seconds=2,
    )
