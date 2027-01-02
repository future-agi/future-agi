"""Public, API-key management of a project's automation rules.

``GET /tracer/public/v1/projects/<project_id>/automation-rules/`` lists the
project's rules and ``GET .../<rule_id>/`` reads one; both take an
``observe:read`` or full key whose person can write to the project's workspace,
as the app's rule routes require. A rule routes a filtered, sampled slice of the
project's traces or spans to an annotation queue or a dataset. ``POST
.../<rule_id>/enable/`` and ``.../disable/`` switch a rule on and off. Creating,
editing and deleting a rule stay in the app.

A switch needs a full key whose person may change the rule in the app: someone
who can write to the project's workspace and, for a rule attached to a queue, a
manager of that queue (``ProjectAutomationRuleViewSet``). Enable re-runs, under
the rule's row lock, what the app checks before it saves an enabled rule: its
serializer's validation of the stored rule (the destination dataset and its
column mapping, the queue binding, the source scope), the run-time check that
the queue is still live, and the optional rule entitlement. Any of them failing
answers 400 with the app's message and writes nothing. Disable checks nothing,
so a rule whose destination is gone can always be stopped; when the queue of
a queue rule was deleted, the queue manager check (which no one can pass on a
deleted queue) is skipped and a workspace writer may switch the rule off. A
switch that changes nothing answers 200 unchanged. The app writes no audit row
for a rule change, so neither does this API.

Switches spend their own budget
(``TRACER_PUBLIC_AUTOMATION_RULE_WRITE_*_THROTTLE_RATE``), apart from the reads.

A webhook rule is listed with its destination only: the URL, the signing secret
and the action options are never returned. A rule of another project, or a
missing or deleted one, answers 404 with one body.
"""

from __future__ import annotations

from typing import Any as _Any

import structlog
from django.db import transaction
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from model_hub.utils import annotation_queue_helpers as queue_helpers
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.serializers.public_automation_rules import (
    PublicAutomationRuleDetailQuerySerializer,
    PublicAutomationRuleDisableRequestSerializer,
    PublicAutomationRuleEnableRequestSerializer,
    PublicAutomationRuleListQuerySerializer,
    PublicAutomationRuleListResponseSerializer,
    PublicAutomationRuleResponseSerializer,
)
from tracer.services.public_query.automation_rules import (
    get_rule,
    list_rules,
    project_rules,
    rule_record,
    safe_rule_select_related,
)
from tracer.views.public_query import (
    _LIST_ERRORS,
    PublicApiWriteScope,
    PublicQueryThrottle,
    _first_message,
    _project_before_validation,
    _PublicQueryView,
)

try:
    from model_hub.services.automation_destinations import project_actor
except ImportError:
    from django.contrib.auth import get_user_model as _get_user_model

    def project_actor(project, user):
        if user is None or not getattr(user, "pk", None):
            return None
        actor = _get_user_model().objects.filter(pk=user.pk, is_active=True).first()
        workspace = getattr(project, "workspace", None)
        if actor and workspace and actor.can_write_to_workspace(workspace):
            return actor
        return None


ProjectAutomationRuleSerializer: _Any
try:
    from model_hub.views.project_automation import (
        ProjectAutomationRuleSerializer as _ProjectAutomationRuleSerializer,
    )

    ProjectAutomationRuleSerializer = _ProjectAutomationRuleSerializer
except ImportError:
    from model_hub.serializers.annotation_queues import (
        AutomationRuleSerializer as _FallbackAutomationRuleSerializer,
    )

    ProjectAutomationRuleSerializer = _FallbackAutomationRuleSerializer

logger = structlog.get_logger(__name__)

# Default budgets of enable and disable. Override with the environment
# variables (or Django settings) of the same name; a blank value keeps the
# default.
SWITCH_ORG_RATE_SETTING = "TRACER_PUBLIC_AUTOMATION_RULE_WRITE_ORG_THROTTLE_RATE"
SWITCH_KEY_RATE_SETTING = "TRACER_PUBLIC_AUTOMATION_RULE_WRITE_KEY_THROTTLE_RATE"
DEFAULT_SWITCH_ORG_RATE = "60/min"
DEFAULT_SWITCH_KEY_RATE = "30/min"
SWITCH_THROTTLE_SCOPE = "tracer_public_automation_rule_write"

# The app's refusals (model_hub/views/project_automation.py).
PROJECT_WRITE_MESSAGE = "Project automation requires workspace write access."
QUEUE_MANAGER_MESSAGE = "Only queue managers can change attached rules."

_WRITE_ERRORS = {403: ApiErrorResponseSerializer, **_LIST_ERRORS}
_WHAT = "Automation rule"


