from collections.abc import Callable

import structlog
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.status import HTTP_400_BAD_REQUEST
from rest_framework.viewsets import ModelViewSet

from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.permissions import GatewayAdminActionsMixin
from agentcc.serializers.guardrail_policy import (
    SCOPED_POLICY_NOT_SUPPORTED,
    SCOPED_POLICY_NOT_SUPPORTED_MESSAGE,
    AgentccGuardrailPolicyReadSerializer,
    AgentccGuardrailPolicySerializer,
)
from agentcc.services.config_outcomes import mcp_credential_placement_refused_response
from agentcc.services.config_push import MCPCredentialPlacementRefused
from agentcc.services.guardrail_credentials import log_config_rejected
from agentcc.services.guardrail_sync import sync_guardrail_policies
from agentcc.services.org_config_writer import lock_org
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_GATEWAY_SYNC_WARNING = "Gateway policy sync failed. The gateway's policy configuration is not confirmed. POST /agentcc/guardrail-policies/sync/ merges the organization's active global policies into its active gateway config and pushes that config again; without an active gateway config it pushes nothing."
# Another organization's policy, a deleted one and an unknown id answer the
# same 404 on every action, as retrieve always did. update, destroy and apply
# used to catch get_object's Http404 in their broad except and answer 400
# with the model's name (release round 6B, fix (d)).
_NOT_FOUND = "Guardrail policy not found"


