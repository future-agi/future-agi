import json
import uuid
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers
from rest_framework.fields import empty

from accounts.models.user import User
from model_hub.models.annotation_queues import (
    PROJECT_SCOPED_QUEUE_FKS,
    SOURCE_TYPE_FK_MAP,
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    AutomationRule,
    AutomationRuleReceipt,
    ItemAnnotation,
    PairwiseAnnotation,
    QueueItem,
    QueueItemReviewComment,
    QueueItemReviewThread,
    ReviewResultItem,
    annotation_queue_effective_roles,
    annotation_queue_scope_users,
    normalize_annotator_roles,
    primary_annotator_role,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemSourceType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.serializers.scores import ScoreSerializer
from model_hub.utils.annotation_queue_experiment_results import (
    augment_experiment_result_preview,
    resolve_source_content,
    resolve_source_preview,
)
from model_hub.utils.annotation_queue_helpers import (
    FIELD_MAPPING,
    PAIRWISE_MODE,
    PAIRWISE_NO_LABELS_ERROR,
    PAIRWISE_SINGLE_ITEM_ERROR,
    PAIRWISE_SOURCE_TYPE,
    SOURCE_RECORDING_LIST_WALL_MS,
    CollectorSourceCache,
    SourceRecordingGate,
    _coerce_range_value,
    duration_from_seconds,
    get_fk_field_name,
    is_pairwise_queue,
    listed_pairwise_preview,
    resolve_source_object,
)
from tfc.utils.serializer_fields import JsonValueField
from tracer.serializers.eval_task_webhook import WebhookURLField
from tracer.serializers.filters import StrictInputSerializer, skill_filter_list_field

_TRACER_RECORDING_GATED_SOURCE_TYPES = frozenset(
    {
        QueueItemSourceType.OBSERVATION_SPAN.value,
        QueueItemSourceType.TRACE.value,
    }
)
_RECORDING_GATED_SOURCE_TYPES = _TRACER_RECORDING_GATED_SOURCE_TYPES | frozenset(
    {QueueItemSourceType.CALL_EXECUTION.value}
)
_ROLE_LIST_SCHEMA = serializers.ListField(child=serializers.CharField())
_COUNT_SCHEMA = serializers.IntegerField()
_REVIEW_SCHEMA = serializers.DictField(
    child=JsonValueField(allow_null=True), allow_null=True
)


class QueueItemAssignedUserSerializer(serializers.Serializer):
    """One entry of ``QueueItemSerializer.assigned_users``."""

    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True)
    email = serializers.EmailField(allow_null=True)


class QueueLabelNestedSerializer(serializers.ModelSerializer):
    label_id = serializers.UUIDField(source="label.id")
    name = serializers.CharField(source="label.name", read_only=True)
    type = serializers.CharField(source="label.type", read_only=True)

    class Meta:
        model = AnnotationQueueLabel
        fields = ["id", "label_id", "name", "type", "required", "order"]
        read_only_fields = ["id"]


