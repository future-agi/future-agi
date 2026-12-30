import copy
from collections.abc import Callable

import structlog
from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.permissions import GatewaySettingsWritePermissionMixin
from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer
from agentcc.serializers.org_config import (
    MissingEvalId,
    prepare_global_policy_eval_ids,
    prepare_key_policy_eval_ids,
)
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    OrgConfigRejected,
    lock_org_payload,
    push_org_config,
    validate_org_config,
)
from agentcc.services.guardrail_sync import (
    ActiveVersionConflictError,
    lock_org_config_writer,
    push_active_org_config,
    sync_guardrail_policies,
)
from agentcc.services.org_config_service import get_or_create_org_config
from agentcc.services.outbound_settings import Lookups
from agentcc.views.org_config import _has_enabled_protect_guardrail
from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_GATEWAY_SYNC_WARNING = GATEWAY_SYNC_WARNING


class AgentccGuardrailPolicyViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """CRUD for reusable guardrail policies. Org-scoped."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccGuardrailPolicySerializer
    queryset = AgentccGuardrailPolicy.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read guardrail policies, not change or sync them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccGuardrailPolicySerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("guardrail_policy_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(
                AgentccGuardrailPolicySerializer(instance).data
            )
        except Exception as e:
            logger.exception("guardrail_policy_retrieve_error", error=str(e))
            return self._gm.not_found("Guardrail policy not found")

    def _save_and_push(
        self, org, user, save, old_scope=None, new_scope=None, instance=None
    ):
        with transaction.atomic():
            lock_org_payload(org)
            before = None
            if instance is not None:
                # Lock the row before the config, as org-config saves do, and
                # read what ran from it: saving mutates ``instance`` in place.
                rows = AgentccGuardrailPolicy.no_workspace_objects
                before = rows.select_for_update().get(pk=instance.pk)
            policy = save()
            config = get_or_create_org_config(org)
            global_write = "global" in (old_scope, new_scope)
            if isinstance(policy, AgentccGuardrailPolicy):
                # Refuse creating or turning on a Future AGI check without a Protect
                # Template where push runs it. Only this policy's rows are
                # rewritten, and they must be stored before the sync reads them.
                saved_checks = copy.deepcopy(policy.checks)
                prepare_key_policy_eval_ids(policy, before)
                if global_write:
                    # The active config holds the org-wide checks that ran.
                    prepare_global_policy_eval_ids(
                        org.pk, policy, config.guardrails, before=before
                    )
                if policy.checks != saved_checks:
                    policy.save(update_fields=["checks", "updated_at"])
            if global_write:
                # Never push from inside the transaction. The global sync only
                # updates the active config; validation may still reject it.
                sync_guardrail_policies(org, user=user, push=False)
                config.refresh_from_db()
            validate_org_config(config)
        try:
            # Deliver the active version as read under its lock, so a newer
            # version committed after this save is what the gateway keeps.
            synced, pushed = push_active_org_config(org, push_org_config)
        except ActiveVersionConflictError:
            # The save is committed. A newer version replaced it before
            # delivery, and that version's own save delivers it.
            synced = False
        else:
            # A newer version delivered in this save's place is reported as
            # not synced; that version's own save reports its delivery.
            synced = synced and pushed == config.version
        return policy, synced

    def _serializer_context(self, request, org):
        # Every outbound address check of one save shares one deadline and
        # the lookup slots of this organization and the user who saves, and
        # each host is looked up once.
        return {
            "request": request,
            "organization": org,
            "lookups": Lookups(org, request.user),
        }

    def _response(self, policy, synced):
        data = AgentccGuardrailPolicySerializer(policy).data
        data["gateway_synced"] = synced
        if not synced:
            data["gateway_warning"] = _GATEWAY_SYNC_WARNING
        return self._gm.success_response(data)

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
            if _has_enabled_protect_guardrail(
                {"checks": serializer.validated_data.get("checks", [])}
            ):
                check_ee_feature(EEFeature.PROTECT, org_id=str(org.id))
            policy, synced = self._save_and_push(
                org,
                request.user,
                lambda: serializer.save(organization=org, runs_on_gateway=True),
                new_scope=serializer.validated_data.get("scope", "global"),
            )
            return self._response(policy, synced)
        except FeatureUnavailable:
            raise
        except MissingEvalId as e:
            return self._gm.bad_request(e.detail)
        except (OrgConfigRejected, ValidationError) as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("guardrail_policy_create_error", error=str(e))
            return self._gm.bad_request(str(e))

    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            org = getattr(request, "organization", None)
            serializer = AgentccGuardrailPolicySerializer(
                instance,
                data=request.data,
                partial=kwargs.get("partial", False),
                context=self._serializer_context(request, org),
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            if org is not None and _has_enabled_protect_guardrail(
                {"checks": serializer.validated_data.get("checks", [])}
            ):
                check_ee_feature(EEFeature.PROTECT, org_id=str(org.id))
            policy, synced = self._save_and_push(
                org,
                request.user,
                lambda: serializer.save(runs_on_gateway=True),
                old_scope=instance.scope,
                new_scope=serializer.validated_data.get("scope", instance.scope),
                instance=instance,
            )
            return self._response(policy, synced)
        except FeatureUnavailable:
            raise
        except MissingEvalId as e:
            return self._gm.bad_request(e.detail)
        except (OrgConfigRejected, ValidationError) as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("guardrail_policy_update_error", error=str(e))
            return self._gm.bad_request(str(e))

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()

            def remove():
                instance.deleted = True
                instance.deleted_at = timezone.now()
                instance.save(update_fields=["deleted", "deleted_at", "updated_at"])
                return instance

            _, synced = self._save_and_push(
                instance.organization,
                request.user,
                remove,
                old_scope=instance.scope,
                instance=instance,
            )
            data = {"deleted": True, "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except MissingEvalId as e:
            return self._gm.bad_request(e.detail)
        except (OrgConfigRejected, ValidationError) as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("guardrail_policy_delete_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=True, methods=["post"])
    def apply(self, request, pk=None):
        """Apply to dashboard key UUIDs, or persist a project-only assignment."""
        try:
            instance = self.get_object()
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            if (
                instance.name.startswith("__")
                and instance.scope != AgentccGuardrailPolicy.SCOPE_KEY
            ):
                # Apply's project branch does not use the serializer. Refuse all
                # reassignment here too, so a project hop cannot hide an org row.
                return self._gm.bad_request("Reserved policies cannot be reassigned")
            key_ids = request.data.get("key_ids")
            project_ids = request.data.get("project_ids")
            if (key_ids is None) == (project_ids is None):
                return self._gm.bad_request(
                    "Provide either key_ids or project_ids, not both"
                )
            save: Callable[[], AgentccGuardrailPolicy]
            if key_ids is not None:
                serializer = AgentccGuardrailPolicySerializer(
                    instance,
                    data={"scope": "key", "applied_keys": key_ids},
                    partial=True,
                    context={**self._serializer_context(request, org), "view": self},
                )
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)

                def save_keys():
                    return serializer.save(runs_on_gateway=True)

                save = save_keys
                new_scope = "key"
            else:
                if not isinstance(project_ids, list):
                    return self._gm.bad_request({"project_ids": ["Must be a list"]})
                # Project assignment clears the key list. Validate that transition
                # exactly as a partial update before replacing either list.
                if instance.applied_keys:
                    transition = AgentccGuardrailPolicySerializer(
                        instance,
                        data={
                            "scope": AgentccGuardrailPolicy.SCOPE_PROJECT,
                            "applied_keys": [],
                        },
                        partial=True,
                        context=self._serializer_context(request, org),
                    )
                    if not transition.is_valid():
                        return self._gm.bad_request(transition.errors)
                from agentcc.models.project import AgentccProject

                valid_projects = {
                    str(p)
                    for p in AgentccProject.no_workspace_objects.filter(
                        id__in=project_ids, organization=org, deleted=False
                    ).values_list("id", flat=True)
                }
                invalid = [str(p) for p in project_ids if str(p) not in valid_projects]
                if invalid:
                    return self._gm.bad_request(
                        {
                            "project_ids": [
                                f"Invalid or unauthorized project IDs: {invalid}"
                            ]
                        }
                    )

                def save_projects():
                    instance.applied_projects = project_ids
                    instance.applied_keys = []
                    instance.scope = "project"
                    instance.save()
                    return instance

                save = save_projects
                new_scope = "project"
            policy, synced = self._save_and_push(
                org,
                request.user,
                save,
                old_scope=instance.scope,
                new_scope=new_scope,
                instance=instance,
            )
            return self._response(policy, synced)
        except MissingEvalId as e:
            return self._gm.bad_request(e.detail)
        except (OrgConfigRejected, ValidationError) as e:
            return self._gm.bad_request(str(e))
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
            synced = self._sync(org, request.user)
            data = {"synced": True, "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except MissingEvalId as e:
            # Nothing was saved or pushed.
            return self._gm.bad_request(e.detail)
        except OrgConfigRejected as e:
            # Fixed text from validate_org_config; nothing was saved.
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("guardrail_policy_sync_error", error=str(e))
            return self._gm.bad_request(str(e))

    def _sync(self, org, user=None):
        """Sync policies to gateway. Returns True on success, False on failure."""
        try:
            with transaction.atomic():
                # Before the config row, in the order every other save uses.
                lock_org_payload(org)
                lock_org_config_writer(org)
                candidates = AgentccOrgConfig.no_workspace_objects.filter(
                    organization=org, is_active=True, deleted=False
                )
                running = candidates.select_for_update().first()
                # At READ COMMITTED a lock wait can skip a replaced active
                # version without seeing its replacement until the next read.
                while running is None and candidates.exists():
                    running = candidates.select_for_update().first()
                if running is None:
                    return False  # No active config: there is nothing to sync.
                # Validate as policy saves do: the sync replaces what the active
                # config runs with the org-wide winners. No policy is written
                # here, so pass one that runs nothing.
                nothing = AgentccGuardrailPolicy(
                    organization_id=org.pk, is_active=False
                )
                prepare_global_policy_eval_ids(org.pk, nothing, running.guardrails)
                config = sync_guardrail_policies(org, user=user, push=False)
                if config is False:
                    return False
                validate_org_config(config)
            # Never push from inside the transaction. Deliver the active version
            # under its lock so a newer version committed after this sync wins.
            try:
                synced, pushed = push_active_org_config(org, push_org_config)
            except ActiveVersionConflictError:
                synced = False
            else:
                synced = synced and pushed == config.version
            if synced:
                logger.info(
                    "guardrail_sync_success",
                    org_id=str(org.id),
                    version=config.version,
                )
            return synced
        except (MissingEvalId, OrgConfigRejected):
            raise
        except Exception as e:
            logger.warning(
                "guardrail_policy_sync_failed",
                org_id=str(org.id),
                error=str(e),
            )
            return False
