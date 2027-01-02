import math

from django.db import IntegrityError, models, transaction
from django.http import Http404
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated

from accounts.permissions import RefusesSupportSession
from common.utils.page_limits import clamp_page_size
from model_hub.models.prompt_base_template import (
    DEFAULT_SAMPLE_PROMPT_TEMPLATES,
    PromptBaseTemplate,
)
from model_hub.serializers.prompt_base_template import (
    PromptBaseTemplateCategoriesResponseSerializer,
    PromptBaseTemplateListResponseSerializer,
    PromptBaseTemplateSerializer,
)
from tfc.permissions.rbac import IsNotViewer
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import (
    BaseModelViewSetMixin,
    no_workspace_q,
    reads_no_workspace_rows,
)
from tfc.utils.general_methods import GeneralMethods

_SEEDED_CATEGORIES = frozenset(
    spec["category"] for spec in DEFAULT_SAMPLE_PROMPT_TEMPLATES
)


def distinct_category_names(categories):
    """One spelling per category, whatever the case, sorted; blanks left out.

    The spelling of a starter template wins, then one that is not all in lower
    or all in upper case.
    """
    chosen: dict[str, tuple[bool, bool, bool, str]] = {}
    for raw in categories:
        name = (raw or "").strip()
        if not name:
            continue
        rank = (name not in _SEEDED_CATEGORIES, name.islower(), name.isupper(), name)
        key = name.casefold()
        if key not in chosen or rank < chosen[key]:
            chosen[key] = rank
    return sorted((rank[-1] for rank in chosen.values()), key=str.casefold)


