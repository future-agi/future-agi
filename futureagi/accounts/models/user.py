import copy
import datetime
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from typing import Any

from django.contrib.auth.models import (
    AbstractBaseUser,
    BaseUserManager,
    PermissionsMixin,
)
from django.db import models, router, transaction
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts import api_secrets
from accounts.key_scopes import KEY_SCOPE_CHOICES, SCOPE_FULL, SCOPE_HELP_TEXT
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from accounts.services.org_api_key_secret import (
    SealedSecretKeyField,
    has_api_secret_pepper,
    hash_org_api_secret,
    sync_secret_key_hash_and_hint,
)
from tfc.constants.roles import OrganizationRoles, RoleMapping
from tfc.middleware.workspace_context import _membership_request, membership_memo
from tfc.utils.base_model import (
    AllObjectsManager,
    BaseModel,
    BaseModelManager,
    NoWorkspaceFilterManager,
)
from tfc.utils.email_fields import AccountEmailField
from tracer.services.derived_metrics.pg_response_hooks import (
    PgResponseManagerMixin,
    pg_response_save,
)


class CustomUserManager(PgResponseManagerMixin, BaseUserManager):
    @classmethod
    def normalize_email(cls, email):
        """Normalize the email domain with IDNA and refuse ASCII-folding domains."""
        email = email or ""
        try:
            email_name, domain_part = email.strip().rsplit("@", 1)
        except ValueError:
            return email
        if domain_part.isascii():
            return f"{email_name}@{domain_part.lower()}"
        try:
            ascii_domain = domain_part.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise ValueError("Invalid internationalized email domain") from exc
        if "xn--" not in ascii_domain:
            raise ValueError("Email domain contains disallowed folding characters")
        return f"{email_name}@{ascii_domain}"

    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("The Email field must be set")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")

        return self.create_user(email, password, **extra_fields)


# ``User.deactivation_source`` for an account turned off through staff tooling:
# unticking "active" in the Django admin records it (CustomUserAdmin).
# Invocation-scoped memo for active membership lookups during a single
# authorization check. Remains ``None`` outside ``scoped_membership_read_memo()``
# so only the authenticated request can still supply a cached membership.
_MEMBERSHIP_READ_MEMO: ContextVar[dict[tuple[str, Any, Any], Any] | None] = ContextVar(
    "_membership_read_memo", default=None
)


@contextmanager
def scoped_membership_read_memo():
    """Deduplicate identical active-membership reads within one check step."""
    token = _MEMBERSHIP_READ_MEMO.set({})
    try:
        yield
    finally:
        _MEMBERSHIP_READ_MEMO.reset(token)


@contextmanager
def uncached_membership_reads():
    """Ensure live database membership reads inside an outer memo scope."""
    request_token = _membership_request.set(None)
    token = _MEMBERSHIP_READ_MEMO.set(None)
    try:
        yield
    finally:
        _membership_request.reset(request_token)
        _MEMBERSHIP_READ_MEMO.reset(token)


DEACTIVATION_SOURCE_STAFF = "staff"

# When ``User.activated_at`` was added. An accepted invite that does not record
# who accepted it (``OrganizationInvite.accepted_by``) is matched by address
# only, and it outlives a deleted account with that address, so it counts as
# history only for an account created before this. A refresh token, an
# organization without an inviter and an invite this account accepted belong
# to the row itself, so they count for any account.
ACTIVATED_AT_INTRODUCED = datetime.datetime(2026, 12, 2, tzinfo=datetime.UTC)


