"""Project-scoped management, including rules with no annotation queue."""

from typing import Any

from django.shortcuts import get_object_or_404
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AutomationRule,
    annotation_queue_effective_roles,
)
from model_hub.models.choices import AnnotatorRole
from model_hub.serializers.annotation_queues import AutomationRuleSerializer
from model_hub.services.automation_destinations import project_actor
from model_hub.utils.annotation_queue_helpers import (
    AUTOMATION_RULE_DISABLED_ERROR,
    automation_rule_entitlement_check,
    evaluate_rule,
)
from model_hub.views.annotation_queues import AutomationRulePagination
from tfc.utils.tenant_scope import scope_to_caller
from tracer.models.project import Project


class ProjectAutomationRuleSerializer(AutomationRuleSerializer):
    queue = serializers.PrimaryKeyRelatedField(
        queryset=AnnotationQueue.no_workspace_objects.none(),
        required=False,
        allow_null=True,
    )

    class Meta(AutomationRuleSerializer.Meta):
        read_only_fields = [
            field
            for field in AutomationRuleSerializer.Meta.read_only_fields
            if field != "queue"
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        queue_field: Any = self.fields["queue"]
        queue_field.queryset = scope_to_caller(
            AnnotationQueue.no_workspace_objects.filter(deleted=False),
            self.context.get("request"),
        )

    def validate(self, attrs):
        # Switching a rule off never waits for its dataset or queue to exist.
        if self.instance is not None and attrs == {"enabled": False}:
            return attrs
        source_type = attrs.get(
            "source_type", getattr(self.instance, "source_type", None)
        )
        if source_type not in ("trace", "observation_span"):
            raise serializers.ValidationError(
                {"source_type": "Project rules select traces or spans."}
            )
        attrs = super().validate(attrs)
        queue = attrs.get("queue", getattr(self.instance, "queue", None))
        destination = attrs.get(
            "destination", getattr(self.instance, "destination", "queue")
        )
        if destination == "queue" and not queue:
            raise serializers.ValidationError({"queue": "Choose an annotation queue."})
        if queue:
            from model_hub.utils.annotation_queue_helpers import _automation_rule_actor

            if not _automation_rule_actor(queue, self.context["request"].user):
                raise serializers.ValidationError(
                    {"queue": "Only queue managers can attach a rule."}
                )
            project = self.context["project"]
            if (
                not queue.is_default
                and queue.project_id
                and queue.project_id != project.pk
            ):
                raise serializers.ValidationError(
                    {"queue": "Queue must belong to the source project."}
                )
            self.refuse_items_for_pairwise_queue(queue, attrs)
        return attrs


class ProjectAutomationRuleViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = ProjectAutomationRuleSerializer
    pagination_class = AutomationRulePagination
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

    def get_project(self):
        if not hasattr(self, "_project"):
            self._project = get_object_or_404(
                scope_to_caller(
                    Project.no_workspace_objects.filter(deleted=False), self.request
                ),
                pk=self.kwargs["project_id"],
            )
            if not project_actor(self._project, self.request.user):
                raise PermissionDenied(
                    "Project automation requires workspace write access."
                )
        return self._project

    def get_queryset(self):
        project = self.get_project()
        return (
            scope_to_caller(
                AutomationRule.no_workspace_objects.filter(
                    project=project, deleted=False
                ),
                self.request,
                workspace_field="project__workspace",
            )
            .select_related("created_by", "queue")
            .order_by("-created_at", "-id")
        )

    def get_object(self):
        instance = super().get_object()
        if instance.queue_id and self.request.method not in ("GET", "HEAD", "OPTIONS"):
            from model_hub.utils.annotation_queue_helpers import _automation_rule_actor

            if not _automation_rule_actor(
                instance.queue, self.request.user
            ) and not self._retires_rule_of_archived_queue(instance):
                raise PermissionDenied("Only queue managers can change attached rules.")
        return instance

    def _retires_rule_of_archived_queue(self, rule):
        """An archived queue has no actor, but its rules still count for the plan
        limit: its managers may switch them off and delete them, nothing else."""
        method = self.request.method
        return (
            rule.queue.deleted
            and (
                method == "DELETE"
                or (method == "PATCH" and self.request.data == {"enabled": False})
            )
            and AnnotatorRole.MANAGER.value
            in annotation_queue_effective_roles(rule.queue, self.request.user)
        )

    def get_serializer_context(self):
        if getattr(self, "swagger_fake_view", False):
            return super().get_serializer_context()
        return {**super().get_serializer_context(), "project": self.get_project()}

    def perform_create(self, serializer):
        project = self.get_project()
        candidate = AutomationRule(organization=project.organization)
        check = automation_rule_entitlement_check(candidate)
        if check is not None and not check.allowed:
            raise PermissionDenied(check.reason)
        serializer.save(
            project=project,
            organization=project.organization,
            created_by=self.request.user,
        )

    def perform_update(self, serializer):
        rule = serializer.instance
        # The limit applies when a rule is switched on, not to edits of one already on.
        if not rule.enabled and serializer.validated_data.get("enabled", False):
            check = automation_rule_entitlement_check(rule)
            if check is not None and not check.allowed:
                raise PermissionDenied(check.reason)
        serializer.save()

    def perform_destroy(self, instance):
        instance.deleted = True
        instance.save(update_fields=["deleted", "updated_at"])

    @action(detail=True, methods=["post"])
    def evaluate(self, request, **kwargs):
        rule = self.get_object()
        # As the scheduled run: no items from a rule its owner turned off.
        if not rule.enabled:
            return Response(
                {
                    "matched": 0,
                    "added": 0,
                    "duplicates": 0,
                    "error": AUTOMATION_RULE_DISABLED_ERROR,
                },
                status=400,
            )
        result = evaluate_rule(rule, user=request.user)
        return Response(result, status=400 if result.get("error") else 200)
