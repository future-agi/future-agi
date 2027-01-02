import json
import uuid

from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import (
    NotAuthenticated,
    PermissionDenied,
)
from rest_framework.exceptions import (
    ValidationError as DRFValidationError,
)
from rest_framework.permissions import IsAuthenticated

from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from model_hub.models.prompt_label import (
    LabelTypeChoices,
    PromptLabel,
    PromptLabelEventActorKind,
    PromptLabelHead,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.serializers.contracts import MODEL_HUB_TEXT_ERROR_RESPONSES
from model_hub.serializers.prompt_label import PromptLabelSerializer
from model_hub.serializers.prompt_template import (
    PromptTemplateSerializer,
    prompt_variable_names_answer,
)
from model_hub.services.prompt_actor import NO_PERSON, acting_as, request_actor
from model_hub.services.prompt_label import (
    DeletedTarget,
    ProtectedPromptLabelError,
    StaleLabelRevisionError,
    assign_labels_to_version,
    can_modify_protected_label,
    is_protected_label,
    label_event_actor_kind,
    move_label,
    remove_label,
)
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace_filter,
)
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.base_viewset import BaseModelViewSetMixin, limit_to_readable_workspace
from tfc.utils.general_methods import GeneralMethods

prompt_label_errors = swagger_auto_schema(responses=MODEL_HUB_TEXT_ERROR_RESPONSES)


def _lockable_templates(request, organization):
    """The live templates ``request`` may change, locked when they are read.

    The scope comes from the request itself: its organization, and its workspace by
    the shared rule. A default workspace also covers templates with no workspace, and
    an organization Admin or Owner with no workspace covers the whole organization.
    """
    return PromptTemplate.objects.filter(
        request_workspace_filter(request),
        organization=organization,
        deleted=False,
    ).select_for_update(of=("self",))


def _parse_expected_revision(raw):
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError("expected_revision must be a non-negative integer")
    return raw