class User(AbstractBaseUser, PermissionsMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    email = AccountEmailField(unique=True)
    name = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)
    # When the account was first active. Set by save() and never cleared, so an
    # inactive account with this set was deactivated. One without it is an
    # invitee or signup that has not been activated yet, or an account last
    # active before this field existed; ``ever_activated`` tells them apart.
    activated_at = models.DateTimeField(null=True, blank=True, editable=False)
    # Who turned the whole account off: the organization's id, or
    # DEACTIVATION_SOURCE_STAFF. Null for an account turned off any other way
    # (or never turned off). Only that organization may turn it back on, and
    # save() clears it once the account is active again. With
    # ACCOUNT_REACTIVATE_UNSOURCED on, an account with none may be turned back
    # on by the organization holding its only membership; never a staff one.
    deactivation_source = models.CharField(
        max_length=64, null=True, blank=True, editable=False
    )
    is_staff = models.BooleanField(default=False)
    # Removing the inviter keeps the accounts they invited; only the link goes.
    invited_by = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, default=None
    )

    organization_role = models.CharField(
        max_length=20,
        choices=OrganizationRoles.choices,
        default=OrganizationRoles.OWNER,
        null=True,
        blank=True,
    )

    # The legacy primary organization. Removing it leaves the account, which
    # may belong to other organizations through OrganizationMembership.
    organization = models.ForeignKey(
        Organization,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="members",
    )

    # Additional organizations where they are invited members
    invited_organizations = models.ManyToManyField(
        Organization,
        through="OrganizationMembership",
        through_fields=("user", "organization"),
        related_name="invited_members",
        blank=True,
    )

    objects = CustomUserManager()

    config = models.JSONField(default=dict, blank=True)

    # Onboarding fields
    role = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="User's job role (e.g., Data Scientist, ML Engineer, or custom role)",
    )
    goals = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="List of user's goals for using the platform",
    )

    # IANA timezone name (e.g. "America/Los_Angeles"). Captured from the
    # browser via ``Intl.DateTimeFormat().resolvedOptions().timeZone`` on
    # login and refreshed on each session. Used to fire the annotation
    # daily digest at the user's local morning (9am by default) instead of
    # waking everyone up at 9am UTC.
    last_timezone = models.CharField(
        max_length=64,
        default="UTC",
        blank=True,
        help_text="Last known IANA timezone (from browser Intl API)",
    )

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = [
        "name"
    ]  # For the createsuperuser management command. You can add fields here, but remember, they will be prompted for when creating a superuser. Email is not included here because it's already the USERNAME_FIELD.

    def __str__(self):
        return self.email

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "config" in field_names:
            instance._loaded_config = copy.deepcopy(instance.config)
        return instance

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or "config" in fields:
            self._loaded_config = copy.deepcopy(self.config)

    @pg_response_save
    def save(self, *args, **kwargs):
        force_insert = kwargs.get("force_insert", args[0] if len(args) > 0 else False)
        force_update = kwargs.get("force_update", args[1] if len(args) > 1 else False)
        using = kwargs.get("using", args[2] if len(args) > 2 else None)
        update_fields = kwargs.get("update_fields", args[3] if len(args) > 3 else None)
        if update_fields is not None:
            # Materialize single-use iterables before membership checks so
            # downstream save logic and super().save() see every field.
            update_fields = frozenset(update_fields)
            if len(args) > 3:
                args = (*args[:3], update_fields, *args[4:])
            else:
                kwargs["update_fields"] = update_fields
        deferred = self.get_deferred_fields()
        # Whole-row saves on an existing account must not overwrite concurrent
        # User.config updates (for example from manage.py changepassword) when
        # the caller has not modified config on this instance.
        if (
            update_fields is None
            and not self._state.adding
            and not force_insert
            and (
                "config" in deferred
                or (
                    hasattr(self, "_loaded_config")
                    and self.config == self._loaded_config
                )
            )
        ):
            update_fields = frozenset(
                f.name
                for f in self._meta.concrete_fields
                if not f.primary_key and f.name != "config" and f.name not in deferred
            )
            if len(args) > 3:
                args = (*args[:3], update_fields, *args[4:])
            else:
                kwargs["update_fields"] = update_fields

        # Invalidate the account-level inviter fallback when an existing
        # account's home organization changes without explicitly setting a new
        # inviter, so the prior organization's inviter is not attributed to the
        # new home organization.
        if (
            not self._state.adding
            and not force_insert
            and self.pk is not None
            and "organization" not in deferred
            and (
                update_fields is None
                or "organization" in update_fields
                or "organization_id" in update_fields
            )
        ):
            previous = (
                type(self)
                .objects.using(self._state.db)
                .filter(pk=self.pk)
                .values_list("organization_id", "invited_by_id")
                .first()
            )
            if (
                previous is not None
                and previous[0] is not None
                and previous[0] != self.organization_id
                and self.invited_by_id == previous[1]
                and self.invited_by_id is not None
            ):
                self.invited_by_id = None
                if update_fields is not None:
                    update_fields = frozenset((*update_fields, "invited_by"))
                    if len(args) > 3:
                        args = (*args[:3], update_fields, *args[4:])
                    else:
                        kwargs["update_fields"] = update_fields

        if self.is_active:
            # Stamp the first activation, and forget who turned the account off
            # once it is active again. A partial save does this only when it
            # writes ``is_active``, and then writes these fields too.
            changes: dict[str, datetime.datetime | None] = {}
            if self.activated_at is None:
                changes["activated_at"] = timezone.now()
            if self.deactivation_source is not None:
                changes["deactivation_source"] = None
            if changes:
                if update_fields is None:
                    for name, value in changes.items():
                        setattr(self, name, value)
                else:
                    # Django accepts any iterable, including a single-use
                    # generator.
                    update_fields = frozenset(update_fields)
                    if "is_active" in update_fields:
                        for name, value in changes.items():
                            setattr(self, name, value)
                        update_fields |= frozenset(changes)
                    if "update_fields" in kwargs:
                        kwargs["update_fields"] = update_fields
                    else:
                        args = (*args[:3], update_fields, *args[4:])

        using = using or router.db_for_write(type(self), instance=self)
        check_password_change = not (
            force_insert
            or (self._state.adding and not force_update and update_fields is None)
            or (update_fields is not None and "password" not in update_fields)
            or (
                update_fields is None
                and using == self._state.db
                and "password" in deferred
            )
        )
        if check_password_change:
            # Admin forms, invitations and recovery commands all save the account.
            # Compare the persisted hash under the same lock used to issue links:
            # an ordinary full save must not retire the user's outstanding link.
            with transaction.atomic(using=using):
                previous_password = (
                    type(self)
                    ._base_manager.using(using)
                    .select_for_update(no_key=True)
                    .filter(pk=self.pk)
                    .values_list("password", flat=True)
                    .first()
                )
                result = super().save(*args, **kwargs)
                if previous_password is not None and previous_password != self.password:
                    from accounts.services.token_service import (
                        retire_password_reset_links,
                    )

                    retire_password_reset_links(self, using=using)
        else:
            result = super().save(*args, **kwargs)
        if "config" not in self.get_deferred_fields() and (
            update_fields is None or "config" in update_fields
        ):
            self._loaded_config = copy.deepcopy(self.config)
        return result

    @property
    def ever_activated(self):
        """Whether the account has been active at some point.

        ``activated_at`` records that. An account last active before that field
        existed may have none, so its history stands in: a refresh token (it
        signed in), an organization without an inviter (a signup that was
        activated; a signup still waiting for its activation has no
        organization yet), or an accepted invite.

        Every accept records the accepting account in ``accepted_by``, and only
        an active account accepts, so an invite this account accepted counts
        for any account, at any address. An invite that another account
        accepted never counts, even at this account's address: that address
        may have been reused. An accepted invite without ``accepted_by`` was
        accepted before that field existed (or by an account since deleted).
        It names only an address, so it counts only for accounts created
        before ACTIVATED_AT_INTRODUCED; a later account is stamped when it is
        first active, and every invite it accepts records it.

        Such an older invite cannot tell an account created before
        ACTIVATED_AT_INTRODUCED and last active then from one that never was
        active, at an address a since-deleted account accepted an invite with
        before ``accepted_by`` existed. Both count as once active, so a
        deactivated account is never taken for an invitee; the cost is that
        the other one's invite link is refused too.
        ``ever_activated_q`` is the same check as a filter.
        """
        if (
            self.activated_at is not None
            or self.deactivation_source is not None
            or self.last_login is not None
        ):
            return True
        if self.invited_by_id is None and self.organization_id is not None:
            return True
        from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        if AuthToken._base_manager.filter(
            models.Q(auth_type=AuthTokenType.REFRESH.value)
            | models.Q(
                auth_type=AuthTokenType.ACCESS.value,
                auth_origin=AuthTokenOrigin.SAML.value,
            ),
            user_id=self.pk,
        ).exists():
            return True
        accepted_invites = OrganizationInvite._base_manager.filter(
            status=InviteStatus.ACCEPTED
        )
        if accepted_invites.filter(accepted_by_id=self.pk).exists():
            return True
        if self.created_at is None or self.created_at >= ACTIVATED_AT_INTRODUCED:
            return False
        return accepted_invites.filter(
            target_email__iexact=self.email,
            accepted_by__isnull=True,
            created_at__gte=self.created_at,
        ).exists()

    @classmethod
    def ever_activated_q(cls):
        """``ever_activated`` as a filter on User rows."""
        from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        sign_in_tokens = AuthToken._base_manager.filter(
            models.Q(auth_type=AuthTokenType.REFRESH.value)
            | models.Q(
                auth_type=AuthTokenType.ACCESS.value,
                auth_origin=AuthTokenOrigin.SAML.value,
            ),
            user_id=models.OuterRef("pk"),
        )
        accepted_invites = OrganizationInvite._base_manager.filter(
            status=InviteStatus.ACCEPTED
        )
        own_accepted_invites = accepted_invites.filter(
            accepted_by_id=models.OuterRef("pk")
        ).values("pk")
        unrecorded_accepted_invites = accepted_invites.filter(
            target_email__iexact=models.OuterRef("email"),
            accepted_by__isnull=True,
            created_at__gte=models.OuterRef("created_at"),
        ).values("pk")
        return (
            models.Q(activated_at__isnull=False)
            | models.Q(deactivation_source__isnull=False)
            | models.Q(last_login__isnull=False)
            | models.Q(invited_by__isnull=True, organization__isnull=False)
            | models.Q(models.Exists(sign_in_tokens))
            | models.Q(models.Exists(own_accepted_invites))
            | (
                models.Q(created_at__isnull=False)
                & models.Q(created_at__lt=ACTIVATED_AT_INTRODUCED)
                & models.Q(models.Exists(unrecorded_accepted_invites))
            )
        )

    @property
    def is_deactivated(self):
        """Inactive after having been active: turned off, not awaiting a first
        activation. Invite and activation links never turn it back on."""
        return not self.is_active and self.ever_activated

    def lock_row(self):
        """Lock this account's row until the surrounding transaction ends.

        A path that changes the account and its memberships together takes
        the account row first and the membership rows after it, so two such
        paths never wait on each other.
        """
        type(self).objects.select_for_update(no_key=True).filter(pk=self.pk).first()

    def deactivate_account(self, source):
        """Turn the whole account off on behalf of ``source``: an organization
        id, or DEACTIVATION_SOURCE_STAFF.

        Only an active account takes the source. One that is already off keeps
        the source it has, so a later caller cannot claim it and turn it back
        on. Returns whether this call turned the account off.
        """
        from tracer.services.derived_metrics.pg_response_hooks import (
            cooperative_pg_response_writer,
        )

        with transaction.atomic():
            with cooperative_pg_response_writer():
                locked = (
                    type(self)
                    .objects.select_for_update(no_key=True)
                    .filter(pk=self.pk, is_active=True)
                    .first()
                )
                if locked is not None:
                    locked.is_active = False
                    locked.deactivation_source = str(source)
                    update_fields = ["is_active", "deactivation_source"]
                    if locked.activated_at is None:
                        locked.activated_at = timezone.now()
                        update_fields.append("activated_at")
                    locked.save(update_fields=update_fields)
                    locked._disable_api_keys()
        self.refresh_from_db(
            fields=["is_active", "deactivation_source", "activated_at"]
        )
        return locked is not None

    def _disable_api_keys(self):
        """Turn off the keys this user holds or minted, in every workspace.

        A reactivated account comes back without them, so a key that leaked
        while it was off stays dead. System keys are not tied to one user and
        are left alone. Collectors drop the keys from their cache on commit.
        """
        from accounts.key_cache import publish_key_revocation

        keys = list(
            OrgApiKey._base_manager.select_for_update()
            .filter(
                models.Q(user=self) | models.Q(minted_by=self),
                enabled=True,
                deleted=False,
            )
            .exclude(type="system")
            .order_by("pk")
            .values_list("pk", "api_key", "secret_key")
        )
        if not keys:
            return
        OrgApiKey._base_manager.filter(pk__in=[pk for pk, _, _ in keys]).update(
            enabled=False
        )
        for _, api_key, secret_key in keys:
            transaction.on_commit(partial(publish_key_revocation, api_key, secret_key))

    def update_config(self, **changes) -> None:
        """Set these top-level ``config`` keys, merged into the stored row in
        one UPDATE, and on this object.

        A request's user object can be older than its row (the auth cache
        hands out the one loaded at sign-in), so saving its whole ``config``
        would put back keys other requests have changed since, such as the
        email opt-outs.
        """
        stored = Coalesce(
            models.F("config"), models.Value({}, output_field=models.JSONField())
        )
        merged = models.Func(
            stored,
            models.Value(changes, output_field=models.JSONField()),
            arg_joiner=" || ",
            template="(%(expressions)s)",
            output_field=models.JSONField(),
        )
        type(self).objects.filter(pk=self.pk).update(config=merged)
        self.config = {**(self.config or {}), **changes}
        self._loaded_config = copy.deepcopy(self.config)

    # --- Multi-org helpers ---

    def get_membership(self, organization):
        """Reuse active membership reads within a check or authenticated request."""
        org_id = getattr(organization, "pk", organization)
        memo = _MEMBERSHIP_READ_MEMO.get()
        key = (
            ("org", self.pk, org_id)
            if memo is not None and self.pk is not None and org_id is not None
            else None
        )
        if memo is not None and key is not None and key in memo:
            return memo[key]
        request_memo = membership_memo(self)
        if request_memo is not None and org_id in request_memo:
            return request_memo[org_id]
        try:
            membership = OrganizationMembership.no_workspace_objects.get(
                user=self, organization=organization, is_active=True
            )
        except OrganizationMembership.DoesNotExist:
            membership = None
        if request_memo is not None:
            request_memo[org_id] = membership
        if key is not None and memo is not None:
            memo[key] = membership
        return membership

    def get_membership_level(self, organization):
        """Get integer RBAC level for a specific org."""
        membership = self.get_membership(organization)
        if membership:
            return membership.level_or_legacy
        # Fallback: legacy FK (only for users with no membership records for this org)
        # This covers truly legacy accounts created before the membership table existed.
        # Users with deactivated memberships should NOT get this fallback.
        if self.organization_id and self.organization_id == organization.id:
            # Only use fallback if user has no membership records at all for this org
            has_any_membership = OrganizationMembership._base_manager.filter(
                user=self, organization=organization
            ).exists()
            if not has_any_membership:
                from tfc.constants.levels import Level

                # Organization scope: a workspace role string here reads as
                # Member at most, never as organization Admin.
                return Level.ORG_STRING_TO_LEVEL.get(
                    self.organization_role, Level.VIEWER
                )
        return None

    # --- Organization access ---

    def can_access_organization(self, organization):
        """Check if user has access to a specific organization.

        Uses OrganizationMembership as source of truth. Routed through the
        memoized get_membership so repeated access checks in one request
        reuse a single query (CORE-BACKEND-1074 / CORE-BACKEND-106X).
        """
        return self.get_membership(organization) is not None

    def get_organization_role(self, organization=None):
        """Get user's role in the given organization.

        Use the active target membership's effective level, or its role text
        when no level is set. The primary organization role is a fallback only
        when there is no membership record for that organization.
        """
        target_org = organization or self.organization
        if not target_org:
            return None

        membership = self.get_membership(target_org)
        if membership:
            if membership.level is not None:
                from tfc.constants.levels import Level

                return Level.LEVEL_TO_ORG_STRING.get(membership.level_or_legacy)
            return membership.role

        # Fallback: legacy field (only for truly legacy accounts)
        # Users with deactivated memberships should NOT get this fallback.
        if self.organization_id and self.organization_id == target_org.id:
            # Only use fallback if user has no membership records at all for this org
            has_any_membership = OrganizationMembership._base_manager.filter(
                user=self, organization=target_org
            ).exists()
            if not has_any_membership:
                return self.organization_role
        return None

    def has_global_workspace_access(self, organization=None):
        """Check if user's role in the given org grants global workspace access."""
        target_org = organization or self.organization
        if not target_org:
            return False

        membership = self.get_membership(target_org)
        if membership and membership.level is not None:
            from tfc.constants.levels import Level

            # level_or_legacy, not the raw level, so the level 8 the old data
            # migration stored on "workspace_admin" rows does not grant access
            # to every workspace.
            return membership.level_or_legacy >= Level.ADMIN

        # Without a numeric level, only an organization-wide role grants access.
        role = membership.role if membership else self.get_organization_role(target_org)
        if not role:
            return False

        from tfc.constants.roles import RolePermissions

        return role in RolePermissions.GLOBAL_ACCESS_ROLES

    def is_workspace_only_user(self, organization=None):
        """Check if user only has workspace-specific access."""
        return not self.has_global_workspace_access(organization)

    # --- Workspace access ---

    def _get_active_workspace_membership(self, workspace):
        """Get the active WorkspaceMembership for ``workspace``, or None.

        Memoizes within an active ``scoped_membership_read_memo()`` block so
        chained workspace access and role checks execute one lookup.
        """
        from accounts.models.workspace import WorkspaceMembership

        memo = _MEMBERSHIP_READ_MEMO.get()
        ws_id = getattr(workspace, "pk", workspace)
        key = (
            ("ws", self.pk, ws_id)
            if memo is not None and self.pk is not None and ws_id is not None
            else None
        )
        if memo is not None and key is not None and key in memo:
            return memo[key]
        try:
            membership = WorkspaceMembership.no_workspace_objects.get(
                user=self, workspace=workspace, is_active=True
            )
        except WorkspaceMembership.DoesNotExist:
            membership = None
        if key is not None and memo is not None:
            memo[key] = membership
        return membership

    def can_access_workspace(self, workspace):
        """Check if user can access a specific workspace."""
        from accounts.models.workspace import WorkspaceMembership

        org = workspace.organization

        if not self.can_access_organization(org):
            return False

        if self.has_global_workspace_access(org):
            return True

        if _MEMBERSHIP_READ_MEMO.get() is not None:
            try:
                return self._get_active_workspace_membership(workspace) is not None
            except WorkspaceMembership.MultipleObjectsReturned:
                return True

        # Use no_workspace_objects to avoid workspace-scoped filtering,
        # which would prevent cross-workspace access checks.
        return WorkspaceMembership.no_workspace_objects.filter(
            user=self, workspace=workspace, is_active=True
        ).exists()

    def get_workspace_role(self, workspace):
        """Get user's role for a specific workspace."""
        org = workspace.organization
        org_role = self.get_organization_role(org)

        if org_role and self.has_global_workspace_access(org):
            return RoleMapping.get_workspace_role(org_role)

        # Check specific workspace membership (use no_workspace_objects to
        # avoid workspace-scoped filtering during cross-workspace checks)
        try:
            membership = self._get_active_workspace_membership(workspace)
            if membership is None:
                return None
            # Prefer level-based role (new RBAC) over legacy role string
            if membership.level is not None:
                from tfc.constants.levels import Level

                _level_to_role = {
                    Level.WORKSPACE_ADMIN: OrganizationRoles.WORKSPACE_ADMIN,
                    Level.WORKSPACE_MEMBER: OrganizationRoles.WORKSPACE_MEMBER,
                    Level.WORKSPACE_OPERATOR: OrganizationRoles.WORKSPACE_OPERATOR,
                    Level.WORKSPACE_VIEWER: OrganizationRoles.WORKSPACE_VIEWER,
                }
                return _level_to_role.get(membership.level, membership.role)
            # Coerce the raw role string to an OrganizationRoles enum member
            # so callers always get a consistent type (enum, not str).
            try:
                return OrganizationRoles(membership.role)
            except ValueError:
                return membership.role
        except Exception:
            return None

    def can_write_to_workspace(self, workspace):
        """Check if user can write to a specific workspace."""
        if not self.can_access_workspace(workspace):
            return False

        role = self.get_workspace_role(workspace)
        if not role:
            return False

        from tfc.constants.roles import RolePermissions

        return role in RolePermissions.WRITE_ACCESS_ROLES

    def can_read_from_workspace(self, workspace):
        """Check if user can read from a specific workspace."""
        if not self.can_access_workspace(workspace):
            return False

        role = self.get_workspace_role(workspace)
        if not role:
            return False

        from tfc.constants.roles import RolePermissions

        return role in RolePermissions.READ_ACCESS_ROLES

    @property
    def has_2fa_enabled(self):
        """True if user has at least one confirmed 2FA method."""
        try:
            has_totp = self.totp_device.confirmed
        except Exception:
            has_totp = False
        has_passkey = self.webauthn_credentials.exists()
        return has_totp or has_passkey