class PromptBaseTemplateViewSet(BaseModelViewSetMixin, viewsets.ModelViewSet):
    """
    ViewSet for managing PromptBaseTemplate operations.
    Provides CRUD operations with organization-level isolation.
    """

    serializer_class = PromptBaseTemplateSerializer
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.request.method not in SAFE_METHODS:
            permissions.extend([IsNotViewer(), RefusesSupportSession()])
        return permissions

    def _duplicate_name_response(self):
        return self._gm.bad_request(
            "A prompt base template with this name already exists in your organization."
        )

    def _organization(self):
        return (
            getattr(self.request, "organization", None)
            or self.request.user.organization
        )

    def _workspace_filter(self, field_name="workspace"):
        workspace = getattr(self.request, "workspace", None)
        if workspace is None:
            # Every workspace for an organization Admin or Owner, else none.
            return no_workspace_q(self.request)
        if getattr(workspace, "is_default", False):
            organization = getattr(workspace, "organization", None)
            query = models.Q(**{field_name: workspace})
            if organization is not None:
                query |= models.Q(
                    **{
                        f"{field_name}__is_default": True,
                        f"{field_name}__organization": organization,
                    }
                )
            query |= models.Q(**{f"{field_name}__isnull": True})
            return query
        return models.Q(**{field_name: workspace})

    def get_queryset(self):
        if reads_no_workspace_rows(self.request):
            # No workspace for a caller below organization Admin: no rows,
            # as the viewset mixin answers.
            return PromptBaseTemplate.no_workspace_objects.none()
        organization = self._organization()
        custom_scope = models.Q(organization=organization) & self._workspace_filter()
        sample_scope = models.Q(
            is_sample=True,
            organization__isnull=True,
            workspace__isnull=True,
        )
        return PromptBaseTemplate.no_workspace_objects.filter(
            custom_scope | sample_scope,
            deleted=False,
        ).select_related("organization", "created_by", "workspace", "prompt_version")

    def create(self, request, *args, **kwargs):
        """Create a new prompt base template"""
        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            try:
                with transaction.atomic():
                    self.perform_create(serializer)
            except IntegrityError as e:
                if "unique_prompt_base_template_name_organization_workspace" in str(e):
                    return self._duplicate_name_response()
                raise
            return self._gm.create_response(serializer.data)

        except Exception as e:
            if "unique_prompt_base_template_name_organization_workspace" in str(e):
                return self._duplicate_name_response()
            return self._gm.bad_request(
                f"Failed to create prompt base template: {str(e)}"
            )

    def perform_create(self, serializer):
        """Automatically set the organization when creating a prompt base template"""
        serializer.save(
            organization=getattr(self.request, "organization", None)
            or self.request.user.organization,
            created_by=self.request.user,
            workspace=getattr(self.request, "workspace", None),
            is_sample=False,
        )

    @validated_request(responses={200: PromptBaseTemplateListResponseSerializer})
    def list(self, request, *args, **kwargs):
        """List all prompt base templates for the user's organization"""
        try:
            name = request.query_params.get("name")
            category = request.query_params.get("category")
            page_size = clamp_page_size(
                int(request.query_params.get("page_size", 10)), default=10
            )
            page_number = max(0, int(request.query_params.get("page_number", 0)))
            start = page_number * page_size
            end = start + page_size
            sort_by = request.query_params.get("sort_by", "created_at")
            sort_direction = request.query_params.get("sort_order", "desc")

            base_templates = self.get_queryset()
            if category:
                base_templates = base_templates.filter(category__iexact=category)

            if name:
                base_templates = base_templates.filter(name__icontains=name)

            # Get total count before pagination
            total_count = base_templates.count()
            if sort_by not in {
                "created_at",
                "updated_at",
                "name",
                "category",
                "is_sample",
            }:
                sort_by = "created_at"
            sort_condition = (
                "-" + sort_by if sort_direction.lower() == "desc" else sort_by
            )

            base_templates_paginated = base_templates.order_by(sort_condition)[
                start:end
            ]

            response = PromptBaseTemplateSerializer(
                base_templates_paginated, many=True
            ).data

            total_pages = math.ceil(total_count / page_size)
            return self._gm.success_response(
                {
                    "data": response,
                    "total_count": total_count,
                    "total_pages": total_pages,
                }
            )
        except Exception as e:
            return self._gm.internal_server_error_response(
                f"Failed to list prompt base templates: {str(e)}"
            )

    def retrieve(self, request, *args, **kwargs):
        """Retrieve a specific prompt base template"""
        try:
            instance = self.get_object()
            serializer = self.get_serializer(instance)
            return self._gm.success_response(serializer.data)
        except Http404:
            return self._gm.not_found("Prompt base template not found")
        except Exception as e:
            return self._gm.bad_request(f"Prompt base template not found: {str(e)}")

    def update(self, request, *args, **kwargs):
        """Update a prompt base template"""
        try:
            partial = kwargs.pop("partial", False)
            instance = self.get_object()
            if instance.is_sample:
                return self._gm.bad_request(
                    "Sample prompt base templates cannot be modified"
                )
            serializer = self.get_serializer(
                instance, data=request.data, partial=partial
            )
            serializer.is_valid(raise_exception=True)
            try:
                with transaction.atomic():
                    self.perform_update(serializer)
            except IntegrityError as e:
                if "unique_prompt_base_template_name_organization_workspace" in str(e):
                    return self._duplicate_name_response()
                raise
            return self._gm.success_response(serializer.data)
        except Http404:
            return self._gm.not_found("Prompt base template not found")
        except Exception as e:
            if "unique_prompt_base_template_name_organization_workspace" in str(e):
                return self._duplicate_name_response()
            return self._gm.bad_request(
                f"Failed to update prompt base template: {str(e)}"
            )

    def perform_update(self, serializer):
        """Ensure organization is maintained when updating a prompt base template"""
        serializer.save(
            organization=getattr(self.request, "organization", None)
            or self.request.user.organization,
            workspace=getattr(self.request, "workspace", None),
            is_sample=False,
        )

    def partial_update(self, request, *args, **kwargs):
        """Partially update a prompt base template"""
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        """Delete a prompt base template (soft delete)"""
        try:
            instance = self.get_object()
            if instance.is_sample:
                return self._gm.bad_request(
                    "Sample prompt base templates cannot be deleted"
                )
            self.perform_destroy(instance)
            return self._gm.success_response(
                "Prompt base template deleted successfully"
            )
        except Http404:
            return self._gm.not_found("Prompt base template not found")
        except Exception as e:
            return self._gm.bad_request(
                f"Failed to delete prompt base template: {str(e)}"
            )

    def perform_destroy(self, instance):
        """Override destroy to implement soft delete"""
        instance.deleted = True
        instance.deleted_at = timezone.now()
        instance.save(update_fields=["deleted", "deleted_at", "updated_at"])

    @validated_request(responses={200: PromptBaseTemplateCategoriesResponseSerializer})
    @action(detail=False, methods=["get"], url_path="get-all-categories")
    def get_all_categories(self, request):
        """Get all categories for the user's organization"""
        try:
            categories = (
                self.get_queryset()
                .order_by()
                .values_list("category", flat=True)
                .distinct()
            )

            return self._gm.success_response(distinct_category_names(categories))
        except Exception as e:
            return self._gm.bad_request(f"Failed to get all categories: {str(e)}")
