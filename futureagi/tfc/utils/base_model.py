from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.utils import timezone

from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_user,
    get_current_workspace,
    no_workspace_access_bound,
)


def _has_db_field(model, field_name):
    """Check if model has an actual DB field (not just a @property)."""
    try:
        model._meta.get_field(field_name)
        return True
    except FieldDoesNotExist:
        return False


def workspace_scope_q(model, workspace) -> models.Q:
    """Return the workspace visibility Q filter for ``model`` in ``workspace``.

    A default workspace also sees records in other default workspaces of the
    same organization and legacy org-scoped records with ``workspace IS NULL``.
    """
    if getattr(workspace, "is_default", False):
        q = models.Q(workspace=workspace) | models.Q(
            workspace__is_default=True,
            workspace__organization_id=workspace.organization_id,
        )
        if _has_db_field(model, "organization_id"):
            q |= models.Q(
                workspace__isnull=True,
                organization_id=workspace.organization_id,
            )
        return q
    return models.Q(workspace=workspace)


def organization_scope_q(model, organization) -> models.Q:
    """Return the organization visibility Q filter for ``model`` in ``organization``.

    Used by workspace-scoped managers when an organization is bound without a
    workspace (for example, an organization Admin or Owner with no default
    workspace): every workspace of that organization is visible, plus legacy
    rows with ``workspace IS NULL`` that belong to that organization. Uses a
    materialized workspace-id list rather than an outer join or nested subquery
    so ``select_for_update()`` and outer ``__in`` subqueries both keep working
    on PostgreSQL and Django 5.2.
    """
    org_id = getattr(organization, "pk", None)
    if org_id is None:
        org_id = getattr(organization, "id", None)
    if org_id is None:
        return models.Q(pk__isnull=True)
    workspace_field = model._meta.get_field("workspace")
    workspace_model = workspace_field.related_model
    if workspace_model is None:
        return models.Q(pk__isnull=True)
    org_workspace_ids = list(
        workspace_model._base_manager.filter(organization_id=org_id).values_list(
            "pk", flat=True
        )
    )
    q = models.Q(**{f"{workspace_field.attname}__in": org_workspace_ids})
    if _has_db_field(model, "organization_id"):
        q |= models.Q(
            **{
                f"{workspace_field.attname}__isnull": True,
                "organization_id": org_id,
            }
        )
    return q


def tenant_organization_field(model):
    """The lookup a model names in ``tenant_organization_field``, or None.

    A model opts in to organization scoping by its managers by setting the
    class attribute, for example ``tenant_organization_field = "organization"``
    or ``"project__organization"``. Models that do not set it are unchanged.
    """
    field = getattr(model, "tenant_organization_field", None)
    return field if isinstance(field, str) and field else None


def bound_tenant_scope(queryset, model):
    """Narrow an opted-in model's ``queryset`` to the bound organization.

    Applies only while an organization is bound (authentication binds one
    for each request; tasks bind one with ``workspace_context``). Without a
    bound organization, as in management commands, nothing changes.
    """
    field = tenant_organization_field(model)
    if field is None:
        return queryset
    organization = get_current_organization()
    if organization is None:
        return queryset
    return queryset.filter(**{field: organization})


class WorkspaceAutoAssignMixin:
    """
    Mixin to automatically assign workspace from workspace context.
    Use this for models that don't inherit from BaseModel.
    """

    def save(self, *args, **kwargs):
        # Auto-assign workspace if workspace context is set and model has workspace field
        current_workspace = get_current_workspace()
        if (
            current_workspace
            and not getattr(self, "disable_auto_workspace_assignment", False)
            and hasattr(self, "workspace")
            and not self.pk  # Only for new instances
            and (not hasattr(self, "workspace_id") or not self.workspace_id)
        ):  # Only if workspace is not already set
            self.workspace = current_workspace

        super().save(*args, **kwargs)


class BaseModelManager(models.Manager):
    def get_queryset(self):
        queryset = super().get_queryset()

        # Get the model class for field checking
        model = self.model

        # Apply workspace filtering if workspace context is set
        current_workspace = get_current_workspace()
        if current_workspace and _has_db_field(model, "workspace"):
            queryset = queryset.filter(workspace_scope_q(model, current_workspace))
        elif no_workspace_access_bound() and _has_db_field(model, "workspace"):
            # With no workspace bound, a context marked no_workspace_access
            # gets no row of a model with a workspace field. Other contexts
            # (tasks, jobs, management commands) are left unchanged.
            queryset = queryset.none()
        else:
            current_organization = get_current_organization()
            if current_organization is not None and _has_db_field(model, "workspace"):
                queryset = queryset.filter(
                    organization_scope_q(model, current_organization)
                )

        # Opt-in organization scope (``tenant_organization_field``).
        queryset = bound_tenant_scope(queryset, model)

        # Apply soft delete filter
        return queryset.filter(deleted=False)