class QueueAnnotatorNestedSerializer(serializers.ModelSerializer):
    user_id = serializers.UUIDField(source="user.id")
    name = serializers.CharField(source="user.name", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    roles = serializers.SerializerMethodField()

    role = serializers.CharField(default="annotator")

    class Meta:
        model = AnnotationQueueAnnotator
        fields = ["id", "user_id", "name", "email", "role", "roles"]
        read_only_fields = ["id"]

    @swagger_serializer_method(serializer_or_field=_ROLE_LIST_SCHEMA)
    def get_roles(self, obj):
        return obj.normalized_roles


class AnnotationQueueSerializer(serializers.ModelSerializer):
    label_ids = serializers.ListField(
        child=serializers.UUIDField(),
        write_only=True,
        required=True,
        min_length=1,
        error_messages={
            "required": "At least one label is required.",
            "min_length": "At least one label is required.",
        },
    )
    annotator_ids = serializers.ListField(
        child=serializers.UUIDField(),
        write_only=True,
        required=False,
        default=list,
    )
    annotator_roles = serializers.DictField(
        child=serializers.JSONField(),
        write_only=True,
        required=False,
        default=dict,
    )
    labels = QueueLabelNestedSerializer(
        source="queue_labels", many=True, read_only=True
    )
    annotators = serializers.SerializerMethodField()
    label_count = serializers.IntegerField(read_only=True, required=False)
    annotator_count = serializers.IntegerField(read_only=True, required=False)
    item_count = serializers.IntegerField(read_only=True, required=False)
    completed_count = serializers.IntegerField(read_only=True, required=False)
    created_by_name = serializers.CharField(
        source="created_by.name", read_only=True, default=None, allow_null=True
    )
    viewer_roles = serializers.SerializerMethodField()
    viewer_role = serializers.SerializerMethodField()
    # Read-only and not named ``metadata``: from a ``metadata`` field the web app
    # would conclude that a generic queue create stores the reviewed runs.
    review = serializers.SerializerMethodField(
        help_text="The experiment runs this queue reviews; null for other queues."
    )
    deleted = serializers.BooleanField(read_only=True)

    class Meta:
        model = AnnotationQueue
        fields = [
            "id",
            "name",
            "description",
            "instructions",
            "mode",
            "status",
            "assignment_strategy",
            "annotations_required",
            "reservation_timeout_minutes",
            "requires_review",
            "auto_assign",
            "organization",
            "project",
            "dataset",
            "agent_definition",
            "is_default",
            "labels",
            "annotators",
            "label_ids",
            "annotator_ids",
            "annotator_roles",
            "label_count",
            "annotator_count",
            "item_count",
            "completed_count",
            "created_by",
            "created_by_name",
            "viewer_role",
            "viewer_roles",
            "review",
            "deleted",
            "created_at",
        ]
        read_only_fields = [
            "organization",
            "created_by",
            "status",
            "project",
            "dataset",
            "agent_definition",
            "is_default",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        mode = getattr(self.instance, "mode", None) or (
            self.initial_data.get("mode")
            if isinstance(getattr(self, "initial_data", None), dict)
            else None
        )
        if mode == "pairwise":
            self.fields["label_ids"] = serializers.ListField(
                child=serializers.UUIDField(), write_only=True, required=False
            )

    def validate_mode(self, value):
        # The items of a queue are pairs or single sources by its mode, so a
        # changed mode would leave items that nobody can work on.
        if self.instance is not None and value != self.instance.mode:
            raise serializers.ValidationError(
                "Queue mode cannot be changed after creation."
            )
        return value

    def validate_name(self, value):
        organization = None
        if "request" in self.context:
            organization = getattr(self.context["request"].user, "organization", None)

        if organization:
            # Scope uniqueness check to the project/dataset/agent_definition (if present)
            scope_kwargs = {}
            if self.instance:
                scope_kwargs["project"] = getattr(self.instance, "project", None)
                scope_kwargs["dataset"] = getattr(self.instance, "dataset", None)
                scope_kwargs["agent_definition"] = getattr(
                    self.instance, "agent_definition", None
                )
            else:
                # For new queues, use initial_data from request context
                # (project/dataset/agent_definition are set in perform_create)
                request = self.context.get("request")
                initial = request.data if request else {}
                scope_kwargs["project_id"] = initial.get("project_id")
                scope_kwargs["dataset_id"] = initial.get("dataset_id")
                scope_kwargs["agent_definition_id"] = initial.get("agent_definition_id")
            qs = AnnotationQueue.no_workspace_objects.filter(
                name__iexact=value,
                organization=organization,
                deleted=False,
                **scope_kwargs,
            )
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    "A queue with this name already exists."
                )
        return value

    def validate_annotator_roles(self, value):
        normalized = {}
        for user_id, roles in (value or {}).items():
            role_list = normalize_annotator_roles(roles, default=None)
            if not role_list:
                raise serializers.ValidationError(
                    f"Invalid roles for annotator {user_id}."
                )
            normalized[str(user_id)] = role_list
        return normalized

    def _request_org_workspace(self):
        request = self.context.get("request")
        if not request:
            return None, None
        organization = getattr(request, "organization", None) or getattr(
            getattr(request, "user", None),
            "organization",
            None,
        )
        return organization, getattr(request, "workspace", None)

    def _workspace_visibility_q(self, organization, workspace):
        if not workspace:
            return Q()
        if getattr(workspace, "is_default", False):
            return (
                Q(workspace=workspace)
                | Q(workspace__is_default=True, workspace__organization=organization)
                | Q(workspace__isnull=True, organization=organization)
            )
        return Q(workspace=workspace) | Q(
            workspace__isnull=True,
            organization=organization,
        )

    def _visible_label_queryset(self, label_ids):
        organization, workspace = self._request_org_workspace()
        if not organization:
            return AnnotationsLabels.all_objects.none()
        queryset = AnnotationsLabels.all_objects.filter(
            id__in=label_ids,
            deleted=False,
            organization=organization,
        )
        if workspace:
            queryset = queryset.filter(
                self._workspace_visibility_q(organization, workspace)
            )
        return queryset

    def validate(self, attrs):
        attrs = super().validate(attrs)
        organization, workspace = self._request_org_workspace()

        label_ids = attrs.get("label_ids") or []
        mode = attrs.get("mode") or getattr(self.instance, "mode", None)
        if label_ids and mode == PAIRWISE_MODE:
            raise serializers.ValidationError({"label_ids": PAIRWISE_NO_LABELS_ERROR})
        if label_ids:
            requested = {str(label_id) for label_id in label_ids}
            visible = {
                str(label_id)
                for label_id in self._visible_label_queryset(label_ids).values_list(
                    "id",
                    flat=True,
                )
            }
            if self.instance and organization:
                attached_archived = self.instance.queue_labels.filter(
                    deleted=False,
                    label__deleted=True,
                    label_id__in=label_ids,
                    label__organization=organization,
                )
                visible.update(
                    str(label_id)
                    for label_id in attached_archived.values_list("label_id", flat=True)
                )
            if requested - visible:
                raise serializers.ValidationError(
                    {
                        "label_ids": "One or more labels are missing or not accessible from this workspace."
                    }
                )

        annotator_ids = attrs.get("annotator_ids") or []
        if annotator_ids:
            requested = {str(annotator_id) for annotator_id in annotator_ids}
            if not organization:
                visible = set()
            elif getattr(self.instance, "organization_id", None):
                # On update the queue's own workspace decides, not the
                # workspace the request happens to be made from.
                visible = {
                    str(user_id)
                    for user_id in annotation_queue_scope_users(self.instance)
                    .filter(id__in=annotator_ids)
                    .values_list("id", flat=True)
                }
            else:
                # Same scope rule as the other queue paths: an active
                # organization member with a workspace row or global
                # workspace access.
                scope = SimpleNamespace(
                    organization_id=(
                        workspace.organization_id if workspace else organization.id
                    ),
                    workspace_id=workspace.id if workspace else None,
                )
                visible = {
                    str(user_id)
                    for user_id in annotation_queue_scope_users(scope)
                    .filter(id__in=annotator_ids)
                    .values_list("id", flat=True)
                }

            missing = requested - visible
            if missing:
                instance = self.instance
                if instance is not None and getattr(instance, "organization_id", None):
                    # Previously assigned members who left the workspace or were
                    # deactivated are dropped on save instead of blocking edits.
                    existing_assigned = {
                        str(user_id)
                        for user_id in instance.queue_annotators.filter(
                            deleted=False, user_id__in=missing
                        ).values_list("user_id", flat=True)
                    }
                else:
                    existing_assigned = set()

                if missing - existing_assigned:
                    raise serializers.ValidationError(
                        {
                            "annotator_ids": "One or more annotators are not active members of this workspace."
                        }
                    )

                attrs["annotator_ids"] = [
                    aid for aid in annotator_ids if str(aid) not in existing_assigned
                ]
                if "annotator_roles" in attrs and isinstance(
                    attrs["annotator_roles"], dict
                ):
                    attrs["annotator_roles"] = {
                        uid: roles
                        for uid, roles in attrs["annotator_roles"].items()
                        if str(uid) not in existing_assigned
                    }

        return attrs

    @swagger_serializer_method(
        serializer_or_field=QueueAnnotatorNestedSerializer(many=True)
    )
    def get_annotators(self, obj):
        prefetched = getattr(obj, "_prefetched_objects_cache", {}).get(
            "queue_annotators"
        )
        if prefetched is not None:
            members = [m for m in prefetched if not m.deleted]
        else:
            members = list(
                obj.queue_annotators.filter(deleted=False).select_related("user")
            )
        if not members:
            return []
        if getattr(obj, "organization_id", None):
            scope_key = (obj.organization_id, obj.workspace_id)
            cache = getattr(self, "_annotator_scope_cache", None)
            if cache is None:
                cache = {}
                self._annotator_scope_cache = cache
            if scope_key not in cache:
                cache[scope_key] = set(
                    annotation_queue_scope_users(obj).values_list("id", flat=True)
                )
            in_scope_ids = cache[scope_key]
            members = [m for m in members if m.user_id in in_scope_ids]
        return QueueAnnotatorNestedSerializer(
            members, many=True, context=self.context
        ).data

    def _viewer_membership(self, obj, user):
        if not user:
            return None

        prefetched = getattr(obj, "_prefetched_objects_cache", {}).get(
            "queue_annotators"
        )
        if prefetched is not None:
            for member in prefetched:
                if str(member.user_id) == str(user.id) and not member.deleted:
                    return member
            return None

        return (
            obj.queue_annotators.filter(user=user, deleted=False)
            .order_by("-updated_at")
            .first()
        )

    @swagger_serializer_method(serializer_or_field=_ROLE_LIST_SCHEMA)
    def get_viewer_roles(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            return []
        return annotation_queue_effective_roles(
            obj,
            user,
            membership=self._viewer_membership(obj, user),
        )

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_viewer_role(self, obj):
        roles = self.get_viewer_roles(obj)
        return primary_annotator_role(roles) if roles else None

    @swagger_serializer_method(serializer_or_field=_REVIEW_SCHEMA)
    def get_review(self, obj):
        stored = obj.metadata or {}
        return stored if stored.get("kind") == "experiment_review" else None

    def _sync_labels(self, queue, label_ids):
        existing = set(
            queue.queue_labels.filter(deleted=False).values_list("label_id", flat=True)
        )
        incoming = set(label_ids)

        to_remove = existing - incoming
        if to_remove:
            # Archived labels are hidden in settings, not detached from the queue.
            queue.queue_labels.filter(
                label_id__in=to_remove, label__deleted=False
            ).update(deleted=True)

        to_add = incoming - existing
        if to_add:
            labels = self._visible_label_queryset(to_add)
            # Count remaining (non-removed) labels for correct ordering
            remaining_count = queue.queue_labels.filter(deleted=False).count()
            AnnotationQueueLabel.objects.bulk_create(
                [
                    AnnotationQueueLabel(queue=queue, label=label, order=idx)
                    for idx, label in enumerate(labels, start=remaining_count)
                ]
            )

    def _sync_annotators(self, queue, annotator_ids, annotator_roles=None):
        roles = annotator_roles or {}
        existing_qs = queue.queue_annotators.filter(deleted=False)
        existing = set(existing_qs.values_list("user_id", flat=True))
        incoming = set(annotator_ids)

        # 1. Soft-delete removed annotators
        to_remove = existing - incoming
        if to_remove:
            existing_qs.filter(user_id__in=to_remove).update(deleted=True)

        # 2. Update role for existing annotators if role changed
        to_keep = existing & incoming
        for annotator in existing_qs.filter(user_id__in=to_keep):
            new_roles = roles.get(str(annotator.user_id))
            if new_roles:
                primary_role = primary_annotator_role(new_roles)
                if (
                    annotator.role != primary_role
                    or annotator.normalized_roles != new_roles
                ):
                    annotator.role = primary_role
                    annotator.roles = new_roles
                    annotator.save(update_fields=["role", "roles", "updated_at"])

        # 3. Create new annotators with role from dict, defaulting to "annotator"
        to_add = incoming - existing
        if to_add:
            users = User.objects.filter(id__in=to_add)
            AnnotationQueueAnnotator.objects.bulk_create(
                [
                    AnnotationQueueAnnotator(
                        queue=queue,
                        user=user,
                        role=primary_annotator_role(
                            roles.get(str(user.id), [AnnotatorRole.ANNOTATOR.value])
                        ),
                        roles=normalize_annotator_roles(
                            roles.get(str(user.id), [AnnotatorRole.ANNOTATOR.value])
                        ),
                    )
                    for user in users
                ]
            )

    @transaction.atomic
    def create(self, validated_data):
        label_ids = validated_data.pop("label_ids", [])
        annotator_ids = validated_data.pop("annotator_ids", [])
        annotator_roles = validated_data.pop("annotator_roles", {})
        queue = AnnotationQueue(**validated_data)
        queue.save()

        if label_ids:
            self._sync_labels(queue, label_ids)

        # Auto-add creator as manager (override role if already in annotator_ids)
        creator = queue.created_by
        if creator:
            creator_id = str(creator.pk)
            creator_roles = [
                AnnotatorRole.MANAGER.value,
                AnnotatorRole.REVIEWER.value,
                AnnotatorRole.ANNOTATOR.value,
            ]
            annotator_ids_str = [str(aid) for aid in annotator_ids]
            if creator_id not in annotator_ids_str:
                # Creator not explicitly listed — add them with full access.
                annotator_roles[creator_id] = creator_roles
                annotator_ids = list(annotator_ids) + [creator.pk]
            else:
                # Creator was listed — ensure they keep full access.
                annotator_roles[creator_id] = creator_roles

        if annotator_ids:
            self._sync_annotators(queue, annotator_ids, annotator_roles)

        return queue

    @transaction.atomic
    def update(self, instance, validated_data):
        label_ids = validated_data.pop("label_ids", None)
        annotator_ids = validated_data.pop("annotator_ids", None)
        annotator_roles = validated_data.pop("annotator_roles", {})

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if label_ids is not None:
            self._sync_labels(instance, label_ids)
        if annotator_ids is not None:
            self._sync_annotators(instance, annotator_ids, annotator_roles)

        return instance


class QueueItemListSerializer(serializers.ListSerializer):
    """Builds one :class:`CollectorSourceCache` for the page so ``source_preview``
    resolves collector spans/sessions from a single CH read instead of one point-read
    per item. Stashed in context for the child's ``get_source_preview`` to pick up."""

    def to_representation(self, data):
        items = list(data)
        # Items of other source types need the CH read only without a captured
        # preview, so a fully captured page of them costs no ``spans FINAL``
        # merge.
        # The span and trace items of the page are read whether captured or not:
        # a preview quotes their content, so it is served as the content is, by
        # one gate primed for the page (the evidence of each trace read once,
        # and the runs of the page's calls asked once).
        # The same holds for the two sides of a pair.
        gated_items = [
            item
            for item in items
            if item.source_type in _RECORDING_GATED_SOURCE_TYPES
            or item.source_type == PAIRWISE_SOURCE_TYPE
        ]
        needed = [
            item
            for item in items
            if not item.source_preview
            or item.source_type in _TRACER_RECORDING_GATED_SOURCE_TYPES
            or item.source_type == PAIRWISE_SOURCE_TYPE
        ]
        ch_cache = CollectorSourceCache.for_items(needed)
        self.context["ch_source_cache"] = ch_cache
        gate = SourceRecordingGate(
            unavailable="withhold", wall_ms=SOURCE_RECORDING_LIST_WALL_MS
        )
        gate.prime(gated_items, ch_cache)
        self.context["preview_recording_gate"] = gate
        return super().to_representation(items)


def _queue_item_assignees(item, assignments):
    """``{user_id: user}`` of everyone the item is assigned to.

    A round-robin or load-balanced queue sets only ``assigned_to``, without an
    assignment row, and that person counts as assigned everywhere else.
    """
    assignees = {assignment.user_id: assignment.user for assignment in assignments}
    if item.assigned_to_id:
        assignees.setdefault(item.assigned_to_id, item.assigned_to)
    return assignees


class QueueItemSerializer(serializers.ModelSerializer):
    source_id = serializers.CharField(write_only=True, required=False)
    source_preview = serializers.SerializerMethodField()
    workflow_status = serializers.SerializerMethodField()
    workflow_status_label = serializers.SerializerMethodField()
    assigned_to_name = serializers.CharField(
        source="assigned_to.name", read_only=True, default=None, allow_null=True
    )
    assigned_users = serializers.SerializerMethodField()
    reserved_by_name = serializers.CharField(
        source="reserved_by.name", read_only=True, default=None, allow_null=True
    )
    reviewed_by_name = serializers.CharField(
        source="reviewed_by.name", read_only=True, default=None, allow_null=True
    )
    comment_count = serializers.SerializerMethodField()
    open_feedback_count = serializers.SerializerMethodField()

    class Meta:
        model = QueueItem
        fields = [
            "id",
            "queue",
            "source_type",
            "source_id",
            "status",
            "workflow_status",
            "workflow_status_label",
            "priority",
            "order",
            "metadata",
            "assigned_to",
            "assigned_to_name",
            "assigned_users",
            "reserved_by",
            "reserved_by_name",
            "reservation_expires_at",
            "review_status",
            "reviewed_by",
            "reviewed_by_name",
            "reviewed_at",
            "review_notes",
            "source_a",
            "source_b",
            "source_preview",
            "comment_count",
            "open_feedback_count",
            "created_at",
        ]
        read_only_fields = ["queue", "source_a", "source_b"]
        list_serializer_class = QueueItemListSerializer

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return
        scoped_users = self._scoped_user_queryset()
        if scoped_users is None:
            return
        for field_name in ("assigned_to", "reserved_by", "reviewed_by"):
            field = self.fields.get(field_name)
            if isinstance(field, serializers.PrimaryKeyRelatedField):
                field.queryset = scoped_users

    def _scoped_user_queryset(self):
        instance = self.instance
        if isinstance(instance, QueueItem) and getattr(instance, "queue", None):
            return annotation_queue_scope_users(instance.queue)
        request = self.context.get("request")
        if request is None:
            return None
        user = getattr(request, "user", None)
        organization = getattr(request, "organization", None) or getattr(
            user, "organization", None
        )
        if organization is None:
            return User.objects.none()
        workspace = getattr(request, "workspace", None)
        scope = SimpleNamespace(
            organization_id=(
                workspace.organization_id if workspace else organization.id
            ),
            workspace_id=workspace.id if workspace else None,
        )
        return annotation_queue_scope_users(scope)

    @swagger_serializer_method(
        serializer_or_field=QueueItemAssignedUserSerializer(many=True)
    )
    def get_assigned_users(self, obj):
        assignments = getattr(obj, "active_assignments", None)
        if assignments is None:
            assignments = obj.assignments.filter(deleted=False).select_related("user")
        return [
            {
                "id": str(user_id),
                "name": user.name if user else None,
                "email": user.email if user else None,
            }
            for user_id, user in _queue_item_assignees(obj, assignments).items()
        ]

    # Open-shaped by design: the keys differ per source_type (a dataset_row
    # preview carries dataset_id/row_order, a span preview carries span_name
    # etc.), so there is no one object shape to declare.
    @swagger_serializer_method(serializer_or_field=JsonValueField())
    def get_source_preview(self, obj):
        if obj.source_type == PAIRWISE_SOURCE_TYPE:
            return self._pairwise_preview(obj)
        # Captured at add time for CH-backed sources, so rendering a page costs no
        # ``spans FINAL`` merge (TH-7211). NULL means "not captured" — a row added
        # before this existed, or a Postgres-backed source that was always cheap —
        # and falls back to the live read, same shape either way.
        ch_cache = self.context.get("ch_source_cache")
        needs_read = (
            not obj.source_preview or obj.source_type in _RECORDING_GATED_SOURCE_TYPES
        )
        if ch_cache is None and needs_read:
            ch_cache = CollectorSourceCache.for_items([obj])
        preview = (
            augment_experiment_result_preview(obj, obj.source_preview)
            if obj.source_preview
            else resolve_source_preview(obj, ch_cache=ch_cache)
        )
        if obj.source_type not in _RECORDING_GATED_SOURCE_TYPES:
            return preview
        # A span or trace preview quotes the start of the content, and a call
        # preview is the call's, so each is served as the content is: with no
        # URL at all where its run keeps no recordings.
        return self._preview_gate().listed_preview(obj, preview, ch_cache=ch_cache)

    def _preview_gate(self):
        """The page's recording gate; a single item gets its own."""
        gate = self.context.get("preview_recording_gate")
        if gate is None:
            gate = SourceRecordingGate(
                unavailable="withhold", wall_ms=SOURCE_RECORDING_LIST_WALL_MS
            )
            self.context["preview_recording_gate"] = gate
        return gate

    def _pairwise_preview(self, obj):
        ch_cache = self.context.get("ch_source_cache")
        if ch_cache is None:
            ch_cache = CollectorSourceCache.for_items([obj])
        return listed_pairwise_preview(obj, self._preview_gate(), ch_cache=ch_cache)

    def get_workflow_status(self, obj):
        if obj.review_status == "pending_review":
            # Annotated by QueueItemViewSet.get_queryset; the query is the fallback
            # for callers that serialize an item they fetched themselves.
            has_addressed = getattr(obj, "_has_addressed_review", None)
            if has_addressed is None:
                has_addressed = QueueItemReviewThread.objects.filter(
                    queue_item=obj,
                    blocking=True,
                    status=QueueItemReviewThread.STATUS_ADDRESSED,
                    deleted=False,
                ).exists()
            return "resubmitted" if has_addressed else "in_review"
        if obj.review_status == "rejected":
            return "needs_changes"
        return obj.status

    def get_workflow_status_label(self, obj):
        status = self.get_workflow_status(obj)
        return {
            "pending": "Pending Annotation",
            "in_progress": "In Progress",
            "in_review": "In Review",
            "needs_changes": "Needs Changes",
            "resubmitted": "Resubmitted",
            "completed": "Completed",
            "skipped": "Skipped",
        }.get(status, status)

    @swagger_serializer_method(serializer_or_field=_COUNT_SCHEMA)
    def get_comment_count(self, obj):
        # Annotated by QueueItemViewSet.get_queryset; the query is the fallback
        # for callers that serialize an item they fetched themselves.
        annotated = getattr(obj, "annotated_comment_count", None)
        if annotated is not None:
            return annotated
        return QueueItemReviewComment.objects.filter(
            queue_item=obj,
            action=QueueItemReviewComment.ACTION_COMMENT,
            deleted=False,
        ).count()

    @swagger_serializer_method(serializer_or_field=_COUNT_SCHEMA)
    def get_open_feedback_count(self, obj):
        annotated = getattr(obj, "annotated_open_feedback_count", None)
        if annotated is not None:
            return annotated
        return QueueItemReviewThread.objects.filter(
            queue_item=obj,
            blocking=True,
            status__in=[
                QueueItemReviewThread.STATUS_OPEN,
                QueueItemReviewThread.STATUS_REOPENED,
            ],
            deleted=False,
        ).count()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        fk_field = (
            get_fk_field_name(instance.source_type) if instance.source_type else None
        )
        if fk_field:
            fk_id = getattr(instance, f"{fk_field}_id", None)
            if fk_id is None:
                fk_val = getattr(instance, fk_field, None)
                fk_id = getattr(fk_val, "pk", fk_val)
            data["source_id"] = str(fk_id) if fk_id is not None else None
        else:
            data["source_id"] = None
        # ``get_source_preview`` has already decided ``instance`` on the shared
        # gate; apply the same URL rule to item review notes and metadata.
        gate = self.context.get("preview_recording_gate")
        if gate is not None:
            data["review_notes"] = gate.served_text(instance, data.get("review_notes"))
            data["metadata"] = gate.served_text(instance, data.get("metadata"))
        return data

    def create(self, validated_data):
        source_id = validated_data.pop("source_id", None)
        source_type = validated_data.get("source_type")

        if source_id and source_type:
            fk_field = get_fk_field_name(source_type)
            if fk_field:
                request = self.context.get("request")
                organization = (
                    getattr(request, "organization", None) if request else None
                )
                workspace = getattr(request, "workspace", None) if request else None
                source_obj = resolve_source_object(
                    source_type,
                    source_id,
                    organization=organization,
                    workspace=workspace,
                )
                if source_obj:
                    # Store the soft id, not the FK object: a CH-resolved source
                    # isn't a Django instance. QueueItem FKs are db_constraint=False
                    # so a bare ``_id`` persists (and Django FKs accept it too).
                    source_pk = getattr(source_obj, "pk", None) or getattr(
                        source_obj, "id", None
                    )
                    validated_data[f"{fk_field}_id"] = source_pk
                else:
                    raise serializers.ValidationError(
                        f"Source object not found: {source_type}={source_id}"
                    )

                # Collector IDs are unique only within a project: stamp the
                # verified source project and dedup on it, as add-items does.
                identity = {f"{fk_field}_id": source_pk}
                if fk_field in PROJECT_SCOPED_QUEUE_FKS:
                    source_project_id = getattr(source_obj, "project_id", None)
                    if not source_project_id:
                        raise serializers.ValidationError(
                            f"Source object not found: {source_type}={source_id}"
                        )
                    validated_data["project_id"] = source_project_id
                    identity["project_id"] = source_project_id
                elif not validated_data.get("project") and not validated_data.get(
                    "project_id"
                ):
                    source_project_id = getattr(source_obj, "project_id", None)
                    if source_project_id:
                        validated_data["project_id"] = source_project_id

                queue = validated_data.get("queue")
                if (
                    queue
                    and QueueItem.objects.filter(
                        queue=queue,
                        deleted=False,
                        **identity,
                    ).exists()
                ):
                    raise serializers.ValidationError(
                        {
                            "source_id": (
                                "An active queue item already exists for this "
                                f"{source_type} source."
                            )
                        }
                    )

        return super().create(validated_data)


# ---------------------------------------------------------------------------
# Bulk selection (filter-mode) — Phase 2 of annotation-queue-bulk-select.
# Modes and source_types are module-level sets so later phases extend the
# set, not the surrounding validator logic.
# ---------------------------------------------------------------------------
SUPPORTED_SELECTION_MODES = {"filter"}
SUPPORTED_SELECTION_SOURCE_TYPES = {
    "trace",
    "observation_span",
    "trace_session",
    "call_execution",
}  # Phases 2 + 4 + 6 + 8


class PairwiseSourceSerializer(StrictInputSerializer):
    source_type = serializers.ChoiceField(choices=list(SOURCE_TYPE_FK_MAP))
    source_id = serializers.CharField(max_length=255)
    project_id = serializers.UUIDField(required=False)


class QueuePairSerializer(StrictInputSerializer):
    source_a = PairwiseSourceSerializer()
    source_b = PairwiseSourceSerializer()


class AddPairsSerializer(StrictInputSerializer):
    pairs = serializers.ListField(
        child=QueuePairSerializer(), allow_empty=False, max_length=100
    )


class PairwiseResultsQuerySerializer(StrictInputSerializer):
    page = serializers.IntegerField(
        required=False, default=1, min_value=1, max_value=2147483647
    )
    limit = serializers.IntegerField(
        required=False, default=50, min_value=1, max_value=100
    )


class SubmitPairwiseSerializer(StrictInputSerializer):
    choice = serializers.ChoiceField(choices=["A", "B", "tie"])
    comment = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=10000
    )
    # Which item to open next, as in the complete and skip requests.
    exclude = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )
    exclude_review_status = serializers.CharField(required=False, allow_blank=True)
    include_completed = serializers.BooleanField(required=False, default=False)