_ORG_API_KEY_BULK_UPDATE: ContextVar[bool] = ContextVar(
    "_ORG_API_KEY_BULK_UPDATE", default=False
)


class _OrgApiKeyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if "secret_key" in kwargs and not _ORG_API_KEY_BULK_UPDATE.get():
            raw_secret = kwargs["secret_key"]
            if hasattr(raw_secret, "resolve_expression"):
                raise ValueError(
                    "Updating OrgApiKey.secret_key with a SQL expression is not supported."
                )
            if not isinstance(raw_secret, str) or not raw_secret:
                raise ValueError(
                    "Updating OrgApiKey.secret_key requires a non-empty plaintext string."
                )
            if "secret_key_hint" not in kwargs:
                kwargs["secret_key_hint"] = api_secrets.secret_hint(raw_secret)
            if "secret_key_hash" not in kwargs:
                kwargs["secret_key_hash"] = (
                    hash_org_api_secret(raw_secret) if has_api_secret_pepper() else None
                )
        return super().update(**kwargs)

    def bulk_create(self, objs, *args, **kwargs):
        obj_list = list(objs)
        for obj in obj_list:
            if not obj.api_key:
                obj.api_key = obj.generate_api_key()
            if obj.secret_key is None or obj.secret_key == "":
                obj.secret_key = obj.generate_secret_key()
            sync_secret_key_hash_and_hint(obj)
        return super().bulk_create(obj_list, *args, **kwargs)

    def bulk_update(self, objs, fields, *args, **kwargs):
        obj_list = list(objs)
        field_list = list(fields)
        if "secret_key" in field_list:
            for obj in obj_list:
                if obj.secret_key is None or obj.secret_key == "":
                    raise ValueError(
                        "Cannot bulk_update empty or unreadable OrgApiKey.secret_key."
                    )
                sync_secret_key_hash_and_hint(obj)
            if "secret_key_hash" not in field_list:
                field_list.append("secret_key_hash")
            if "secret_key_hint" not in field_list:
                field_list.append("secret_key_hint")
        token = _ORG_API_KEY_BULK_UPDATE.set(True)
        try:
            return super().bulk_update(obj_list, field_list, *args, **kwargs)
        finally:
            _ORG_API_KEY_BULK_UPDATE.reset(token)