class AllObjectsManager(models.Manager):
    def get_queryset(self):
        queryset = super().get_queryset()

        # Get the model class for field checking
        model = self.model

        # Apply workspace filtering if workspace context is set
        current_workspace = get_current_workspace()
        if current_workspace and _has_db_field(model, "workspace"):
            queryset = queryset.filter(workspace_scope_q(model, current_workspace))
        elif no_workspace_access_bound() and _has_db_field(model, "workspace"):
            # The same rule as BaseModelManager: no workspace row for a
            # context marked no_workspace_access.
            queryset = queryset.none()
        else:
            current_organization = get_current_organization()
            if current_organization is not None and _has_db_field(model, "workspace"):
                queryset = queryset.filter(
                    organization_scope_q(model, current_organization)
                )

        # Opt-in organization scope (``tenant_organization_field``).
        queryset = bound_tenant_scope(queryset, model)

        # Note: No soft delete filter for all_objects
        return queryset


class NoWorkspaceFilterManager(models.Manager):
    def get_queryset(self):
        queryset = super().get_queryset()
        return queryset.filter(deleted=False)


class BaseModel(models.Model):
    """
    Inherit this class when you define a model.
    So no need to specify primary key, added_on, updated_on and deleted in any model class.
    """

    # Always add current timestamp when created.
    created_at = models.DateTimeField(auto_now_add=True)

    # Always update current timestamp when model is updated.
    updated_at = models.DateTimeField(auto_now=True)

    # Flag to mark the model deleted.
    deleted = models.BooleanField(default=False, db_index=True)

    deleted_at = models.DateTimeField(null=True, blank=True)

    objects = BaseModelManager()
    all_objects = AllObjectsManager()
    no_workspace_objects = NoWorkspaceFilterManager()

    class Meta:
        abstract = True  # Django will not create the table if true for this base class.

        # Default order latest first.
        ordering = ("-created_at",)

    def save(self, *args, **kwargs):
        # Auto-assign workspace if workspace context is set and model has workspace field
        current_workspace = get_current_workspace()
        if (
            current_workspace
            and not getattr(self, "disable_auto_workspace_assignment", False)
            and hasattr(self, "workspace")
            and not self.pk  # Only for new instances
            and (not hasattr(self, "workspace_id") or not self.workspace_id)
        ):  # Only if workspace is not already set
            # Additional safety check - ensure the workspace belongs to the same organization
            if hasattr(self, "organization") and self.organization:
                if current_workspace.organization != self.organization:
                    # Log warning but don't fail
                    import logging

                    logger = logging.getLogger(__name__)
                    logger.warning(
                        f"Workspace {current_workspace.id} does not belong to "
                        f"organization {self.organization.id}. Skipping auto-assignment."
                    )
                else:
                    self.workspace = current_workspace
            else:
                # No organization set yet, assign workspace
                self.workspace = current_workspace

        # Auto-assign organization if organization context is set and model has organization field
        current_organization = get_current_organization()
        if (
            current_organization
            and not getattr(self, "disable_auto_organization_assignment", False)
            and hasattr(self, "organization")
            and not self.pk  # Only for new instances
            and (not hasattr(self, "organization_id") or not self.organization_id)
        ):  # Only if organization is not already set
            self.organization = current_organization

        super().save(*args, **kwargs)

    def delete(self, using=None, keep_parents=False):
        self.deleted = True
        self.deleted_at = timezone.now()
        had_opt_out = "disable_auto_workspace_assignment" in self.__dict__
        prev_opt_out = self.__dict__.get("disable_auto_workspace_assignment")
        if hasattr(self, "workspace_id") and not self.workspace_id:
            self.disable_auto_workspace_assignment = True
        try:
            self.save()
        finally:
            if had_opt_out:
                self.disable_auto_workspace_assignment = bool(prev_opt_out)
            else:
                self.__dict__.pop("disable_auto_workspace_assignment", None)

    @classmethod
    def get_current_context(cls):
        """Get the current workspace and organization context from ContextVars"""
        context = {
            "workspace": get_current_workspace(),
            "organization": get_current_organization(),
            "user": get_current_user(),
        }
        return context

    @classmethod
    def log_context(cls):
        """Log the current context for debugging"""
        context = cls.get_current_context()
        import logging

        logger = logging.getLogger(__name__)
        logger.info(f"Current context for {cls.__name__}: {context}")
        return context

    @classmethod
    def create_with_context(cls, **kwargs):
        """Create an instance with automatic workspace and organization assignment"""
        # Auto-assign workspace if workspace context is set and model has workspace field
        current_workspace = get_current_workspace()
        if (
            current_workspace
            and hasattr(cls, "workspace")
            and "workspace" not in kwargs
            and not kwargs.get("workspace_id")
        ):
            kwargs["workspace"] = current_workspace

        # Auto-assign organization if organization context is set and model has organization field
        current_organization = get_current_organization()
        if (
            current_organization
            and hasattr(cls, "organization")
            and "organization" not in kwargs
            and not kwargs.get("organization_id")
        ):
            kwargs["organization"] = current_organization

        return cls.objects.create(**kwargs)

    @classmethod
    def get_or_create_with_context(cls, defaults=None, **kwargs):
        """Get or create an instance with automatic workspace and organization assignment"""
        if defaults is None:
            defaults = {}

        # Auto-assign workspace if workspace context is set and model has workspace field
        current_workspace = get_current_workspace()
        if (
            current_workspace
            and hasattr(cls, "workspace")
            and "workspace" not in kwargs
            and "workspace" not in defaults
            and not kwargs.get("workspace_id")
        ):
            defaults["workspace"] = current_workspace

        # Auto-assign organization if organization context is set and model has organization field
        current_organization = get_current_organization()
        if (
            current_organization
            and hasattr(cls, "organization")
            and "organization" not in kwargs
            and "organization" not in defaults
            and not kwargs.get("organization_id")
        ):
            defaults["organization"] = current_organization

        return cls.objects.get_or_create(defaults=defaults, **kwargs)

    def ensure_workspace_and_organization(self):
        """Ensure workspace and organization are set on this instance"""
        # Auto-assign workspace if workspace context is set and model has workspace field
        current_workspace = get_current_workspace()
        if (
            current_workspace
            and not getattr(self, "disable_auto_workspace_assignment", False)
            and hasattr(self, "workspace")
            and not self.workspace_id
        ):
            self.workspace = current_workspace

        # Auto-assign organization if organization context is set and model has organization field
        current_organization = get_current_organization()
        if (
            current_organization
            and not getattr(self, "disable_auto_organization_assignment", False)
            and hasattr(self, "organization")
            and not self.organization_id
        ):
            self.organization = current_organization

        # Save if any changes were made
        if self.pk and (hasattr(self, "_state") and not self._state.adding):
            self.save(update_fields=["workspace", "organization"])