class PairwiseVoteSerializer(serializers.ModelSerializer):
    """One person's vote on a pair, as the annotation workspace shows it."""

    annotator = serializers.UUIDField(source="annotator_id", allow_null=True)
    annotator_name = serializers.CharField(
        source="annotator.name", default=None, allow_null=True
    )
    annotator_email = serializers.CharField(
        source="annotator.email", default=None, allow_null=True
    )

    class Meta:
        model = PairwiseAnnotation
        fields = [
            "id",
            "annotator",
            "annotator_name",
            "annotator_email",
            "choice",
            "comment",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class QueuePairItemSummarySerializer(serializers.Serializer):
    id = serializers.CharField()
    source_a = PairwiseSourceSerializer()
    source_b = PairwiseSourceSerializer()


class QueueAddPairsResultSerializer(serializers.Serializer):
    added = serializers.IntegerField()
    duplicates = serializers.IntegerField()
    queue_status = serializers.CharField()
    items = QueuePairItemSummarySerializer(many=True)


class QueueAddPairsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueAddPairsResultSerializer()


class QueueSubmitPairwiseResultSerializer(serializers.Serializer):
    id = serializers.CharField()
    choice = serializers.ChoiceField(choices=["A", "B", "tie"])
    comment = serializers.CharField(allow_blank=True)
    review_count = serializers.IntegerField()
    status = serializers.CharField()
    next_item = serializers.JSONField(allow_null=True)


class QueueSubmitPairwiseResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueSubmitPairwiseResultSerializer()


class PairwiseTalliesSerializer(serializers.Serializer):
    A = serializers.IntegerField()
    B = serializers.IntegerField()
    tie = serializers.IntegerField()


class PairwiseWinRatesSerializer(serializers.Serializer):
    A = serializers.FloatField()
    B = serializers.FloatField()
    tie = serializers.FloatField()


class QueuePairwiseResultEntrySerializer(serializers.Serializer):
    id = serializers.CharField()
    source_a = PairwiseSourceSerializer()
    source_b = PairwiseSourceSerializer()
    status = serializers.CharField()
    tallies = PairwiseTalliesSerializer()
    total_votes = serializers.IntegerField()


class QueuePairwiseOverallSerializer(serializers.Serializer):
    total_votes = serializers.IntegerField()
    tallies = PairwiseTalliesSerializer()
    win_rates = PairwiseWinRatesSerializer()


class QueuePairwiseResultsDataSerializer(serializers.Serializer):
    pairs = QueuePairwiseResultEntrySerializer(many=True)
    count = serializers.IntegerField()
    page = serializers.IntegerField()
    limit = serializers.IntegerField()
    overall = QueuePairwiseOverallSerializer()


class QueuePairwiseResultsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueuePairwiseResultsDataSerializer()


class SelectionSerializer(StrictInputSerializer):
    """Filter-mode bulk-add payload.

    When present on an ``add-items`` request, the view runs the server-side
    resolver against ``filter`` within ``project_id`` and bulk-creates
    QueueItems for the matching source rows minus ``exclude_ids``.
    """

    mode = serializers.ChoiceField(choices=sorted(SUPPORTED_SELECTION_MODES))
    source_type = serializers.ChoiceField(
        choices=sorted(SUPPORTED_SELECTION_SOURCE_TYPES)
    )
    project_id = serializers.UUIDField()
    filter = skill_filter_list_field(required=False, default=list)
    # exclude_ids are compared against the resolver's string-cast IDs, so
    # accept any string (UUIDs for trace/session/call_execution, hex for
    # observation_span).
    exclude_ids = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    cursor = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=4096,
        help_text=(
            "Opaque continuation returned by a previous filter-mode add. Reuse "
            "the same selection fields and queue when continuing."
        ),
    )
    # Voice/simulator projects only. Mirrors the grid toolbar's
    # ``remove_simulation_calls`` toggle so the backend resolver hides
    # VAPI simulator calls when the user has that toggle on. Ignored by
    # non-trace source types and by non-simulator projects.
    remove_simulation_calls = serializers.BooleanField(required=False, default=False)
    # Explicit signal that the selection came from the voice grid (which
    # uses ``list_voice_calls`` → traces with a conversation root). When
    # true the trace resolver applies the ``has_conversation_root`` and
    # voice-system-metrics constraints so its result set matches the grid.
    # More reliable than gating on ``project.source`` which is
    # inconsistent across historical simulator projects.
    is_voice_call = serializers.BooleanField(required=False, default=False)