class PublicAutomationRuleWriteThrottle(PublicQueryThrottle):
    """Enable and disable spend their own budget, apart from reads.

    Each switch locks the rule row and enable re-validates the rule, so the
    default is lower than the read budget: 30 a minute per key.
    """

    scope_name = SWITCH_THROTTLE_SCOPE
    org_rate = (SWITCH_ORG_RATE_SETTING, DEFAULT_SWITCH_ORG_RATE)
    key_rate = (SWITCH_KEY_RATE_SETTING, DEFAULT_SWITCH_KEY_RATE)


_DEFAULT_AUTOMATION_RULE_SCOPE_ERROR = (
    "Automation rule queue is deleted or outside its organization workspace."
)


def _is_queue_rule_actor(queue, user) -> bool:
    actor_fn = getattr(queue_helpers, "_automation_rule_actor", None)
    if actor_fn is not None:
        return bool(actor_fn(queue, user))
    from model_hub.models.annotation_queues import annotation_queue_effective_roles
    from model_hub.models.choices import AnnotatorRole

    return AnnotatorRole.MANAGER.value in annotation_queue_effective_roles(queue, user)


def _is_queue_workspace_live(queue) -> bool:
    checker = getattr(queue_helpers, "_queue_workspace_is_live", None)
    if checker is not None:
        return bool(checker(queue))
    if not getattr(queue, "workspace_id", None):
        return True
    workspace = getattr(queue, "workspace", None)
    if workspace is None:
        return False
    return not getattr(workspace, "deleted", False) and getattr(
        workspace, "is_active", True
    )


def _role_refusal(request, project, rule) -> str | None:
    """The app's rule for changing a project rule, or None when it holds.

    ``ProjectAutomationRuleViewSet.get_project`` needs a workspace writer and
    its ``get_object`` a queue manager for a rule attached to a queue.

    The queue manager check needs a live queue: for a deleted queue the app only
    lets its managers switch the rule off or delete it. Here a workspace writer
    may still disable such a rule, and enable answers the app's run-time scope
    refusal (400) instead.
    """
    if not project_actor(project, request.user):
        return PROJECT_WRITE_MESSAGE
    if (
        rule.queue_id
        and _queue_refusal(rule) is None
        and not _is_queue_rule_actor(rule.queue, request.user)
    ):
        return QUEUE_MANAGER_MESSAGE
    return None


def _queue_refusal(rule) -> str | None:
    """The run-time scope check of a queue rule (``evaluate_rule``).

    The app's run refuses a rule whose queue was deleted, moved to another
    organization or lost its workspace; so does enable.
    """
    if not rule.queue_id:
        return None
    queue = rule.queue
    if (
        queue.deleted
        or queue.organization_id != rule.organization_id
        or not _is_queue_workspace_live(queue)
    ):
        scope_error = getattr(
            queue_helpers,
            "AUTOMATION_RULE_SCOPE_ERROR",
            _DEFAULT_AUTOMATION_RULE_SCOPE_ERROR,
        )
        return str(scope_error)
    return None


class _RuleView(_PublicQueryView):
    resource = "automation_rules"

    @staticmethod
    def _require_project_writer(request):
        """The app's gate for every rule route, reads included.

        ``ProjectAutomationRuleViewSet.get_project`` answers 403 to a caller
        who cannot write the project's workspace before it looks up a rule.
        """
        if not project_actor(request.public_project, request.user):
            raise PermissionDenied(PROJECT_WRITE_MESSAGE)