class AgentccGuardrailPolicyViewSet(
    GatewayAdminActionsMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """CRUD for reusable guardrail policies. Org-scoped.

    A policy's checks are merged into the org config and pushed to the
    gateway (``sync_guardrail_policies``), so every write is an org Owner's
    or Admin's, as every other gateway config write is; every member keeps
    read access. Every policy is global: it runs for every key of the
    organization. Key and project scope are not supported.
    """

    permission_classes = [IsAuthenticated]
    gateway_admin_actions = frozenset(
        {"create", "update", "partial_update", "destroy", "apply", "sync"}
    )
    serializer_class = AgentccGuardrailPolicySerializer
    queryset = AgentccGuardrailPolicy.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_serializer_class(self):
        # DRF and schema generation use the same serializer per action. Reads
        # declare every stored scope (a policy an earlier release left at key
        # or project scope reads back as stored); writes accept global only,
        # and their responses declare the read representation (below).
        if self.action in ("list", "retrieve"):
            return AgentccGuardrailPolicyReadSerializer
        return AgentccGuardrailPolicySerializer

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccGuardrailPolicyReadSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("guardrail_policy_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(
                AgentccGuardrailPolicyReadSerializer(instance).data
            )
        except Exception as e:
            logger.exception("guardrail_policy_retrieve_error", error=str(e))
            return self._gm.not_found(_NOT_FOUND)

    def _serializer_context(self, request, org):
        from agentcc.services.outbound_settings import Lookups

        return {
            "request": request,
            "organization": org,
            "outbound_lookups": Lookups(
                organization=org,
                account=getattr(request, "user", None),
            ),
        }

    @swagger_auto_schema(responses={201: AgentccGuardrailPolicyReadSerializer})
    def create(self, request, *args, **kwargs):
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            serializer = AgentccGuardrailPolicySerializer(
                data=request.data, context=self._serializer_context(request, org)
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            with transaction.atomic():
                lock_org(org.pk)
                scope = serializer.validated_data.get(
                    "scope", AgentccGuardrailPolicy.SCOPE_GLOBAL
                )
                save_kwargs = {"organization": org}
                if scope == AgentccGuardrailPolicy.SCOPE_KEY:
                    save_kwargs["runs_on_gateway"] = True
                policy = serializer.save(**save_kwargs)
                synced = self._sync(org)

            data = AgentccGuardrailPolicyReadSerializer(policy).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except MCPCredentialPlacementRefused as e:
            log_config_rejected("guardrail_policy_create_rejected", org, e)
            return mcp_credential_placement_refused_response(self._gm, e)
        except Exception as e:
            logger.exception("guardrail_policy_create_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(responses={200: AgentccGuardrailPolicyReadSerializer})
    def update(self, request, *args, **kwargs):
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.not_found(_NOT_FOUND)
            with transaction.atomic():
                lock_org(org.pk)
                instance = self.get_object()
                serializer = AgentccGuardrailPolicySerializer(
                    instance,
                    data=request.data,
                    partial=kwargs.get("partial", False),
                    context=self._serializer_context(request, org),
                )
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)
                scope = serializer.validated_data.get("scope", instance.scope)
                save_kwargs = {}
                if scope == AgentccGuardrailPolicy.SCOPE_KEY:
                    save_kwargs["runs_on_gateway"] = True
                policy = serializer.save(**save_kwargs)
                synced = self._sync(org)

            data = AgentccGuardrailPolicyReadSerializer(policy).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Http404:
            return self._gm.not_found(_NOT_FOUND)
        except MCPCredentialPlacementRefused as e:
            log_config_rejected("guardrail_policy_update_rejected", org, e)
            return mcp_credential_placement_refused_response(self._gm, e)
        except Exception as e:
            logger.exception("guardrail_policy_update_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(responses={200: AgentccGuardrailPolicyReadSerializer})
    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.not_found(_NOT_FOUND)
            with transaction.atomic():
                lock_org(org.pk)
                instance = self.get_object()
                instance.deleted = True
                instance.deleted_at = timezone.now()
                instance.save(update_fields=["deleted", "deleted_at", "updated_at"])
                synced = self._sync(org)

            data = {"deleted": True, "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Http404:
            return self._gm.not_found(_NOT_FOUND)
        except MCPCredentialPlacementRefused as e:
            log_config_rejected("guardrail_policy_delete_rejected", org, e)
            return mcp_credential_placement_refused_response(self._gm, e)
        except Exception as e:
            logger.exception("guardrail_policy_delete_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=True, methods=["post"])
    def apply(self, request, pk=None):
        """Apply a guardrail policy to specific API keys or projects."""
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            with transaction.atomic():
                lock_org(org.pk)
                instance = self.get_object()
                if (
                    instance.name.startswith("__")
                    and instance.scope != AgentccGuardrailPolicy.SCOPE_KEY
                ):
                    return self._gm.bad_request(
                        "Reserved policies cannot be reassigned"
                    )
                key_ids = request.data.get("key_ids")
                project_ids = request.data.get("project_ids")
                if (key_ids is None) == (project_ids is None):
                    return self._gm.bad_request(
                        "Provide either key_ids or project_ids, not both"
                    )
                if key_ids is not None:
                    serializer = AgentccGuardrailPolicySerializer(
                        instance,
                        data={"scope": "key", "applied_keys": key_ids},
                        partial=True,
                        context={
                            **self._serializer_context(request, org),
                            "view": self,
                        },
                    )
                    if not serializer.is_valid():
                        return self._gm.bad_request(serializer.errors)
                    policy = serializer.save(runs_on_gateway=True)
                else:
                    if not isinstance(project_ids, list):
                        return self._gm.bad_request({"project_ids": ["Must be a list"]})
                    from agentcc.models.project import AgentccProject

                    valid_projects = {
                        str(p)
                        for p in AgentccProject.no_workspace_objects.filter(
                            id__in=project_ids, organization=org, deleted=False
                        ).values_list("id", flat=True)
                    }
                    invalid = [
                        str(p) for p in project_ids if str(p) not in valid_projects
                    ]
                    if invalid:
                        return self._gm.bad_request(
                            {
                                "project_ids": [
                                    f"Invalid or unauthorized project IDs: {invalid}"
                                ]
                            }
                        )
                    instance.applied_projects = project_ids
                    instance.applied_keys = []
                    instance.scope = "project"
                    instance.save()
                    policy = instance
                synced = self._sync(org)
            data = AgentccGuardrailPolicyReadSerializer(policy).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Http404:
            return self._gm.not_found(_NOT_FOUND)
        except MCPCredentialPlacementRefused as e:
            log_config_rejected("guardrail_policy_apply_rejected", org, e)
            return mcp_credential_placement_refused_response(self._gm, e)
        except Exception as e:
            logger.exception("guardrail_policy_apply_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["post"])
    def sync(self, request):
        """Manual trigger to resync all policies to gateway."""
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            synced = self._sync(org)
            data = {"synced": synced, "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except MCPCredentialPlacementRefused as e:
            log_config_rejected("guardrail_policy_sync_rejected", org, e)
            return mcp_credential_placement_refused_response(self._gm, e)
        except Exception as e:
            logger.exception("guardrail_policy_sync_error", error=str(e))
            return self._gm.bad_request(str(e))

    def _sync(self, org, user=None):
        """Sync policies to gateway. Returns True on success, False on failure."""
        try:
            return sync_guardrail_policies(org, user=user)
        except MCPCredentialPlacementRefused:
            raise
        except Exception as e:
            logger.warning(
                "guardrail_policy_sync_failed",
                org_id=str(org.id),
                error=str(e),
            )
            return False