class AddQueueItemSerializer(StrictInputSerializer):
    MAX_METADATA_BYTES = 64 * 1024

    source_type = serializers.ChoiceField(choices=sorted(SOURCE_TYPE_FK_MAP))
    # Source ids are UUIDs for most source types, but observation spans use a
    # string primary key, so this stays a string and the resolver validates it.
    source_id = serializers.CharField(allow_blank=False)
    metadata = serializers.DictField(required=False, allow_null=True, default=dict)

    def validate_metadata(self, value):
        if value is None:
            return {}
        import json as _json

        try:
            encoded = _json.dumps(value)
        except (TypeError, ValueError) as exc:
            raise serializers.ValidationError(
                "metadata must be JSON-serializable."
            ) from exc
        if len(encoded.encode("utf-8")) > self.MAX_METADATA_BYTES:
            raise serializers.ValidationError(
                f"metadata exceeds maximum size of {self.MAX_METADATA_BYTES} bytes."
            )
        return value


class AddItemsSerializer(StrictInputSerializer):
    """Accepts either the enumerated ``items`` payload or a filter-mode
    ``selection`` payload. Exactly one of the two is required."""

    items = AddQueueItemSerializer(
        many=True,
        required=False,
    )
    selection = SelectionSerializer(required=False)
    # The project the enumerated items belong to (the add dialog is project-scoped, like
    # filter mode). Lets the server scope the source-resolution reads to one tenant on
    # the ClickHouse PK prefix; optional so existing clients keep working.
    project_id = serializers.UUIDField(required=False)

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError("items must not be empty.")
        return value

    def validate(self, attrs):
        has_items = bool(attrs.get("items"))
        has_selection = bool(attrs.get("selection"))
        if has_items and has_selection:
            raise serializers.ValidationError(
                "Provide exactly one of 'items' or 'selection', not both."
            )
        if not has_items and not has_selection:
            raise serializers.ValidationError(
                "Provide exactly one of 'items' or 'selection'."
            )
        return attrs


class BulkRemoveItemsSerializer(StrictInputSerializer):
    item_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
    )
    dry_run = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Only count the items and answers a removal takes; remove nothing.",
    )


class EmptyRequestSerializer(StrictInputSerializer):
    pass


class AnnotationQueueListQuerySerializer(StrictInputSerializer):
    status = serializers.CharField(required=False, allow_blank=True)
    search = serializers.CharField(required=False, allow_blank=True)
    include_counts = serializers.BooleanField(required=False)
    archived = serializers.BooleanField(required=False, default=False)
    page_size = serializers.IntegerField(required=False, min_value=1)


class QueueHardDeleteRequestSerializer(StrictInputSerializer):
    force = serializers.BooleanField()
    confirm_name = serializers.CharField()


class QueueStatusRequestSerializer(StrictInputSerializer):
    status = serializers.ChoiceField(
        choices=[choice.value for choice in AnnotationQueueStatusChoices]
    )


class QueueDefaultRequestSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField(required=False)
    dataset_id = serializers.UUIDField(required=False)
    agent_definition_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        selected = [
            key
            for key in ("project_id", "dataset_id", "agent_definition_id")
            if attrs.get(key)
        ]
        if len(selected) != 1:
            raise serializers.ValidationError(
                "Provide exactly one of project_id, dataset_id, or agent_definition_id."
            )
        return attrs


class QueueLabelRequestSerializer(StrictInputSerializer):
    label_id = serializers.UUIDField()
    # Default off: adding a label makes it available to annotate with, not
    # required. Required labels are a gated feature the caller opts into.
    required = serializers.BooleanField(required=False, default=False)


class QueueRemoveMemberRequestSerializer(StrictInputSerializer):
    # The membership row id (``annotators[].id`` on the queue payload), not
    # the user id.
    member_id = serializers.UUIDField()


class QueueExportColumnMappingSerializer(StrictInputSerializer):
    field = serializers.CharField(required=False, allow_blank=True)
    id = serializers.CharField(required=False, allow_blank=True)
    column = serializers.CharField(required=False, allow_blank=True)
    enabled = serializers.BooleanField(required=False, default=True)


class QueueExportToDatasetRequestSerializer(StrictInputSerializer):
    dataset_id = serializers.UUIDField(required=False)
    dataset_name = serializers.CharField(required=False, allow_blank=True)
    status_filter = serializers.CharField(
        required=False,
        allow_blank=True,
        default="completed",
    )
    column_mapping = QueueExportColumnMappingSerializer(
        many=True,
        required=False,
        default=list,
    )

    def validate(self, attrs):
        if (
            not attrs.get("dataset_id")
            and not str(attrs.get("dataset_name") or "").strip()
        ):
            raise serializers.ValidationError(
                "Either dataset_id or dataset_name is required."
            )
        return attrs


class QueueExportQuerySerializer(StrictInputSerializer):
    export_format = serializers.ChoiceField(
        choices=["json", "csv"],
        required=False,
    )
    status = serializers.CharField(required=False, allow_blank=True)
    background = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "For API key callers: prepare the export of a queue that is too "
            "large for one download in the background (202 with a job to poll) "
            "instead of answering 413."
        ),
    )


class QueueExportDownloadQuerySerializer(StrictInputSerializer):
    # The short-lived signed token from the export job's file_url. Its value is
    # checked by the view after queue access, so a bad one is a 404 like any
    # other unavailable export.
    token = serializers.CharField(required=True, allow_blank=True)


def _validate_queue_source_lookup_id(source_type, source_id):
    """Validate source_id format before ORM lookup (UUID except observation_span)."""
    text = str(source_id).strip() if source_id is not None else ""
    if not text:
        raise serializers.ValidationError({"source_id": "source_id is required."})
    if source_type == "observation_span":
        if len(text) > 255:
            raise serializers.ValidationError(
                {"source_id": "source_id must be at most 255 characters."}
            )
        return text
    try:
        uuid.UUID(text)
    except (ValueError, AttributeError, TypeError):
        raise serializers.ValidationError(
            {"source_id": "source_id must be a valid UUID."}
        ) from None
    return text


class QueueSourceLookupSerializer(StrictInputSerializer):
    source_type = serializers.ChoiceField(choices=sorted(SOURCE_TYPE_FK_MAP))
    source_id = serializers.CharField(allow_blank=False)
    span_notes_source_id = serializers.CharField(required=False, allow_blank=False)

    def validate(self, attrs):
        attrs["source_id"] = _validate_queue_source_lookup_id(
            attrs["source_type"], attrs["source_id"]
        )
        return attrs


class QueueSourceListQueryParamField(serializers.CharField):
    class Meta:
        swagger_schema_fields = {
            "type": "string",
            "description": (
                "JSON-encoded source lookup list. Each item must contain "
                "source_type and source_id, plus optional span_notes_source_id."
            ),
        }

    def to_internal_value(self, data):
        if data in (None, ""):
            return []
        try:
            sources = json.loads(data) if isinstance(data, str) else data
        except json.JSONDecodeError as exc:
            raise serializers.ValidationError("sources must be valid JSON.") from exc
        if not isinstance(sources, list) or not sources:
            raise serializers.ValidationError("sources must be a non-empty list.")

        serializer = QueueSourceLookupSerializer(data=sources, many=True)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data


class QueueForSourceQuerySerializer(StrictInputSerializer):
    source_type = serializers.ChoiceField(
        choices=sorted(SOURCE_TYPE_FK_MAP),
        required=False,
    )
    source_id = serializers.CharField(required=False, allow_blank=True)
    sources = QueueSourceListQueryParamField(required=False, allow_blank=True)
    project_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Tracer project the trace / span was opened from. The same id can "
            "exist in several projects; when supplied, only that project's "
            "queue items are listed."
        ),
    )

    def validate(self, attrs):
        sources = attrs.get("sources") or []
        has_single_source_type = bool(attrs.get("source_type"))
        has_single_source_id = bool(attrs.get("source_id"))

        if sources and (has_single_source_type or has_single_source_id):
            raise serializers.ValidationError(
                "Use either sources or source_type/source_id, not both."
            )
        if sources:
            return attrs
        if not has_single_source_type or not has_single_source_id:
            raise serializers.ValidationError(
                "source_type and source_id (or sources) are required."
            )
        normalized_source_id = _validate_queue_source_lookup_id(
            attrs["source_type"], attrs["source_id"]
        )
        attrs["source_id"] = normalized_source_id
        attrs["sources"] = [
            {"source_type": attrs["source_type"], "source_id": normalized_source_id}
        ]
        return attrs


class RepeatedStringQueryParamField(serializers.ListField):
    child = serializers.CharField(allow_blank=False)

    class Meta:
        swagger_schema_fields = {
            "type": "array",
            "items": {"type": "string"},
        }

    def get_value(self, dictionary):
        if hasattr(dictionary, "getlist"):
            values = dictionary.getlist(self.field_name)
            return values if values else empty
        return dictionary.get(self.field_name, empty)

    def to_internal_value(self, data):
        if data in (None, ""):
            return []

        raw_values = data if isinstance(data, (list, tuple)) else [data]
        values = []
        for raw_value in raw_values:
            if raw_value is None:
                continue
            for part in str(raw_value).split(","):
                value = part.strip()
                if not value or value.lower() == "all":
                    continue
                if value not in values:
                    values.append(value)

        return super().to_internal_value(values)


class QueueItemListQuerySerializer(StrictInputSerializer):
    status = RepeatedStringQueryParamField(required=False)
    source_type = RepeatedStringQueryParamField(required=False)
    assigned_to = serializers.CharField(required=False, allow_blank=True)
    review_status = serializers.CharField(required=False, allow_blank=True)
    ordering = serializers.ChoiceField(
        choices=["created_at", "-created_at"],
        required=False,
    )
    page_size = serializers.IntegerField(required=False, min_value=1)


class QueueItemNextQuerySerializer(StrictInputSerializer):
    exclude = serializers.CharField(required=False, allow_blank=True)
    before = serializers.UUIDField(required=False)
    review_status = serializers.CharField(required=False, allow_blank=True)
    exclude_review_status = serializers.CharField(required=False, allow_blank=True)
    include_completed = serializers.BooleanField(required=False)
    view_mode = serializers.CharField(required=False, allow_blank=True)
    include_all_annotations = serializers.BooleanField(required=False)


class QueueItemAnnotateDetailQuerySerializer(StrictInputSerializer):
    annotator_id = serializers.UUIDField(required=False)
    include_completed = serializers.BooleanField(required=False)
    view_mode = serializers.CharField(required=False, allow_blank=True)
    review_status = serializers.CharField(required=False, allow_blank=True)
    exclude_review_status = serializers.CharField(required=False, allow_blank=True)
    include_all_annotations = serializers.BooleanField(required=False)
    reserve = serializers.BooleanField(required=False)


class QueueItemNavigationRequestSerializer(StrictInputSerializer):
    exclude = RepeatedStringQueryParamField(required=False, default=list)
    exclude_review_status = serializers.CharField(required=False, allow_blank=True)
    include_completed = serializers.BooleanField(required=False, default=False)


class QueueHardDeleteResultSerializer(serializers.Serializer):
    deleted = serializers.BooleanField()
    hard_deleted = serializers.BooleanField(required=False)
    archived = serializers.BooleanField(required=False)
    queue_id = serializers.UUIDField()


class QueueHardDeleteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueHardDeleteResultSerializer()


class QueueProgressUserProgressSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    completed = serializers.IntegerField()
    pending = serializers.IntegerField()
    in_progress = serializers.IntegerField()
    in_review = serializers.IntegerField()
    skipped = serializers.IntegerField()
    progress_pct = serializers.FloatField()


class QueueProgressAnnotatorStatSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True, required=False)
    completed = serializers.IntegerField()
    pending = serializers.IntegerField()
    in_progress = serializers.IntegerField()
    in_review = serializers.IntegerField()
    annotations_count = serializers.IntegerField()


class QueueProgressResultSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    pending = serializers.IntegerField()
    in_progress = serializers.IntegerField()
    in_review = serializers.IntegerField()
    completed = serializers.IntegerField()
    skipped = serializers.IntegerField()
    progress_pct = serializers.FloatField()
    annotator_stats = QueueProgressAnnotatorStatSerializer(many=True)
    user_progress = QueueProgressUserProgressSerializer()


class QueueProgressResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueProgressResultSerializer()


class QueueStatusResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = AnnotationQueueSerializer()


class QueueExportAnnotationSerializer(serializers.Serializer):
    """One annotation score entry in an exported annotation queue row."""

    label_id = serializers.CharField()
    label_name = serializers.CharField(allow_null=True)
    value = JsonValueField(allow_null=True)
    notes = serializers.CharField(allow_null=True, allow_blank=True)
    annotator_id = serializers.CharField(allow_null=True)
    annotator_name = serializers.CharField(allow_null=True, allow_blank=True)
    annotator_email = serializers.CharField(allow_null=True, allow_blank=True)
    score_source = serializers.CharField(allow_null=True, allow_blank=True)
    created_at = serializers.CharField(allow_null=True)
    updated_at = serializers.CharField(allow_null=True)


class QueueExportReviewSerializer(serializers.Serializer):
    """Review state for an exported annotation queue item."""

    requires_review = serializers.BooleanField()
    status = serializers.CharField(allow_null=True, allow_blank=True)
    notes = serializers.CharField(allow_null=True, allow_blank=True)
    reviewed_at = serializers.CharField(allow_null=True)
    reviewed_by_id = serializers.CharField(allow_null=True)
    reviewed_by_name = serializers.CharField(allow_null=True, allow_blank=True)
    reviewed_by_email = serializers.CharField(allow_null=True, allow_blank=True)


class QueueExportRowSerializer(serializers.Serializer):
    """Typed row shape returned by ``GET /annotation-queues/{id}/export/``."""

    item_id = serializers.CharField()
    source_type = serializers.CharField()
    source_id = serializers.CharField(allow_null=True, allow_blank=True)
    status = serializers.CharField()
    order = serializers.IntegerField(allow_null=True)
    review = QueueExportReviewSerializer()
    item_notes = serializers.CharField(allow_null=True, allow_blank=True)
    annotations = QueueExportAnnotationSerializer(many=True)
    # Keyed by label name -> single annotation entry or list when multiple exist.
    annotation_metrics = serializers.DictField(child=JsonValueField())
    # Keyed by eval metric name -> single eval entry or list when multiple exist.
    evals = serializers.DictField(child=JsonValueField())
    # Polymorphic across source types.
    source = JsonValueField(allow_null=True)  # type: ignore[assignment]


class QueueExportAnnotationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueExportRowSerializer(many=True)


class QueueExportScheduledResponseSerializer(serializers.Serializer):
    """202 from the export route when the queue is over the sync cap."""

    status = serializers.CharField()
    job_id = serializers.UUIDField()
    workflow_id = serializers.CharField()
    export_format = serializers.CharField()
    message = serializers.CharField()


class QueueExportJobResultSerializer(serializers.Serializer):
    job_id = serializers.UUIDField()
    queue_id = serializers.UUIDField()
    status = serializers.CharField()
    export_format = serializers.CharField()
    item_count = serializers.IntegerField(allow_null=True)
    file_url = serializers.CharField(allow_null=True)
    file_name = serializers.CharField(allow_null=True)
    error = serializers.CharField(allow_null=True)
    created_at = serializers.DateTimeField()
    started_at = serializers.DateTimeField(allow_null=True)
    finished_at = serializers.DateTimeField(allow_null=True)


class QueueExportJobResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueExportJobResultSerializer()


class QueueJsonResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = serializers.JSONField()


class QueueAnalyticsThroughputDailySerializer(serializers.Serializer):
    date = serializers.CharField()
    count = serializers.IntegerField()


class QueueAnalyticsThroughputSerializer(serializers.Serializer):
    daily = QueueAnalyticsThroughputDailySerializer(many=True)
    total_completed = serializers.IntegerField()
    avg_per_day = serializers.FloatField()


class QueueAnalyticsAnnotatorPerformanceSerializer(serializers.Serializer):
    user_id = serializers.CharField(allow_null=True, required=False)
    name = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    completed = serializers.IntegerField()
    last_active = serializers.DateTimeField(allow_null=True, required=False)


class QueueAnalyticsResultSerializer(serializers.Serializer):
    throughput = QueueAnalyticsThroughputSerializer()
    annotator_performance = QueueAnalyticsAnnotatorPerformanceSerializer(many=True)
    label_distribution = serializers.DictField(child=serializers.JSONField())
    status_breakdown = serializers.DictField(child=serializers.IntegerField())
    total = serializers.IntegerField()


class QueueAnalyticsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueAnalyticsResultSerializer()


class QueueExportFieldSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()
    column = serializers.CharField()
    data_type = serializers.CharField()
    group = serializers.CharField()
    default = serializers.BooleanField()
    path = serializers.CharField(required=False, allow_blank=True)
    source_type = serializers.CharField(required=False, allow_blank=True)
    kind = serializers.CharField(required=False, allow_blank=True)
    label_id = serializers.UUIDField(required=False)
    slot = serializers.IntegerField(required=False)
    eval_key = serializers.CharField(required=False, allow_blank=True)
    expand_fields = serializers.ListField(
        child=serializers.CharField(),
        required=False,
    )


class QueueExportDefaultMappingSerializer(serializers.Serializer):
    field = serializers.CharField()
    column = serializers.CharField()
    enabled = serializers.BooleanField()


class QueueExportFieldsResultSerializer(serializers.Serializer):
    fields = QueueExportFieldSerializer(many=True)
    default_mapping = QueueExportDefaultMappingSerializer(many=True)


class QueueExportFieldsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueExportFieldsResultSerializer()


class QueueAgreementLabelSerializer(serializers.Serializer):
    label_name = serializers.CharField(allow_blank=True, allow_null=True)
    label_type = serializers.CharField(allow_blank=True, allow_null=True)
    agreement_pct = serializers.FloatField(allow_null=True)
    cohens_kappa = serializers.FloatField(allow_null=True)
    disagreement_count = serializers.IntegerField()
    disagreement_items = serializers.ListField(child=serializers.CharField())


class QueueAgreementAnnotatorPairSerializer(serializers.Serializer):
    annotator_1_id = serializers.CharField()
    annotator_2_id = serializers.CharField()
    annotator_1_name = serializers.CharField(allow_null=True, required=False)
    annotator_2_name = serializers.CharField(allow_null=True, required=False)
    agreement_pct = serializers.FloatField()
    total_comparisons = serializers.IntegerField()


class QueueAgreementResultSerializer(serializers.Serializer):
    overall_agreement = serializers.FloatField(allow_null=True)
    labels = serializers.DictField(child=QueueAgreementLabelSerializer())
    annotator_pairs = QueueAgreementAnnotatorPairSerializer(many=True)


class QueueAgreementResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueAgreementResultSerializer()


class QueueForSourceQueueSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    instructions = serializers.CharField(allow_blank=True)
    is_default = serializers.BooleanField()


class QueueForSourceItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.CharField()
    source_type = serializers.CharField()
    source_id = serializers.CharField(allow_null=True)


class QueueLabelResultSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()
    settings = serializers.JSONField()
    description = serializers.CharField(allow_blank=True, required=False)
    allow_notes = serializers.BooleanField()
    required = serializers.BooleanField()
    order = serializers.IntegerField()


class QueueForSourceEntrySerializer(serializers.Serializer):
    queue = QueueForSourceQueueSerializer()
    item = QueueForSourceItemSerializer(allow_null=True)
    labels = QueueLabelResultSerializer(many=True)
    existing_scores = serializers.DictField(child=serializers.JSONField())
    existing_notes = serializers.CharField(allow_blank=True)
    existing_label_notes = serializers.DictField(child=serializers.CharField())
    span_notes = serializers.ListField(child=serializers.JSONField())
    span_notes_source_id = serializers.CharField(allow_null=True, required=False)


class QueueForSourceResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueForSourceEntrySerializer(many=True)


class AutomationRuleEvaluateResultSerializer(serializers.Serializer):
    matched = serializers.IntegerField()
    added = serializers.IntegerField()
    duplicates = serializers.IntegerField()
    truncated = serializers.BooleanField(required=False)
    error = serializers.CharField(required=False, allow_blank=True)
    sampled = serializers.IntegerField(required=False)
    failed = serializers.IntegerField(required=False)
    deferred = serializers.IntegerField(required=False)
    outcome = serializers.ChoiceField(choices=["complete", "partial"], required=False)


class AutomationRuleEvaluateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = AutomationRuleEvaluateResultSerializer()


class QueueExportToDatasetResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField()
    rows_created = serializers.IntegerField()
    columns = serializers.ListField(child=serializers.CharField())
    rows_refused = serializers.IntegerField(
        help_text=(
            "Items not written because their full input or output is "
            "unavailable (only a preview is stored)."
        )
    )
    refused_item_ids = serializers.ListField(child=serializers.UUIDField())


class QueueExportToDatasetResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueExportToDatasetResultSerializer()


class QueueDefaultQueueSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True, required=False)
    instructions = serializers.CharField(allow_blank=True, required=False)
    status = serializers.CharField()
    is_default = serializers.BooleanField()


class QueueDefaultResultSerializer(serializers.Serializer):
    queue = QueueDefaultQueueSerializer()
    labels = QueueLabelResultSerializer(many=True)
    created = serializers.BooleanField()
    action = serializers.ChoiceField(choices=["created", "restored", "fetched"])


class QueueDefaultResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueDefaultResultSerializer()


class QueueAddLabelResultSerializer(serializers.Serializer):
    label = QueueLabelResultSerializer()
    created = serializers.BooleanField()
    reopened_items = serializers.IntegerField()
    queue_status = serializers.CharField()


class QueueAddLabelResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueAddLabelResultSerializer()


class QueueRemoveLabelResultSerializer(serializers.Serializer):
    removed = serializers.BooleanField()


class QueueRemoveLabelResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueRemoveLabelResultSerializer()


class QueueRemoveMemberResultSerializer(serializers.Serializer):
    removed = serializers.BooleanField()
    member_id = serializers.UUIDField()


class QueueArchiveResultSerializer(serializers.Serializer):
    deleted = serializers.BooleanField()
    archived = serializers.BooleanField()
    queue_id = serializers.UUIDField()


class QueueArchiveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueArchiveResultSerializer()


class QueueRemoveMemberResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueRemoveMemberResultSerializer()


class QueueAddItemsErrorSerializer(serializers.Serializer):
    error = serializers.CharField()
    source_type = serializers.CharField(required=False)
    source_id = serializers.CharField(required=False)
    code = serializers.CharField(required=False)


class QueueAddItemsResultSerializer(serializers.Serializer):
    added = serializers.IntegerField()
    duplicates = serializers.IntegerField()
    errors = QueueAddItemsErrorSerializer(many=True)  # type: ignore[assignment]
    queue_status = serializers.CharField()
    total_matching = serializers.IntegerField(required=False)
    total_matching_is_lower_bound = serializers.BooleanField(required=False)
    has_more = serializers.BooleanField(required=False)
    next_cursor = serializers.CharField(required=False, allow_null=True)
    next_cursor_fingerprint = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False, allow_null=True
    )


class QueueAddItemsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueAddItemsResultSerializer()


class QueueBulkRemoveItemsResultSerializer(serializers.Serializer):
    removed = serializers.IntegerField()
    answers_removed = serializers.IntegerField(
        help_text="Answers given in this queue, which go with their items."
    )
    answers_kept = serializers.IntegerField(
        help_text="Answers that stay on their trace, session or row."
    )


class QueueBulkRemoveItemsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueBulkRemoveItemsResultSerializer()


class QueueBulkReviewItemsErrorSerializer(serializers.Serializer):
    item_id = serializers.CharField()
    error = serializers.CharField()


class QueueBulkReviewItemsResultSerializer(serializers.Serializer):
    reviewed = serializers.IntegerField()
    reviewed_item_ids = serializers.ListField(child=serializers.UUIDField())
    errors = QueueBulkReviewItemsErrorSerializer(many=True)
    action = serializers.ChoiceField(choices=["approve", "request_changes", "reject"])


class QueueBulkReviewItemsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueBulkReviewItemsResultSerializer()


class QueueSubmitAnnotationsResultSerializer(serializers.Serializer):
    submitted = serializers.IntegerField()


class QueueSubmitAnnotationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueSubmitAnnotationsResultSerializer()


class QueueNavigationResultSerializer(serializers.Serializer):
    completed_item_id = serializers.UUIDField(required=False)
    skipped_item_id = serializers.UUIDField(required=False)
    next_item = serializers.JSONField(allow_null=True)


class QueueNavigationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueNavigationResultSerializer()


class QueueNextItemResultSerializer(serializers.Serializer):
    item = serializers.JSONField(allow_null=True)


class QueueNextItemResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueNextItemResultSerializer()


class QueueAnnotateDetailResultSerializer(serializers.Serializer):
    item = serializers.JSONField()
    queue = serializers.JSONField()
    labels = serializers.ListField(child=serializers.JSONField())
    annotations = serializers.ListField(child=serializers.JSONField())
    # Only for an item of a pairwise queue, which has votes and no annotations.
    pairwise_votes = PairwiseVoteSerializer(many=True, required=False)
    # Why the caller cannot vote on the pair now; null where they can.
    pairwise_vote_refusal = serializers.CharField(required=False, allow_null=True)
    review_comments = serializers.ListField(child=serializers.JSONField())
    review_threads = serializers.ListField(child=serializers.JSONField())
    existing_notes = serializers.CharField(allow_blank=True)
    span_notes = serializers.ListField(child=serializers.JSONField())
    span_notes_source_id = serializers.CharField(allow_null=True, required=False)
    progress = serializers.JSONField()
    next_item_id = serializers.CharField(allow_null=True, required=False)
    prev_item_id = serializers.CharField(allow_null=True, required=False)


class QueueAnnotateDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueAnnotateDetailResultSerializer()


class QueueAssignItemsResultSerializer(serializers.Serializer):
    assigned = serializers.IntegerField()


class QueueAssignItemsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueAssignItemsResultSerializer()


class QueueReleaseReservationResultSerializer(serializers.Serializer):
    released = serializers.BooleanField()


class QueueReleaseReservationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueReleaseReservationResultSerializer()


class QueueItemAnnotationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ScoreSerializer(many=True)


class QueueDiscussionResultSerializer(serializers.Serializer):
    review_comments = serializers.ListField(child=serializers.JSONField())
    review_threads = serializers.ListField(child=serializers.JSONField())
    comment = serializers.JSONField(required=False)
    thread = serializers.JSONField(required=False)


class QueueDiscussionResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueDiscussionResultSerializer()


class QueueReviewItemResultSerializer(serializers.Serializer):
    reviewed_item_id = serializers.UUIDField()
    action = serializers.CharField()
    next_item = serializers.JSONField(allow_null=True)
    review_comments = serializers.ListField(child=serializers.JSONField())
    review_threads = serializers.ListField(child=serializers.JSONField())


class QueueReviewItemResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueReviewItemResultSerializer()


class QueueImportAnnotationsResultSerializer(serializers.Serializer):
    imported = serializers.IntegerField()


class QueueImportAnnotationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = QueueImportAnnotationsResultSerializer()


class AutomationRuleEvaluateAcceptedResponseSerializer(serializers.Serializer):
    status = serializers.CharField()
    workflow_id = serializers.CharField()
    message = serializers.CharField()


AUTOMATION_RULE_VALUE_SCHEMA = {
    "description": (
        "Rule comparison value. Can be a scalar, list, object, boolean, "
        "or null depending on the operator."
    ),
}

AUTOMATION_RULE_CONDITION_RULE_SCHEMA = {
    "type": "object",
    "properties": {
        "field": {"type": "string", "minLength": 1},
        "op": {"type": "string", "default": "eq", "minLength": 1},
        "value": AUTOMATION_RULE_VALUE_SCHEMA,
    },
    "required": ["field"],
    "additionalProperties": False,
}

AUTOMATION_RULE_RULES_SCHEMA = {
    "type": "array",
    "items": AUTOMATION_RULE_CONDITION_RULE_SCHEMA,
}


# Rule field IDs whose value is a number of seconds (see FIELD_MAPPING).
_DURATION_RULE_FIELDS = frozenset({"duration", "duration_seconds"})


def _refuse_unusable_duration(value, op, index):
    """Refuse a duration value the rule evaluator cannot use: text that is not
    a number, inf/nan, or a duration too long for a timedelta."""
    if op in ("between", "not_between"):
        values = _coerce_range_value(value)
    else:
        values = (value,)
    try:
        for seconds in values:
            duration_from_seconds(seconds)
    except (ValueError, TypeError, OverflowError):
        raise serializers.ValidationError(
            f"rules[{index}].value must be a finite number of seconds."
        ) from None


class AutomationRuleRulesField(serializers.JSONField):
    class Meta:
        swagger_schema_fields = AUTOMATION_RULE_RULES_SCHEMA

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if not isinstance(value, list):
            raise serializers.ValidationError("rules must be a list.")

        cleaned = []
        allowed_keys = {"field", "op", "value"}
        for index, rule in enumerate(value):
            if not isinstance(rule, dict):
                raise serializers.ValidationError(f"rules[{index}] must be an object.")
            unknown = sorted(set(rule) - allowed_keys)
            if unknown:
                raise serializers.ValidationError(
                    f"rules[{index}] has unknown field(s): {', '.join(unknown)}"
                )
            field = str(rule.get("field") or "").strip()
            if not field:
                raise serializers.ValidationError(f"rules[{index}].field is required.")
            op = str(rule.get("op") or "eq").strip()
            if not op:
                raise serializers.ValidationError(f"rules[{index}].op is required.")

            cleaned_rule = {"field": field, "op": op}
            if "value" in rule:
                if field in _DURATION_RULE_FIELDS and op not in (
                    "is_null",
                    "is_not_null",
                ):
                    _refuse_unusable_duration(rule["value"], op, index)
                cleaned_rule["value"] = rule["value"]
            cleaned.append(cleaned_rule)
        return cleaned


class AutomationRuleScopeSerializer(StrictInputSerializer):
    dataset_id = serializers.UUIDField(required=False)
    project_id = serializers.UUIDField(required=False)
    is_voice_call = serializers.BooleanField(required=False)
    remove_simulation_calls = serializers.BooleanField(required=False)


class AutomationRuleConditionsSerializer(StrictInputSerializer):
    operator = serializers.ChoiceField(choices=["and"], required=False, default="and")
    filter = skill_filter_list_field(required=False)
    scope = AutomationRuleScopeSerializer(required=False)
    # `rules` is the deprecated ORM-field rule shape. Keep it typed for
    # existing saved rules while new UI/API writes use `filter`.
    rules = AutomationRuleRulesField(required=False)

    def validate(self, attrs):
        if attrs.get("filter") and attrs.get("rules"):
            raise serializers.ValidationError(
                "Use either filter or rules in automation rule conditions, not both."
            )
        return attrs


class AssignItemsSerializer(StrictInputSerializer):
    item_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
    )
    user_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
    )
    action = serializers.ChoiceField(
        choices=["add", "set", "remove"],
        required=False,
        default="add",
    )


class DiscussionCommentRequestSerializer(StrictInputSerializer):
    comment = serializers.CharField(required=False, allow_blank=True)
    label_id = serializers.UUIDField(required=False)
    target_annotator_id = serializers.UUIDField(required=False)
    thread_id = serializers.UUIDField(required=False)
    mentioned_user_ids = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
    )

    def validate(self, attrs):
        if not str(attrs.get("comment") or "").strip():
            raise serializers.ValidationError("Comment text is required.")
        return attrs


class DiscussionThreadStatusRequestSerializer(StrictInputSerializer):
    comment = serializers.CharField(required=False, allow_blank=True)


class DiscussionReactionRequestSerializer(StrictInputSerializer):
    emoji = serializers.CharField(required=False, allow_blank=True, max_length=16)

    def validate(self, attrs):
        if not str(attrs.get("emoji") or "").strip():
            raise serializers.ValidationError("emoji is required.")
        return attrs


class ReviewLabelCommentRequestSerializer(StrictInputSerializer):
    label_id = serializers.UUIDField(required=False)
    target_annotator_id = serializers.UUIDField(required=False)
    comment = serializers.CharField(required=False, allow_blank=True)


class ReviewItemRequestSerializer(StrictInputSerializer):
    action = serializers.ChoiceField(
        choices=["approve", "request_changes", "reject", "comment"]
    )
    notes = serializers.CharField(required=False, allow_blank=True)
    label_comments = ReviewLabelCommentRequestSerializer(
        many=True,
        required=False,
        default=list,
    )


class BulkReviewItemsRequestSerializer(StrictInputSerializer):
    item_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
    )
    action = serializers.ChoiceField(choices=["approve", "request_changes", "reject"])
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        action = attrs.get("action")
        notes = str(attrs.get("notes") or "").strip()
        if action in {"request_changes", "reject"} and not notes:
            raise serializers.ValidationError(
                "Feedback is required when requesting changes."
            )
        return attrs


class ImportAnnotationEntrySerializer(StrictInputSerializer):
    label_id = serializers.UUIDField()
    value = serializers.JSONField()
    notes = serializers.CharField(required=False, allow_blank=True)
    # Kept for existing callers. Only "imported" (or blank) is accepted; the
    # import view rejects any other value and always stores "imported".
    score_source = serializers.CharField(required=False, allow_blank=True)


class ImportAnnotationsSerializer(StrictInputSerializer):
    annotations = ImportAnnotationEntrySerializer(many=True, allow_empty=False)
    annotator_id = serializers.UUIDField(required=False)


# ---------------------------------------------------------------------------
# Phase 3A: Annotation serializers
# ---------------------------------------------------------------------------


class ItemAnnotationSerializer(serializers.ModelSerializer):
    label_id = serializers.UUIDField(source="label.id", read_only=True)
    label_name = serializers.CharField(source="label.name", read_only=True)
    label_type = serializers.CharField(source="label.type", read_only=True)
    annotator_name = serializers.CharField(
        source="annotator.name", read_only=True, default=None
    )

    class Meta:
        model = ItemAnnotation
        fields = [
            "id",
            "label_id",
            "label_name",
            "label_type",
            "value",
            "score_source",
            "notes",
            "annotator",
            "annotator_name",
            "created_at",
        ]
        read_only_fields = ["annotator"]