class PublicAutomationRuleListView(_RuleView):
    """``GET /tracer/public/v1/projects/<project_id>/automation-rules/``."""

    @_project_before_validation
    @validated_request(
        query_serializer=PublicAutomationRuleListQuerySerializer,
        responses={200: PublicAutomationRuleListResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_automation_rules_list",
        operation_summary="List a project's automation rules",
        operation_description=(
            "The project's automation rules, newest first: the filter, the "
            "sampling rate and the destination (an annotation queue or a "
            "dataset). A webhook rule's URL and signing secret are never "
            "returned. Page with `limit` and the returned `next_cursor`."
        ),
    )
    def get(self, request, project_id):
        self._require_project_writer(request)
        data = request.validated_query_data
        try:
            page = list_rules(
                request,
                request.public_project,
                limit=data["limit"],
                cursor=data.get("cursor"),
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._error(exc)
        return Response(
            {
                "data": page.data,
                "next_cursor": page.next_cursor,
                "has_more": page.has_more,
            }
        )


class PublicAutomationRuleDetailView(_RuleView):
    """``GET /tracer/public/v1/projects/<project_id>/automation-rules/<id>/``."""

    @_project_before_validation
    @validated_request(
        query_serializer=PublicAutomationRuleDetailQuerySerializer,
        responses={200: PublicAutomationRuleResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_automation_rules_read",
        operation_summary="Read one automation rule of a project",
        operation_description=(
            "One automation rule. A rule of another project, or a missing or "
            "deleted one, answers 404."
        ),
    )
    def get(self, request, project_id, rule_id):
        self._require_project_writer(request)
        rule = get_rule(request.public_project, rule_id)
        if rule is None:
            return self._not_found(_WHAT)
        return Response({"data": rule_record(rule)})


class _RuleSwitchView(_RuleView):
    """Enable or disable one rule.

    The project answers 404 first, then the body 400, then the rule 404, then
    the role 403, so a caller never learns that a rule exists outside its
    reach.
    """

    permission_classes = [IsAuthenticated, PublicApiWriteScope]
    throttle_classes = [PublicAutomationRuleWriteThrottle]
    enable: bool = True

    def _enable_refusal(self, request, project, rule) -> str | None:
        """What the app checks before it saves an enabled rule; never saved."""
        refusal = _queue_refusal(rule)
        if refusal:
            return refusal
        check = ProjectAutomationRuleSerializer(
            rule,
            data={"enabled": True},
            partial=True,
            context={"request": request, "project": project, "view": self},
        )
        if not check.is_valid():
            msg = _first_message(check.errors)
            return str(msg) if msg is not None else None
        entitlement_check = getattr(
            queue_helpers, "automation_rule_entitlement_check", None
        )
        # As in the app, the limit applies only when a rule is switched on.
        if entitlement_check is not None and not rule.enabled:
            entitlement = entitlement_check(rule)
            if entitlement is not None and not entitlement.allowed:
                return (
                    str(entitlement.reason) if entitlement.reason is not None else None
                )
        return None

    def _switch(self, request, project_id, rule_id):
        project = request.public_project
        read_qs = project_rules(project)
        read_rels = safe_rule_select_related("queue")
        if read_rels:
            read_qs = read_qs.select_related(*read_rels)
        rule = read_qs.filter(pk=rule_id).first()
        if rule is None:
            return self._not_found(_WHAT)
        refusal = _role_refusal(request, project, rule)
        if refusal:
            raise PermissionDenied(refusal)
        with transaction.atomic():
            locked_qs = project_rules(project).select_for_update(of=("self",))
            locked_rels = safe_rule_select_related("queue", "project")
            if locked_rels:
                locked_qs = locked_qs.select_related(*locked_rels)
            rule = locked_qs.filter(pk=rule_id).first()
            if rule is None:
                return self._not_found(_WHAT)
            # Again on the locked row: its queue may have changed meanwhile.
            refusal = _role_refusal(request, project, rule)
            if refusal:
                raise PermissionDenied(refusal)
            if self.enable:
                refusal = self._enable_refusal(request, project, rule)
                if refusal:
                    return self._gm.custom_error_response(
                        status.HTTP_400_BAD_REQUEST, refusal, code="invalid"
                    )
            if rule.enabled != self.enable:
                rule.enabled = self.enable
                rule.save(update_fields=["enabled", "updated_at"])
                api_key = getattr(request, "org_api_key", None)
                logger.info(
                    "public_automation_rule_switched",
                    rule_id=str(rule.id),
                    project_id=str(project.id),
                    enabled=self.enable,
                    api_key_id=str(api_key.pk) if api_key is not None else None,
                    user_id=str(request.user.pk),
                )
        return Response({"data": rule_record(rule)}, status=status.HTTP_200_OK)


class PublicAutomationRuleEnableView(_RuleSwitchView):
    """``POST .../automation-rules/<id>/enable/``."""

    enable = True

    @_project_before_validation
    @validated_request(
        request_serializer=PublicAutomationRuleEnableRequestSerializer,
        responses={200: PublicAutomationRuleResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_automation_rules_enable",
        operation_summary="Enable an automation rule",
        operation_description=(
            "Switches the rule on. Takes no body. The stored rule is checked "
            "as the app checks it (the destination queue or dataset must still "
            "exist in the project's workspace); a rule it would refuse answers "
            "400 and stays as it was. Enabling an enabled rule answers 200 "
            "unchanged. Needs a full key of someone who can write to the "
            "workspace and, for a queue rule, manages the queue."
        ),
    )
    def post(self, request, project_id, rule_id):
        return self._switch(request, project_id, rule_id)


class PublicAutomationRuleDisableView(_RuleSwitchView):
    """``POST .../automation-rules/<id>/disable/``."""

    enable = False

    @_project_before_validation
    @validated_request(
        request_serializer=PublicAutomationRuleDisableRequestSerializer,
        responses={200: PublicAutomationRuleResponseSerializer, **_WRITE_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_automation_rules_disable",
        operation_summary="Disable an automation rule",
        operation_description=(
            "Switches the rule off. Takes no body. Nothing is checked, so a "
            "rule whose destination is gone can still be disabled. Disabling "
            "a disabled rule answers 200 unchanged. Needs a full key of "
            "someone who can write to the workspace and, for a queue rule, "
            "manages the queue."
        ),
    )
    def post(self, request, project_id, rule_id):
        return self._switch(request, project_id, rule_id)