def _parse_expected_revisions(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(
            "expected_revisions must be an object mapping label_id to revision"
        )
    parsed: dict[str, int] = {}
    for key, val in raw.items():
        try:
            lid = str(uuid.UUID(str(key)))
        except (ValueError, AttributeError) as exc:
            raise ValueError("Invalid UUID format in expected_revisions") from exc
        parsed[lid] = _parse_expected_revision(val)
    return parsed


def _metadata_sets_protected(data) -> bool:
    if not hasattr(data, "get"):
        return False
    metadata = data.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return False
    return isinstance(metadata, dict) and bool(metadata.get("protected"))


def _exception_detail_to_text(detail) -> str:
    if isinstance(detail, dict):
        messages = []
        for field, field_errors in detail.items():
            if isinstance(field_errors, (list, tuple)):
                messages.extend(f"{field}: {error}" for error in field_errors)
            else:
                messages.append(f"{field}: {field_errors}")
        return "; ".join(messages) or "Invalid request"
    if isinstance(detail, (list, tuple)):
        return "; ".join(str(item) for item in detail)
    return str(detail)


@method_decorator(name="list", decorator=prompt_label_errors)
@method_decorator(name="create", decorator=prompt_label_errors)
@method_decorator(name="retrieve", decorator=prompt_label_errors)
@method_decorator(name="update", decorator=prompt_label_errors)
@method_decorator(name="partial_update", decorator=prompt_label_errors)
@method_decorator(name="destroy", decorator=prompt_label_errors)
@method_decorator(name="remove_label_from_version", decorator=prompt_label_errors)
@method_decorator(name="create_system_labels", decorator=prompt_label_errors)
@method_decorator(name="get_by_name", decorator=prompt_label_errors)
@method_decorator(name="assign_label_by_id", decorator=prompt_label_errors)
@method_decorator(name="set_default", decorator=prompt_label_errors)
@method_decorator(name="template_labels", decorator=prompt_label_errors)
@method_decorator(name="assign_multiple_labels", decorator=prompt_label_errors)
class PromptLabelViewSet(BaseModelViewSetMixin, viewsets.ModelViewSet):
    serializer_class = PromptLabelSerializer
    permission_classes = [IsAuthenticated]
    gm = GeneralMethods()

    def get_queryset(self):
        # Get base queryset with automatic filtering from mixin
        queryset = super().get_queryset()

        # Apply special organization filtering for prompt labels
        org = request_organization(self.request)
        if org is None:
            return PromptLabel.no_workspace_objects.none()
        queryset = PromptLabel.no_workspace_objects.filter(
            Q(organization=org, workspace=self.request.workspace)
            | Q(organization__isnull=True, type=LabelTypeChoices.SYSTEM.value)
        )

        return queryset

    def get_serializer_class(self):
        return self.serializer_class

    def handle_exception(self, exc):
        if isinstance(exc, DRFValidationError):
            return self.gm.bad_request(_exception_detail_to_text(exc.detail))
        if isinstance(exc, NotAuthenticated):
            return self.gm.unauthorized_response()
        if isinstance(exc, PermissionDenied):
            # The refusal of a caller with no workspace seat keeps the common
            # envelope and its code, as on every other route
            # (accounts.no_workspace_access).
            if exc.get_codes() == NO_WORKSPACE_ACCESS_CODE:
                return super().handle_exception(exc)
            return self.gm.forbidden_response(_exception_detail_to_text(exc.detail))
        if isinstance(exc, Http404):
            return self.gm.not_found("Prompt label resource not found")
        return super().handle_exception(exc)

    def _duplicate_template_name_response(self):
        return self.gm.custom_error_response(
            status.HTTP_400_BAD_REQUEST,
            "Multiple prompt templates match this name.",
            code=ApiErrorCode.AMBIGUOUS_NAME.value,
        )

    def create(self, request, *args, **kwargs):
        org = request_organization(request)
        if org is None:
            return self.gm.forbidden_response("Organization context is required.")
        if _metadata_sets_protected(request.data):
            if not can_modify_protected_label(
                request.user, getattr(request, "workspace", None), organization=org
            ):
                return self.gm.forbidden_response(
                    "Protected prompt labels require an organization or workspace admin role to create."
                )
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        org = request_organization(self.request)
        if org is None:
            raise PermissionDenied("Organization context is required.")
        # Create custom label in caller's org
        serializer.save(
            organization=org,
            workspace=getattr(self.request, "workspace", None),
            type=LabelTypeChoices.CUSTOM.value,
        )

    def update(self, request, *args, **kwargs):
        org = request_organization(request)
        if org is None:
            return self.gm.forbidden_response("Organization context is required.")
        # System labels are immutable
        instance: PromptLabel = self.get_object()
        if instance.type == LabelTypeChoices.SYSTEM.value:
            return self.gm.bad_request("System labels cannot be modified")
        if is_protected_label(instance) or _metadata_sets_protected(request.data):
            if not can_modify_protected_label(
                request.user, getattr(request, "workspace", None), organization=org
            ):
                return self.gm.forbidden_response(
                    "Protected prompt labels require an organization or workspace admin role to modify."
                )
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        org = request_organization(self.request)
        if org is None:
            raise PermissionDenied("Organization context is required.")
        serializer.save(
            organization=org,
            workspace=getattr(self.request, "workspace", None),
        )

    def destroy(self, request, *args, **kwargs):
        org = request_organization(request)
        if org is None:
            return self.gm.forbidden_response("Organization context is required.")
        instance: PromptLabel = self.get_object()
        if instance.type == LabelTypeChoices.SYSTEM.value:
            return self.gm.bad_request("System labels cannot be deleted")
        if is_protected_label(instance):
            if not can_modify_protected_label(
                request.user, getattr(request, "workspace", None), organization=org
            ):
                return self.gm.forbidden_response(
                    "Protected prompt labels require an organization or workspace admin role to delete."
                )
        return super().destroy(request, *args, **kwargs)

    @action(detail=False, methods=["post"], url_path="remove")
    @transaction.atomic
    def remove_label_from_version(self, request):
        """Detach label from a prompt version."""
        org = request_organization(request)
        if org is None:
            return self.gm.forbidden_response("Organization context is required.")
        label_id = request.data.get("label_id")
        version_id = request.data.get("version_id")
        if not label_id or not version_id:
            return self.gm.bad_request("'label_id' and 'version_id' are required")

        try:
            label = PromptLabel.no_workspace_objects.get(
                Q(organization=org, workspace=request.workspace)
                | Q(organization__isnull=True, type=LabelTypeChoices.SYSTEM.value),
                id=label_id,
            )
            version = PromptVersion.objects.get(id=version_id)
        except (PromptLabel.DoesNotExist, PromptVersion.DoesNotExist):
            return self.gm.bad_request("Invalid label or version")

        if version.original_template_id is None:
            return self.gm.bad_request(
                "You don't have permission to modify this template"
            )
        # The template is resolved the way assign-label-by-id resolves it, in the
        # request's organization and workspace. Both paths then accept and refuse the
        # same templates. Its row is locked first, as in assign_labels_to_version, so
        # label changes on one template run one at a time and each records only its
        # own events.
        template = (
            _lockable_templates(request, org)
            .filter(id=version.original_template_id)
            .first()
        )
        if template is None:
            return self.gm.bad_request(
                "You don't have permission to modify this template"
            )

        try:
            expected_revision = _parse_expected_revision(
                request.data.get("expected_revision")
            )
        except ValueError as exc:
            return self.gm.bad_request(str(exc))

        actor_kind = label_event_actor_kind(request)
        actor = (
            NO_PERSON
            if actor_kind == PromptLabelEventActorKind.SYSTEM_KEY
            else request_actor(request)
        )
        allow_protected = can_modify_protected_label(
            request.user, getattr(request, "workspace", None), organization=org
        )
        try:
            with acting_as(actor, actor_kind=actor_kind):
                changes = remove_label(
                    version,
                    label,
                    expected_revision=expected_revision,
                    allow_protected=allow_protected,
                )
        except StaleLabelRevisionError as exc:
            return self.gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                str(exc),
                code=ApiErrorCode.CONFLICT.value,
            )
        except ProtectedPromptLabelError as exc:
            return self.gm.forbidden_response(str(exc))
        revision = (
            changes[0].revision
            if changes
            else (
                PromptLabelHead.objects.filter(template=template, label=label)
                .values_list("revision", flat=True)
                .first()
                or 0
            )
        )
        return self.gm.success_response(
            {"detail": "Label removed successfully", "revision": revision}
        )

    @action(detail=False, methods=["post"], url_path="create-system-labels")
    def create_system_labels(self, request):
        """Create (idempotently) Production, Staging, Development system labels for the caller's org."""
        org = request_organization(request)
        if org is None:
            return self.gm.forbidden_response("Organization context is required.")
        created = PromptLabel.create_default_system_labels(org)
        return self.gm.success_response(
            {
                "created": [lbl.name for lbl in created],
                "count": len(created),
            }
        )

    # ------------------------------------------------------------------
    # SDK- and FE-friendly helper endpoints
    # ------------------------------------------------------------------

    @action(detail=False, methods=["get"], url_path="get-by-name")
    def get_by_name(self, request):
        """Fetch a prompt version by template name and either explicit version or label.

        Query params:
          - name: template name (required)
          - version: version name like v1 (optional)
          - label: label name like Production/Staging/Development or custom (optional)

        Precedence: version over label. No fallback logic.
        """
        name = request.query_params.get("name")
        version = request.query_params.get("version")
        label = request.query_params.get("label")

        if not name:
            return self.gm.bad_request("'name' is required")

        organization = request_organization(request)
        if organization is None:
            return self.gm.forbidden_response("Organization context is required.")
        try:
            template = get_object_or_404(
                limit_to_readable_workspace(
                    PromptTemplate.objects.filter(
                        name__exact=name,
                        organization=organization,
                        deleted=False,
                    ),
                    request,
                    organization=organization,
                )
            )
        except PromptTemplate.MultipleObjectsReturned:
            return self._duplicate_template_name_response()

        base_qs = PromptVersion.objects.filter(
            original_template=template,
            original_template__organization=organization,
            deleted=False,
        )

        execution = None
        if version:
            try:
                execution = base_qs.get(template_version=version)
            except PromptVersion.DoesNotExist:
                return self.gm.bad_request(
                    f"No version '{version}' found for this template"
                )
        elif label:
            # Match the label name and its live status on the SAME label row.
            # Both conditions sit in one filter() call so Django applies them to
            # one join; a soft-deleted label of the same name (its version links
            # are not removed on delete) can then never resolve, and another
            # active label on the version cannot make a deleted one match.
            execution = base_qs.filter(
                labels__name__iexact=label, labels__deleted=False
            ).first()
            if not execution:
                return self.gm.bad_request(f"No version found for label '{label}'")
        else:
            return self.gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                "Provide either 'version' or 'label'",
                code=ApiErrorCode.PROMPT_VERSION_OR_LABEL_REQUIRED.value,
            )

        tpl_data = PromptTemplateSerializer(template).data
        response_data = {
            **tpl_data,
            "prompt_config": (
                [execution.prompt_config_snapshot]
                if isinstance(execution.prompt_config_snapshot, dict)
                else execution.prompt_config_snapshot
            ),
            "version": execution.template_version,
            "variable_names": prompt_variable_names_answer(execution.variable_names),
            "output": execution.output,
            "is_draft": execution.is_draft,
            "metadata": execution.metadata,
            "labels": [
                {
                    "id": str(lbl.id),
                    "name": lbl.name,
                    "type": lbl.type,
                }
                for lbl in execution.labels.filter(deleted=False)
            ],
        }
        return self.gm.success_response(response_data)

    @action(
        detail=False,
        methods=["post"],
        url_path="(?P<template_id>[^/]+)/(?P<label_id>[^/]+)/assign-label-by-id",
    )
    @transaction.atomic
    def assign_label_by_id(self, request, template_id, label_id):
        """Assign a label to a specific version by template name and version name.

        Body: {"template_name": "...", "version": "v1", "label": "production|staging|..."}
        Enforces template-level exclusivity for the label.
        """
        version = request.data.get("version")

        if not template_id or not version or not label_id:
            return self.gm.bad_request(
                "'template_id', 'version' and 'label_id' are required"
            )

        org = request_organization(request)
        if org is None:
            return self.gm.forbidden_response("Organization context is required.")

        # Lock the template row first, as assign_labels_to_version does, so label
        # changes on one template run one at a time and the before/after reads
        # below see only this request's writes.
        template = get_object_or_404(_lockable_templates(request, org), id=template_id)

        try:
            target_version = PromptVersion.objects.get(
                original_template=template,
                original_template__organization=org,
                template_version=version,
                deleted=False,
            )
        except PromptVersion.DoesNotExist:
            return self.gm.bad_request(
                f"No version '{version}' found for template '{template_id}'"
            )

        label_obj = get_object_or_404(
            PromptLabel.no_workspace_objects.filter(
                Q(
                    organization=org,
                    workspace=request.workspace,
                )
                | Q(organization__isnull=True, type=LabelTypeChoices.SYSTEM.value),
                id=label_id,
            )
        )
        if label_obj.organization and label_obj.organization != org:
            return self.gm.bad_request("You don't have permission to use this label")

        try:
            expected_revision = _parse_expected_revision(
                request.data.get("expected_revision")
            )
        except ValueError as exc:
            return self.gm.bad_request(str(exc))

        # One writer: the label leaves the version that held it and lands on the target, under the label's lock.
        actor_kind = label_event_actor_kind(request)
        actor = (
            NO_PERSON
            if actor_kind == PromptLabelEventActorKind.SYSTEM_KEY
            else request_actor(request)
        )
        allow_protected = can_modify_protected_label(
            request.user, getattr(request, "workspace", None), organization=org
        )
        try:
            with acting_as(actor, actor_kind=actor_kind):
                changes = move_label(
                    target_version,
                    label_obj,
                    expected_revision=expected_revision,
                    allow_protected=allow_protected,
                )
        except DeletedTarget:  # the version or its prompt was deleted meanwhile
            return self.gm.bad_request(
                f"No version '{version}' found for template '{template_id}'"
            )
        except StaleLabelRevisionError as exc:
            return self.gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                str(exc),
                code=ApiErrorCode.CONFLICT.value,
            )
        except ProtectedPromptLabelError as exc:
            return self.gm.forbidden_response(str(exc))
        moved_from = [
            ch.from_version.template_version for ch in changes if ch.from_version
        ]
        revision = (
            changes[0].revision
            if changes
            else (
                PromptLabelHead.objects.filter(template=template, label=label_obj)
                .values_list("revision", flat=True)
                .first()
                or 0
            )
        )

        return self.gm.success_response(
            {
                "template_id": str(template.id),
                "version": target_version.template_version,
                "label_id": label_obj.id,
                "label_name": label_obj.name,
                "moved_from_versions": moved_from,
                "revision": revision,
            }
        )

    @action(detail=False, methods=["post"], url_path="set-default")
    @transaction.atomic
    def set_default(self, request):
        """Set default version for a template by name and version.

        Body: {"template_name": "...", "version": "v1"}
        """
        template_name = request.data.get("template_name")
        version_name = request.data.get("version")

        if not template_name or not version_name:
            return self.gm.bad_request("'template_name' and 'version' are required")

        org = request_organization(request)
        if org is None:
            return self.gm.forbidden_response("Organization context is required.")

        # Lock the parent template row so two set-default calls on one template
        # cannot each clear the other's default and leave two defaults.
        try:
            template = get_object_or_404(
                _lockable_templates(request, org), name__exact=template_name
            )
        except PromptTemplate.MultipleObjectsReturned:
            return self._duplicate_template_name_response()

        try:
            version_obj = PromptVersion.objects.get(
                original_template=template,
                template_version=version_name,
                deleted=False,
            )
        except PromptVersion.DoesNotExist:
            return self.gm.bad_request(
                f"No version '{version_name}' found for template '{template_name}'"
            )

        version_obj.is_default = True
        version_obj.save(
            update_fields=["is_default", "updated_at"]
        )  # save() will unset others

        return self.gm.success_response(
            {
                "template_id": str(template.id),
                "version": version_obj.template_version,
                "is_default": True,
            }
        )

    @action(detail=False, methods=["get"], url_path="template-labels")
    def template_labels(self, request):
        """List versions with labels for a template by name or id.

        Query: template_name or template_id
        """
        template_name = request.query_params.get("template_name")
        template_id = request.query_params.get("template_id")

        if not template_name and not template_id:
            return self.gm.bad_request("'template_name' or 'template_id' is required")

        organization = getattr(request, "organization", None)
        tpl_qs = limit_to_readable_workspace(
            PromptTemplate.objects.filter(
                organization=organization,
                deleted=False,
            ),
            request,
            organization=organization,
        )
        if template_id:
            template = get_object_or_404(tpl_qs, id=template_id)
        else:
            try:
                template = get_object_or_404(tpl_qs, name__exact=template_name)
            except PromptTemplate.MultipleObjectsReturned:
                return self._duplicate_template_name_response()

        versions = PromptVersion.objects.filter(
            original_template=template,
            original_template__organization=organization,
            deleted=False,
        ).order_by("created_at")
        org_label_q = (
            Q(organization=organization)
            if getattr(request, "workspace", None) is None
            else Q(organization=organization, workspace=request.workspace)
        )
        allowed_label_filter = org_label_q | Q(
            organization__isnull=True, type=LabelTypeChoices.SYSTEM.value
        )
        head_revisions = dict(
            PromptLabelHead.objects.filter(template=template).values_list(
                "label_id", "revision"
            )
        )
        data = []
        for v in versions:
            version_labels = list(
                PromptLabel.no_workspace_objects.filter(
                    allowed_label_filter,
                    prompt_versions=v,
                    deleted=False,
                ).values_list("id", "name")
            )
            data.append(
                {
                    "version": v.template_version,
                    "labels": [name for _, name in version_labels],
                    "label_revisions": {
                        name: head_revisions.get(lid, 0) for lid, name in version_labels
                    },
                    "is_default": v.is_default,
                    "is_draft": v.is_draft,
                }
            )
        return self.gm.success_response(data)

    @action(detail=False, methods=["post"], url_path="assign-multiple-labels")
    @transaction.atomic
    def assign_multiple_labels(self, request):

        try:
            template_version_id = request.data.get("template_version_id")
            label_ids = request.data.get("label_ids", [])

            if not isinstance(label_ids, list):
                return self.gm.bad_request("label_ids must be an array")

            # Validate UUIDs
            try:
                label_ids = [str(uuid.UUID(lid)) for lid in label_ids]
            except (ValueError, AttributeError):
                return self.gm.bad_request("Invalid UUID format in label_ids")

            if not template_version_id:
                return self.gm.bad_request("Template version id is required")

            if not label_ids or len(label_ids) == 0:
                return self.gm.bad_request("Label ids are required")

            label_ids = list(set(label_ids))
            expected_revisions = _parse_expected_revisions(
                request.data.get("expected_revisions")
            )

            actor_kind = label_event_actor_kind(request)
            actor = (
                NO_PERSON
                if actor_kind == PromptLabelEventActorKind.SYSTEM_KEY
                else request_actor(request)
            )
            changes = assign_labels_to_version(
                template_version_id,
                label_ids,
                request.user,
                request.workspace,
                actor=actor,
                actor_kind=actor_kind,
                expected_revisions=expected_revisions,
            )
            moved_from_versions: dict[str, list[str]] = {}
            for ch in changes:
                if ch.from_version and ch.to_version:
                    moved_from_versions.setdefault(ch.label.name, []).append(
                        ch.from_version.template_version
                    )

            return self.gm.success_response(
                {
                    "message": "Labels assigned successfully",
                    "moved_from_versions": moved_from_versions,
                }
            )

        except StaleLabelRevisionError as e:
            return self.gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                str(e),
                code=ApiErrorCode.CONFLICT.value,
            )

        except ProtectedPromptLabelError as e:
            return self.gm.forbidden_response(str(e))

        except ValueError as e:
            return self.gm.bad_request(f"Value Error: {str(e)}")

        except Exception as e:
            return self.gm.bad_request(f"Error assigning multiple labels: {str(e)}")