class QueueItemReviewCommentSerializer(serializers.ModelSerializer):
    thread_id = serializers.SerializerMethodField()
    thread_status = serializers.SerializerMethodField()
    thread_scope = serializers.SerializerMethodField()
    blocking = serializers.SerializerMethodField()
    reviewer_id = serializers.SerializerMethodField()
    reviewer_name = serializers.SerializerMethodField()
    reviewer_email = serializers.SerializerMethodField()
    label_id = serializers.SerializerMethodField()
    label_name = serializers.SerializerMethodField()
    target_annotator_id = serializers.SerializerMethodField()
    target_annotator_name = serializers.SerializerMethodField()
    target_annotator_email = serializers.SerializerMethodField()
    mentioned_users = serializers.SerializerMethodField()
    reactions = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()

    class Meta:
        model = QueueItemReviewComment
        fields = [
            "id",
            "thread_id",
            "thread_status",
            "thread_scope",
            "blocking",
            "action",
            "comment",
            "label_id",
            "label_name",
            "target_annotator_id",
            "target_annotator_name",
            "target_annotator_email",
            "mentioned_users",
            "reactions",
            "reviewer_id",
            "reviewer_name",
            "reviewer_email",
            "can_edit",
            "can_delete",
            "created_at",
            "updated_at",
        ]

    def get_thread_id(self, obj):
        return str(obj.thread_id) if obj.thread_id else None

    def get_thread_status(self, obj):
        return obj.thread.status if obj.thread_id and obj.thread else None

    def get_thread_scope(self, obj):
        return obj.thread.scope if obj.thread_id and obj.thread else None

    def get_blocking(self, obj):
        return bool(obj.thread.blocking) if obj.thread_id and obj.thread else False

    def get_reviewer_id(self, obj):
        return str(obj.reviewer_id) if obj.reviewer_id else None

    def get_reviewer_name(self, obj):
        return obj.reviewer.name if obj.reviewer else None

    def get_reviewer_email(self, obj):
        return obj.reviewer.email if obj.reviewer else None

    def get_label_id(self, obj):
        return str(obj.label_id) if obj.label_id else None

    def get_label_name(self, obj):
        return obj.label.name if obj.label else None

    def get_target_annotator_id(self, obj):
        return str(obj.target_annotator_id) if obj.target_annotator_id else None

    def get_target_annotator_name(self, obj):
        return obj.target_annotator.name if obj.target_annotator else None

    def get_target_annotator_email(self, obj):
        return obj.target_annotator.email if obj.target_annotator else None

    def get_mentioned_users(self, obj):
        return [
            {
                "id": str(user.id),
                "name": user.name,
                "email": user.email,
            }
            for user in obj.mentioned_users.all()
        ]

    def get_reactions(self, obj):
        request = self.context.get("request")
        current_user_id = (
            str(request.user.id)
            if request
            and getattr(request, "user", None)
            and request.user.is_authenticated
            else None
        )
        reactions = obj.reactions or {}
        return [
            {
                "emoji": emoji,
                "count": len(user_ids),
                "user_ids": [str(user_id) for user_id in user_ids],
                "reacted_by_current_user": bool(
                    current_user_id
                    and current_user_id in {str(uid) for uid in user_ids}
                ),
            }
            for emoji, user_ids in reactions.items()
            if isinstance(user_ids, list)
        ]

    def get_can_edit(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        return bool(
            user
            and getattr(user, "is_authenticated", False)
            and obj.action == QueueItemReviewComment.ACTION_COMMENT
            and str(obj.reviewer_id or "") == str(user.id)
        )

    def get_can_delete(self, obj):
        return self.get_can_edit(obj)


class QueueItemReviewThreadSerializer(serializers.ModelSerializer):
    created_by_id = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    created_by_email = serializers.SerializerMethodField()
    label_id = serializers.SerializerMethodField()
    label_name = serializers.SerializerMethodField()
    target_annotator_id = serializers.SerializerMethodField()
    target_annotator_name = serializers.SerializerMethodField()
    target_annotator_email = serializers.SerializerMethodField()
    comments = QueueItemReviewCommentSerializer(many=True, read_only=True)

    class Meta:
        model = QueueItemReviewThread
        fields = [
            "id",
            "action",
            "scope",
            "status",
            "blocking",
            "label_id",
            "label_name",
            "target_annotator_id",
            "target_annotator_name",
            "target_annotator_email",
            "created_by_id",
            "created_by_name",
            "created_by_email",
            "addressed_at",
            "resolved_at",
            "reopened_at",
            "created_at",
            "comments",
        ]

    def get_created_by_id(self, obj):
        return str(obj.created_by_id) if obj.created_by_id else None

    def get_created_by_name(self, obj):
        return obj.created_by.name if obj.created_by else None

    def get_created_by_email(self, obj):
        return obj.created_by.email if obj.created_by else None

    def get_label_id(self, obj):
        return str(obj.label_id) if obj.label_id else None

    def get_label_name(self, obj):
        return obj.label.name if obj.label else None

    def get_target_annotator_id(self, obj):
        return str(obj.target_annotator_id) if obj.target_annotator_id else None

    def get_target_annotator_name(self, obj):
        return obj.target_annotator.name if obj.target_annotator else None

    def get_target_annotator_email(self, obj):
        return obj.target_annotator.email if obj.target_annotator else None


class SubmitAnnotationEntrySerializer(StrictInputSerializer):
    label_id = serializers.UUIDField()
    value = serializers.JSONField()
    notes = serializers.CharField(required=False, allow_blank=True)


class SubmitAnnotationsSerializer(StrictInputSerializer):
    annotations = SubmitAnnotationEntrySerializer(many=True, allow_empty=False)
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    item_notes = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None
    )


class QueueLabelDetailSerializer(serializers.ModelSerializer):
    """Extended label serializer for annotation interface — includes settings."""

    label_id = serializers.UUIDField(source="label.id")
    name = serializers.CharField(source="label.name", read_only=True)
    type = serializers.CharField(source="label.type", read_only=True)
    settings = serializers.JSONField(source="label.settings", read_only=True)
    allow_notes = serializers.BooleanField(source="label.allow_notes", read_only=True)
    description = serializers.CharField(
        source="label.description", read_only=True, default=None
    )

    class Meta:
        model = AnnotationQueueLabel
        fields = [
            "id",
            "label_id",
            "name",
            "type",
            "settings",
            "description",
            "allow_notes",
            "required",
            "order",
        ]


def _review_content(item, queue):
    """The stored answer or answers an experiment-review item asks about.

    The item's dataset row has the question only. None in every other queue.
    """
    if (queue.metadata or {}).get("kind") != "experiment_review":
        return None
    from model_hub.views.dataset_result_reviews import public_content

    result = ReviewResultItem.objects.filter(item_id=item.id).first()
    return public_content(result) if result else None


class AnnotateDetailSerializer(serializers.Serializer):
    """Composite serializer for the annotation workspace detail endpoint."""

    def to_representation(self, instance):
        item = instance["item"]
        queue = instance["queue"]
        labels = instance["labels"]
        annotations = instance["annotations"]
        progress = instance["progress"]
        # Same page cache the view built, under the key ``get_source_preview``
        # already uses. content and preview resolve the SAME tracer source, so
        # without it they each did their own CH point-read (TH-7104).
        ch_cache = self.context.get("ch_source_cache")
        if ch_cache is None:
            ch_cache = CollectorSourceCache.for_items([item])
        # Content and preview are served by one gate, so a preview of an item
        # served without recordings holds no URL either.
        recording_gate = self.context.get("recording_gate") or SourceRecordingGate()
        source_content = resolve_source_content(
            item, ch_cache=ch_cache, recording_gate=recording_gate
        )
        source_preview = recording_gate.preview(
            item, resolve_source_preview(item, ch_cache=ch_cache)
        )

        served_scores = recording_gate.served_scores(item, annotations)
        review_comments = QueueItemReviewCommentSerializer(
            instance.get("review_comments", []),
            many=True,
            context=self.context,
        ).data
        for entry in review_comments:
            if isinstance(entry, dict) and "comment" in entry:
                entry["comment"] = recording_gate.served_text(item, entry["comment"])

        review_threads = QueueItemReviewThreadSerializer(
            instance.get("review_threads", []),
            many=True,
            context=self.context,
        ).data
        for thread in review_threads:
            if not isinstance(thread, dict):
                continue
            for entry in thread.get("comments") or ():
                if isinstance(entry, dict) and "comment" in entry:
                    entry["comment"] = recording_gate.served_text(
                        item, entry["comment"]
                    )

        span_notes = [
            {
                **entry,
                "notes": recording_gate.served_text(item, entry.get("notes")),
            }
            if isinstance(entry, dict)
            else recording_gate.served_text(item, entry)
            for entry in instance.get("span_notes", [])
        ]

        pairwise = {}
        if item.source_type == PAIRWISE_SOURCE_TYPE:
            votes = PairwiseVoteSerializer(
                instance.get("pairwise_votes") or [], many=True
            ).data
            pairwise["pairwise_votes"] = [
                {**vote, "comment": recording_gate.served_text(item, vote["comment"])}
                for vote in votes
            ]
            pairwise["pairwise_vote_refusal"] = instance.get("pairwise_vote_refusal")

        return {
            **pairwise,
            "item": {
                "id": str(item.id),
                "source_type": item.source_type,
                "status": item.status,
                "workflow_status": (
                    "resubmitted"
                    if item.review_status == "pending_review"
                    and QueueItemReviewThread.objects.filter(
                        queue_item=item,
                        blocking=True,
                        status=QueueItemReviewThread.STATUS_ADDRESSED,
                        deleted=False,
                    ).exists()
                    else (
                        "in_review"
                        if item.review_status == "pending_review"
                        else (
                            "needs_changes"
                            if item.review_status == "rejected"
                            else item.status
                        )
                    )
                ),
                "review_status": item.review_status,
                "order": item.order,
                "assigned_to_id": (
                    str(item.assigned_to_id) if item.assigned_to_id else None
                ),
                "assigned_to_name": (
                    item.assigned_to.name
                    if item.assigned_to_id and item.assigned_to
                    else None
                ),
                "assigned_users": [
                    {"id": str(user_id), "name": user.name if user else None}
                    for user_id, user in _queue_item_assignees(
                        item,
                        item.assignments.filter(deleted=False).select_related("user"),
                    ).items()
                ],
                "source_content": source_content,
                "source_preview": source_preview,
                "review_content": _review_content(item, queue),
                "review_notes": recording_gate.served_text(item, item.review_notes),
                "reviewed_by_name": (
                    item.reviewed_by.name if item.reviewed_by else None
                ),
                "reviewed_at": item.reviewed_at,
            },
            "queue": {
                "id": str(queue.id),
                "name": queue.name,
                "status": queue.status,
                "instructions": queue.instructions,
            },
            "labels": QueueLabelDetailSerializer(labels, many=True).data,
            "annotations": ScoreSerializer(served_scores, many=True).data,
            "review_comments": review_comments,
            "review_threads": review_threads,
            "existing_notes": recording_gate.served_text(
                item, instance.get("existing_notes", "")
            ),
            "span_notes": span_notes,
            "span_notes_source_id": instance.get("span_notes_source_id"),
            "progress": progress,
            "next_item_id": instance.get("next_item_id"),
            "prev_item_id": instance.get("prev_item_id"),
        }