class Deprecated:
    """
    A wrapper class to mark any Django model field as deprecated.

    Usage:
        class MyModel(models.Model):
            # Basic usage
            old_field = Deprecated(models.CharField(max_length=100))

            # With custom message
            legacy_field = Deprecated(
                models.IntegerField(),
                message="Use new_field instead. Will be removed in v2.0"
            )

            # With custom warning category
            ancient_field = Deprecated(
                models.TextField(),
                category=PendingDeprecationWarning
            )
    """

    def __init__(self, field, new_field="", message=None, category=DeprecationWarning):
        import warnings

        """
        Initialize a deprecated field wrapper.

        Args:
            field: The Django model field to wrap
            message: Custom deprecation message (optional)
            category: Warning category to use (default: DeprecationWarning)
        """
        self.field = field
        self.message = message or (
            f"{field.__class__.__name__} is deprecated and will be removed in a future version. Use {new_field}"
        )
        self.category = category

        warnings.warn(self.message, self.category, stacklevel=3)

    def __set_name__(self, owner, name):
        """Called when the field is assigned to a class attribute."""
        self.field.set_attributes_from_name(name)

    def contribute_to_class(self, cls, name):
        """
        Hook into Django's model metaclass to properly register the field.
        This method is called by Django when building the model class.
        """
        self.field.contribute_to_class(cls, name)

    def __getattr__(self, name):
        """
        Proxy all attribute access to the wrapped field.
        This ensures the deprecated field behaves exactly like the original.
        """
        return getattr(self.field, name)