class _OrgApiKeyObjectsManager(BaseModelManager):
    _queryset_class = _OrgApiKeyQuerySet


class _OrgApiKeyAllObjectsManager(AllObjectsManager):
    _queryset_class = _OrgApiKeyQuerySet


class _OrgApiKeyNoWorkspaceManager(NoWorkspaceFilterManager):
    _queryset_class = _OrgApiKeyQuerySet


class _OrgApiKeyRawManager(models.Manager):
    _queryset_class = _OrgApiKeyQuerySet


class OrgApiKey(BaseModel):
    disable_auto_workspace_assignment = False

    # django-stubs makes BaseModel's managers ClassVars; overriding them is intended.
    objects = _OrgApiKeyObjectsManager()  # type: ignore[misc]
    all_objects = _OrgApiKeyAllObjectsManager()  # type: ignore[misc]
    no_workspace_objects = _OrgApiKeyNoWorkspaceManager()  # type: ignore[misc]
    raw_objects = _OrgApiKeyRawManager()

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, default="system_org_key")
    api_key = models.CharField(max_length=255, unique=True)
    secret_key = SealedSecretKeyField(max_length=255)
    secret_key_hash = models.CharField(
        max_length=128, null=True, blank=True, editable=False
    )
    secret_key_hint = models.CharField(
        max_length=64, null=True, blank=True, editable=False
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="api_keys"
    )

    type = models.CharField(
        max_length=50,
        default="system",
        choices=[
            ("system", "System"),
            ("user", "User"),
            ("mcp", "MCP"),
            ("ingest", "Ingest"),
            ("coding_agent", "Coding agent"),
            ("platform_emit", "Platform emit"),
            ("rl_trainer", "RL trainer"),
        ],
    )
    enabled = models.BooleanField(default=True)
    scope = models.CharField(
        max_length=32,
        default=SCOPE_FULL,
        null=True,
        blank=True,
        choices=KEY_SCOPE_CHOICES,
        help_text=SCOPE_HELP_TEXT,
    )
    retired_at = models.DateTimeField(null=True, blank=True)
    retired_reason = models.CharField(max_length=32, null=True, blank=True, default="")
    prior_enabled = models.BooleanField(null=True, blank=True)
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Optional expiry timestamp. Null means the key never expires.",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="user_secret_key",
        null=True,
        blank=True,
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="ws_api_keys",
        null=True,
        blank=True,
    )
    # A plain column: ``accounts`` cannot depend on ``simulate``, which depends on it.
    simulation_agent_id = models.UUIDField(null=True, blank=True)
    # The one simulation environment a ``coding_agent`` key may act on; plain for
    # the same reason.
    simulation_environment_id = models.UUIDField(null=True, blank=True)
    # Who made a ``coding_agent`` or ``rl_trainer`` key, which acts as them. Its ``user``
    # stays null, so a build that predates these keys cannot authenticate one as a person.
    minted_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="minted_api_keys",
        null=True,
        blank=True,
    )

    class Meta:
        base_manager_name = "raw_objects"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(type="coding_agent")
                | models.Q(
                    simulation_environment_id__isnull=False,
                    user__isnull=True,
                    minted_by__isnull=False,
                ),
                name="coding_agent_api_key_names_an_environment",
                violation_error_message=(
                    "A coding agent key must name its environment and its minter,"
                    " and no user."
                ),
            ),
            models.CheckConstraint(
                condition=~models.Q(type="rl_trainer")
                | models.Q(user__isnull=True, minted_by__isnull=False),
                name="rl_trainer_api_key_names_its_minter",
                violation_error_message="An RL trainer key must name its minter, and no user.",
            ),
            models.UniqueConstraint(
                fields=["organization", "type"],
                condition=models.Q(type="system", deleted=False),
                name="unique_system_api_key_per_org_not_deleted",
                violation_error_message="Only one system API key is allowed per organization.",
            ),
            # Each agent's sandbox key names that agent, so concurrent first
            # launches of one agent must converge on a single row.
            models.UniqueConstraint(
                fields=["organization", "workspace", "simulation_agent_id"],
                condition=models.Q(type="ingest", deleted=False),
                name="unique_ingest_api_key_per_org_workspace_agent_not_deleted",
                violation_error_message=(
                    "Only one ingest API key is allowed per organization, "
                    "workspace and agent."
                ),
            ),
            # The platform sends a workspace's spans to the collector with that
            # workspace's own key, so concurrent first sends converge on one row.
            models.UniqueConstraint(
                fields=["organization", "workspace"],
                condition=models.Q(type="platform_emit", deleted=False),
                name="unique_platform_emit_api_key_per_org_workspace_not_deleted",
                violation_error_message=(
                    "Only one platform emit API key is allowed per organization "
                    "and workspace."
                ),
            ),
        ]

    def __str__(self):
        if self.organization.display_name:
            return f"{self.organization.display_name} API Key"
        return f"{self.organization.name} API Key"

    @property
    def is_expired(self):
        """True once ``expires_at`` has passed; keys without one never expire."""
        return self.expires_at is not None and self.expires_at <= timezone.now()

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields", args[3] if len(args) > 3 else None)
        if update_fields is not None:
            # Django accepts any iterable, including a single-use generator.
            update_fields = frozenset(update_fields)
        force_update = bool(
            kwargs.get("force_update", args[1] if len(args) > 1 else False)
        )
        is_insert = self._state.adding and not force_update
        deferred = self.get_deferred_fields()

        if not self.api_key and (
            is_insert or update_fields is None or "api_key" in update_fields
        ):
            self.api_key = self.generate_api_key()

        if self.secret_key is None:
            if is_insert:
                self.secret_key = self.generate_secret_key()
            elif update_fields is not None and "secret_key" in update_fields:
                raise ValueError(
                    "Cannot overwrite unreadable OrgApiKey.secret_key with None."
                )
            elif update_fields is None and "secret_key" not in deferred:
                # Preserve existing unreadable ciphertext/hash/hint on metadata saves.
                update_fields = frozenset(
                    field.name
                    for field in self._meta.concrete_fields
                    if not field.primary_key
                    and field.name not in deferred
                    and field.name
                    not in {"secret_key", "secret_key_hash", "secret_key_hint"}
                )
        elif not self.secret_key and is_insert:
            self.secret_key = self.generate_secret_key()

        # Do not compare with a previous timestamp: concurrent full saves can
        # restore an old value, and every persisted expiry must evict snapshots.
        # Respect partial/deferred saves that do not write expires_at at all.
        syncs_secret_meta = (
            update_fields is None and "secret_key" not in deferred
        ) or (update_fields is not None and "secret_key" in update_fields)
        if syncs_secret_meta and self.secret_key is not None:
            sync_secret_key_hash_and_hint(self)
            if update_fields is not None:
                extra_fields = set()
                if "secret_key_hash" not in deferred:
                    extra_fields.add("secret_key_hash")
                if "secret_key_hint" not in deferred:
                    extra_fields.add("secret_key_hint")
                update_fields = update_fields | frozenset(extra_fields)
        if update_fields is not None:
            if len(args) > 3:
                args = (*args[:3], update_fields, *args[4:])
            else:
                kwargs["update_fields"] = update_fields
        writes_expiry = (
            "expires_at" not in self.get_deferred_fields()
            if update_fields is None
            else "expires_at" in update_fields
        )
        super().save(*args, **kwargs)
        if writes_expiry:
            # A detached instance can force-update an existing row while its
            # pre-save _state.adding is True. Invalidate creates too: a caller
            # may already have cached a negative lookup for that credential.
            from accounts.key_cache import publish_key_revocation

            # A partial save may leave generated or edited credentials only in
            # memory. Evict the pair actually stored with the persisted expiry.
            secret_key: str | None
            if update_fields is not None:
                api_key, secret_key = (
                    type(self)
                    .no_workspace_objects.using(self._state.db)
                    .filter(pk=self.pk)
                    .values_list("api_key", "secret_key")
                    .get()
                )
            else:
                api_key, secret_key = self.api_key, self.secret_key
            # Admin saves run in an outer transaction. Publishing before commit
            # lets a collector refill its cache from the old row. Snapshot the
            # credentials now; a later edit of this Python object is irrelevant.
            transaction.on_commit(
                partial(publish_key_revocation, api_key, secret_key),
                using=self._state.db,
            )

    @staticmethod
    def generate_api_key():
        # Implement your logic for generating a unique API key
        return uuid.uuid4().hex

    @staticmethod
    def generate_secret_key():
        # Implement your logic for generating a secret key
        return uuid.uuid4().hex