class AutomationRuleSerializer(serializers.ModelSerializer):
    sampling_rate = serializers.FloatField(min_value=0, max_value=100, required=False)
    dataset = serializers.UUIDField(
        source="dataset_id", required=False, allow_null=True
    )
    column_span_mapping = serializers.JSONField(required=False)
    webhook_url = WebhookURLField(required=False, allow_blank=True, max_length=2048)
    # Write-only: the stored value is encrypted at rest and never returned.
    webhook_secret = serializers.CharField(
        required=False,
        allow_blank=True,
        write_only=True,
        trim_whitespace=False,
        max_length=256,
    )
    has_webhook_secret = serializers.SerializerMethodField()
    action_config = serializers.JSONField(required=False)

    created_by_name = serializers.CharField(
        source="created_by.name", read_only=True, default=None
    )
    conditions = AutomationRuleConditionsSerializer(required=False)

    class Meta:
        model = AutomationRule
        fields = [
            "id",
            "name",
            "queue",
            "source_type",
            "conditions",
            "enabled",
            "trigger_frequency",
            "organization",
            "created_by",
            "created_by_name",
            "last_triggered_at",
            "trigger_count",
            "routed_count",
            "destination",
            "dataset",
            "project",
            "sampling_rate",
            "column_span_mapping",
            "webhook_url",
            "webhook_secret",
            "has_webhook_secret",
            "action_config",
            "created_at",
        ]
        read_only_fields = [
            "organization",
            "created_by",
            "queue",
            "trigger_count",
            "routed_count",
            "last_triggered_at",
            "project",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.webhook_url:
            from model_hub.services.automation_destinations import (
                project_actor,
                rule_actor,
            )
            from tracer.models.monitor import mask_delivery_credential

            # Only who may save this rule reads its webhook address in full, by
            # the checks saving makes, so a form never sends a masked one back.
            user = getattr(self.context.get("request"), "user", None)
            if not (
                rule_actor(instance, user) and project_actor(instance.project, user)
            ):
                data["webhook_url"] = mask_delivery_credential(instance.webhook_url)
        return data

    def update(self, instance, validated_data):
        destination = validated_data.get("destination", instance.destination)
        if destination != instance.destination:
            AutomationRuleReceipt.objects.filter(rule=instance).delete()
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save(update_fields=[*validated_data.keys(), "updated_at"])
        instance.refresh_from_db(
            fields=["trigger_count", "routed_count", "last_triggered_at"]
        )
        return instance

    def refuse_items_for_pairwise_queue(self, queue, attrs):
        """A rule finds single items, and nothing says which two make a pair, so
        it cannot fill a pairwise queue. One stored before may still be renamed
        or switched off."""
        destination = attrs.get(
            "destination", getattr(self.instance, "destination", "queue")
        )
        routes_now = (
            self.instance is None
            or attrs.get("enabled")
            or not {"destination", "queue"}.isdisjoint(attrs)
        )
        if destination == "queue" and routes_now and is_pairwise_queue(queue):
            raise serializers.ValidationError(
                {"destination": PAIRWISE_SINGLE_ITEM_ERROR}
            )

    def get_has_webhook_secret(self, obj) -> bool:
        return bool(getattr(obj, "webhook_secret", ""))

    def validate_webhook_url(self, value):
        from tracer.models.monitor import mask_delivery_credential

        # The shortened address stands for the saved one and never replaces it.
        stored = getattr(self.instance, "webhook_url", "")
        if value and stored and value == mask_delivery_credential(stored):
            return stored
        return value

    def validate_sampling_rate(self, value):
        import math

        if not math.isfinite(value):
            raise serializers.ValidationError(
                "Sampling rate must be between 0 and 100."
            )
        return value

    def _validate_action(self, attrs, destination, source_type):
        """Normalize webhook/add_tags options; reject them on other actions."""
        from model_hub.services import automation_actions as actions

        instance = self.instance
        same = instance is not None and instance.destination == destination
        if (
            destination != "dataset"
            and instance is not None
            and (instance.dataset_id or instance.column_span_mapping)
        ):
            attrs["dataset_id"] = None
            attrs["column_span_mapping"] = []
        if destination != "webhook":
            if attrs.get("webhook_url") or attrs.get("webhook_secret"):
                raise serializers.ValidationError(
                    {"webhook_url": "Webhook settings require a webhook action."}
                )
            if instance is not None and (
                instance.webhook_url or instance.webhook_secret
            ):
                attrs["webhook_url"] = ""
                attrs["webhook_secret"] = ""
        if destination not in ("webhook", "add_tags"):
            if attrs.get("action_config"):
                raise serializers.ValidationError(
                    {
                        "action_config": "Action options require a webhook or add-tags action."
                    }
                )
            if instance is not None and instance.action_config:
                attrs["action_config"] = {}
            return
        if source_type not in ("trace", "observation_span") or (
            destination == "add_tags" and source_type != "trace"
        ):
            raise serializers.ValidationError(
                {
                    "source_type": "Tags can only be added to traces; webhooks need traces or spans."
                }
            )
        if "action_config" in attrs:
            config = attrs["action_config"]
        else:
            config = instance.action_config if (same and instance is not None) else {}
        if not isinstance(config, dict):
            raise serializers.ValidationError({"action_config": "Must be an object."})
        if destination == "add_tags":
            if set(config) - {"tags"}:
                raise serializers.ValidationError(
                    {"action_config": "Only tags are supported."}
                )
            raw = config.get("tags")
            if not isinstance(raw, list) or not raw or len(raw) > actions.MAX_TAGS:
                raise serializers.ValidationError(
                    {"action_config": f"Add between 1 and {actions.MAX_TAGS} tags."}
                )
            tags = []
            for tag in raw:
                name = tag.strip() if isinstance(tag, str) else ""
                if not name or len(name) > actions.MAX_TAG_LENGTH:
                    raise serializers.ValidationError(
                        {
                            "action_config": f"Tags must be 1-{actions.MAX_TAG_LENGTH} characters."
                        }
                    )
                if name not in tags:
                    tags.append(name)
            attrs["action_config"] = {"tags": tags}
            return
        if set(config) - {"include_io", "rate_limit_per_hour"}:
            raise serializers.ValidationError(
                {
                    "action_config": "Only include_io and rate_limit_per_hour are supported."
                }
            )
        include_io = config.get("include_io", False)
        limit = config.get("rate_limit_per_hour", actions.DEFAULT_RATE_LIMIT_PER_HOUR)
        if not isinstance(include_io, bool):
            raise serializers.ValidationError(
                {"action_config": "include_io must be a boolean."}
            )
        if type(limit) is not int or not 1 <= limit <= actions.MAX_RATE_LIMIT_PER_HOUR:
            raise serializers.ValidationError(
                {
                    "action_config": f"rate_limit_per_hour must be 1-{actions.MAX_RATE_LIMIT_PER_HOUR}."
                }
            )
        attrs["action_config"] = {
            "include_io": include_io,
            "rate_limit_per_hour": limit,
        }
        url = attrs.get(
            "webhook_url",
            instance.webhook_url if (same and instance is not None) else "",
        )
        if not url:
            raise serializers.ValidationError(
                {"webhook_url": "A public https URL is required."}
            )
        secret = attrs.pop("webhook_secret", "")
        if secret:
            if len(secret) < 16:
                raise serializers.ValidationError(
                    {
                        "webhook_secret": "Use a signing secret of at least 16 characters."
                    }
                )
            attrs["webhook_secret"] = actions.encrypt_secret(secret)
        elif not (same and instance is not None and instance.webhook_secret):
            raise serializers.ValidationError(
                {"webhook_secret": "A signing secret is required."}
            )

    def validate_conditions(self, value):
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError("conditions must be an object.")
        if "filters" in value:
            raise serializers.ValidationError(
                "Use conditions.filter with the canonical filter list."
            )

        conditions = dict(value)
        scope = conditions.get("scope")
        if scope is not None:
            conditions["scope"] = {
                key: str(item) if isinstance(item, uuid.UUID) else item
                for key, item in dict(scope).items()
            }
        return conditions

    def _resolve_destination_scope(self):
        """Return ``(organization_id, workspace)`` for the rule's destination queue."""
        queue = self.context.get("queue")
        if queue is None and self.instance is not None:
            queue = getattr(self.instance, "queue", None)

        request = self.context.get("request")
        request_org = (
            getattr(request, "organization", None)
            or getattr(getattr(request, "user", None), "organization", None)
            if request is not None
            else None
        )
        request_workspace = (
            getattr(request, "workspace", None) if request is not None else None
        )

        if queue is None:
            view = self.context.get("view")
            queue_id = getattr(view, "kwargs", {}).get("queue_id") if view else None
            if queue_id is not None:
                if request_org is None:
                    return None, None
                try:
                    queue_uuid = uuid.UUID(str(queue_id))
                except (TypeError, ValueError):
                    return None, None
                queue = (
                    AnnotationQueue.objects.select_related("workspace")
                    .filter(pk=queue_uuid, organization=request_org, deleted=False)
                    .first()
                )
                if queue is None:
                    return None, None

        if queue is not None:
            org_id = getattr(queue, "organization_id", None)
            workspace = (
                queue.workspace if getattr(queue, "workspace_id", None) else None
            )
            if workspace is None and request_workspace is not None:
                ws_org_id = getattr(request_workspace, "organization_id", None)
                if (
                    org_id is not None
                    and ws_org_id is not None
                    and str(ws_org_id) == str(org_id)
                ):
                    workspace = request_workspace
            return org_id, workspace

        if request_org is not None:
            return getattr(request_org, "pk", None), request_workspace
        return None, None

    def _validate_scope_dataset(self, conditions):
        scope = (conditions or {}).get("scope")
        if not isinstance(scope, dict):
            return
        dataset_id = scope.get("dataset_id")
        if not dataset_id:
            return

        from model_hub.utils.annotation_queue_helpers import (
            AUTOMATION_RULE_DATASET_SCOPE_ERROR,
            dataset_in_queue_scope,
        )

        organization_id, workspace = self._resolve_destination_scope()
        if not dataset_in_queue_scope(
            dataset_id,
            organization_id=organization_id,
            workspace=workspace,
        ):
            raise serializers.ValidationError(
                {"conditions": AUTOMATION_RULE_DATASET_SCOPE_ERROR}
            )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        disable_only = (
            self.instance is not None
            and attrs.get("enabled") is False
            and set(attrs) <= {"enabled"}
        )
        # Switching a rule off never waits for its dataset or project to exist.
        if disable_only:
            return attrs
        source_type = attrs.get(
            "source_type", getattr(self.instance, "source_type", None)
        )
        conditions = attrs.get("conditions")
        if not conditions and self.instance is not None:
            conditions = self.instance.conditions or {}
        conditions = conditions or {}

        request = self.context.get("request")
        queue = attrs.get("queue", getattr(self.instance, "queue", None))
        project = self.context.get("project") or getattr(self.instance, "project", None)
        if project:
            scope = conditions.get("scope") or {}
            if scope.get("project_id") and str(scope["project_id"]) != str(project.pk):
                raise serializers.ValidationError(
                    {"conditions": "Source must match the rule's project."}
                )
            conditions = {
                **conditions,
                "scope": {**scope, "project_id": str(project.pk)},
            }
            attrs["conditions"] = conditions
            attrs["project"] = project
            if self.instance is None:
                attrs.setdefault("trigger_frequency", "hourly")

        destination = attrs.get(
            "destination", getattr(self.instance, "destination", "queue")
        )
        self._validate_action(attrs, destination, source_type)

        if destination in ("webhook", "add_tags"):
            from django.core.exceptions import ValidationError as DjangoValidationError

            from model_hub.services.automation_destinations import resolve_project_scope

            if attrs.get("dataset_id") or attrs.get("column_span_mapping"):
                raise serializers.ValidationError(
                    {"destination": "Dataset mapping requires a dataset destination."}
                )
            if disable_only:
                return attrs
            req_user = getattr(request, "user", None)
            organization = getattr(request, "organization", None) or getattr(
                req_user, "organization", None
            )
            candidate = AutomationRule(
                queue=queue,
                project=project or getattr(self.instance, "project", None),
                organization=organization,
                source_type=source_type,
                conditions=conditions,
                destination=destination,
            )
            try:
                source_project, _ = resolve_project_scope(candidate, req_user)
            except (ValueError, TypeError, DjangoValidationError):
                raise serializers.ValidationError(  # noqa: B904
                    {"destination": "Choose an accessible project in this workspace."}
                )
            attrs["project"] = source_project
            return attrs

        if destination == "dataset":
            if disable_only:
                return attrs
            from django.core.exceptions import ValidationError as DjangoValidationError

            from model_hub.services.automation_destinations import (
                resolve_destination_scope,
            )

            req_user = getattr(request, "user", None)
            organization = getattr(request, "organization", None) or getattr(
                req_user, "organization", None
            )
            candidate = AutomationRule(
                queue=queue,
                project=project or getattr(self.instance, "project", None),
                organization=organization,
                source_type=source_type,
                conditions=conditions,
                destination=destination,
                dataset_id=attrs.get(
                    "dataset_id", getattr(self.instance, "dataset_id", None)
                ),
                column_span_mapping=attrs.get(
                    "column_span_mapping",
                    getattr(self.instance, "column_span_mapping", []),
                ),
            )
            try:
                source_project, _, _ = resolve_destination_scope(candidate, req_user)
            except (ValueError, TypeError, DjangoValidationError):
                raise serializers.ValidationError(  # noqa: B904
                    {
                        "destination": "Choose an accessible project and dataset in this workspace and map its columns to span input/output."
                    }
                )
            attrs["project"] = source_project
            return attrs

        if attrs.get("dataset_id") or attrs.get("column_span_mapping"):
            raise serializers.ValidationError(
                {"destination": "Dataset mapping requires a dataset destination."}
            )

        rules = (conditions or {}).get("rules") or []
        if rules and source_type in FIELD_MAPPING:
            valid_fields = set(FIELD_MAPPING[source_type])
            invalid_fields = sorted(
                {
                    rule.get("field")
                    for rule in rules
                    if rule.get("field") not in valid_fields
                }
            )
            if invalid_fields:
                raise serializers.ValidationError(
                    {
                        "conditions": (
                            "Unknown rule field(s): "
                            f"{', '.join(str(field) for field in invalid_fields)}"
                        )
                    }
                )
        scope_conditions = attrs["conditions"] if "conditions" in attrs else conditions
        should_validate_scope = (
            self.instance is None
            or "conditions" in attrs
            or (
                "source_type" in attrs
                and attrs["source_type"] != getattr(self.instance, "source_type", None)
            )
            or attrs.get("enabled") is True
        )
        if should_validate_scope:
            self._validate_scope_dataset(scope_conditions)
        return attrs
