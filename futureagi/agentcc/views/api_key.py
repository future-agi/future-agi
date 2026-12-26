from collections.abc import Mapping

import structlog
from django.db.models import Exists, OuterRef
from django.http import Http404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.permissions import (
    CanManageGatewayAPIKeys,
    GatewaySettingsWritePermissionMixin,
    is_gateway_admin,
)
from agentcc.serializers.api_key import (
    AgentccAPIKeyCreateSerializer,
    AgentccAPIKeyDetailResponseSerializer,
    AgentccAPIKeyDetailSerializer,
    AgentccAPIKeyEndGracePeriodResponseSerializer,
    AgentccAPIKeyListResponseSerializer,
    AgentccAPIKeyRotateSecretResponseSerializer,
    AgentccAPIKeyRotateSecretResultSerializer,
    AgentccAPIKeyRotateSecretSerializer,
    AgentccAPIKeyRotationSerializer,
    AgentccAPIKeySerializer,
    AgentccAPIKeyUpdateSerializer,
    AgentccAPIKeyWithWarningSerializer,
    key_user_membership,
)
from agentcc.services import auth_bridge
from agentcc.services.api_key_scope import scope_api_keys_for_request
from agentcc.services.auth_bridge import SecretRotationRefused
from agentcc.services.gateway_client import GatewayClientError
from model_hub.utils.workspace_scope import request_workspace_filter
from tfc.permissions.rbac import IsNotViewer
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import EmptyRequestSerializer
from tfc.utils.base_viewset import (
    BaseModelViewSetMixinWithUserOrg,
    for_request_organization,
)
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# Fields that decide what a key may reach. Only an organization Owner or Admin
# changes them, also on a key that belongs to the caller.
ADMIN_ONLY_KEY_FIELDS = frozenset(
    {"allowed_models", "allowed_providers", "metadata_enforcement", "expires_at"}
)

# A create request with either field is a rotation, and never makes a new key.
KEY_ROTATION_FIELDS = ("rotates_key_id", "revoke_rotated_key")


class AgentccAPIKeyViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    permission_classes = [IsAuthenticated, CanManageGatewayAPIKeys]
    serializer_class = AgentccAPIKeySerializer
    queryset = AgentccAPIKey.no_workspace_objects.all()
    viewer_denied_action = "manage gateway API keys"
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.action in (
            "create",
            "update",
            "partial_update",
            "destroy",
            "revoke",
            "rotate_secret",
            "end_grace_period",
            "sync",
        ):
            permissions.append(IsNotViewer())
        if self.action in (
            "create",
            "update",
            "partial_update",
            "destroy",
            "revoke",
            "rotate_secret",
            "end_grace_period",
        ):
            # A session support started for the user may not mint, change,
            # revoke or delete a gateway key. Sync takes no input: it may
            # retire, move, create or load keys, only to match stored state.
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        """The organization's API keys visible to this request's workspace.

        A key with no workspace (and no workspace-scoped project) is
        organization-level and readable from any workspace in the organization.
        A key tagged with a workspace, or linked to a workspace-scoped project,
        is readable only from that workspace. A request with no workspace
        follows the base viewset's no-workspace rule
        (``_no_workspace_read_allowed``): an organization Admin or Owner reads
        every key of the organization, and anyone else reads none.
        """
        request = getattr(self, "request", None)
        qs = AgentccAPIKey.no_workspace_objects.filter(
            deleted=False, is_platform_key=False
        )
        qs = for_request_organization(qs, request)
        qs = scope_api_keys_for_request(
            qs,
            request,
            no_workspace_read_allowed=self._no_workspace_read_allowed,
        )
        return qs.select_related("project", "user").annotate(
            user_in_organization=Exists(
                key_user_membership(OuterRef("user_id"), OuterRef("organization_id"))
            )
        )

    @swagger_auto_schema(responses={200: AgentccAPIKeyListResponseSerializer})
    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccAPIKeySerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("api_key_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    @swagger_auto_schema(responses={200: AgentccAPIKeyDetailResponseSerializer})
    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            data = AgentccAPIKeyDetailSerializer(instance).data
            return self._gm.success_response(data)
        except Http404:
            return self._gm.not_found("API key not found")
        except Exception as e:
            logger.exception("api_key_retrieve_error", error=str(e))
            return self._gm.not_found("API key not found")

    def _format_errors(self, errors):
        """Flatten serializer errors dict to a human-readable string."""
        messages = []
        for field, errs in errors.items():
            field_errors = errs if isinstance(errs, list) else [errs]
            messages.append(f"{field}: {', '.join(str(e) for e in field_errors)}")
        return "; ".join(messages)

    def create(self, request, *args, **kwargs):
        try:
            if isinstance(request.data, Mapping) and any(
                field in request.data for field in KEY_ROTATION_FIELDS
            ):
                return self._rotate_named_key(request)
            serializer = AgentccAPIKeyCreateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(self._format_errors(serializer.errors))

            data = serializer.validated_data
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")

            project = None
            if data.get("project_id"):
                project = AgentccProject.no_workspace_objects.filter(
                    request_workspace_filter(request),
                    deleted=False,
                    organization=org,
                ).get(
                    id=data["project_id"],
                )

            api_key, raw_key = auth_bridge.provision_key(
                name=data["name"],
                owner=data.get("owner", ""),
                user=request.user,
                project=project,
                models=data.get("allowed_models"),
                providers=data.get("allowed_providers"),
                metadata=data.get("metadata"),
                metadata_enforcement=data["metadata_enforcement"],
                organization=org,
                expires_at=data["expires_at"],
            )

            from accounts.models.audit_log import AuditAction, AuditScope
            from tfc.utils.audit import log_audit

            log_audit(
                organization=org,
                action=AuditAction.GATEWAY_KEY_CREATED,
                scope=AuditScope.ORGANIZATION,
                target_id=api_key.id,
                changes={"name": api_key.name},
                metadata={
                    "key_prefix": api_key.key_prefix,
                    "gateway_key_id": api_key.gateway_key_id,
                },
                actor=request.user,
            )

            result = AgentccAPIKeySerializer(api_key).data
            result["key"] = raw_key  # Only returned on creation.
            return self._gm.create_response(result)

        except AgentccProject.DoesNotExist:
            return self._gm.not_found("Project not found")
        except GatewayClientError as e:
            logger.exception("api_key_create_gateway_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("api_key_create_error", error=str(e))
            return self._gm.bad_request(str(e))

    def _rotate_named_key(self, request):
        """Give the key ``rotates_key_id`` names a new secret and end the old one.

        The key keeps its row, so its limits, tags, owner, expiry, spend and
        every budget and policy that names it stay. The old secret gets no
        grace period, and one still running from an earlier rotation ends too.
        """
        serializer = AgentccAPIKeyRotationSerializer(data=request.data)
        if not serializer.is_valid():
            return self._gm.bad_request(self._format_errors(serializer.errors))
        grace = "none"
        try:
            api_key = self.get_queryset().get(
                pk=serializer.validated_data["rotates_key_id"]
            )
            if refusal := self._refuse_rotation(request, api_key):
                return refusal
            api_key, raw_key, gateway_failed = auth_bridge.rotate_key_secret(
                api_key, grace=grace
            )
        except AgentccAPIKey.DoesNotExist:
            return self._gm.not_found("API key not found")
        except SecretRotationRefused as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("api_key_rotate_error", error=str(e))
            return self._gm.bad_request(str(e))
        # The new secret is committed: as in rotate_secret, nothing below may
        # turn this into an error.
        result = dict(
            self._rotated_secret_result(
                request, api_key, raw_key, grace, gateway_failed
            )
        )
        result["rotation"] = {
            "status": "revoked",
            # The expiry is the key's own and did not change.
            "expiry_copied": True,
            "gateway_revocation_confirmed": not gateway_failed,
        }
        if gateway_failed:
            result["rotation"]["warning"] = result.get("warning", "")
        return self._gm.create_response(result)

    def _refuse_key_change(self, request, api_key, updated_fields=()):
        """Return a 403 response when the caller may not change ``api_key``.

        An organization Owner or Admin changes every key. Anyone else changes
        only a key that was created for them, and not its limits.
        """
        if is_gateway_admin(request):
            return None
        if api_key.user_id is None or api_key.user_id != request.user.pk:
            return self._gm.forbidden_response(
                "Only an organization Owner or Admin can change or revoke a "
                "gateway API key that is not yours."
            )
        if ADMIN_ONLY_KEY_FIELDS.intersection(updated_fields):
            return self._gm.forbidden_response(
                "Only an organization Owner or Admin can change a gateway API "
                "key's limits."
            )
        return None

    def _refuse_rotation(self, request, api_key):
        """Return a 403 response when the caller may not rotate ``api_key``.

        A key acts as the person it belongs to, so only that person gets a new
        secret for it. A key that belongs to no one is rotated by an
        organization Owner or Admin, who can also revoke every key.
        """
        if refusal := self._refuse_key_change(request, api_key):
            return refusal
        if api_key.user_id is None or api_key.user_id == request.user.pk:
            return None
        return self._gm.forbidden_response(
            "Only the person this key belongs to can rotate its secret. You can "
            "revoke the key and create a new one."
        )

    def update(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        try:
            api_key = self.get_object()
            if refusal := self._refuse_key_change(request, api_key):
                return refusal
            if api_key.status == AgentccAPIKey.REVOKED:
                return self._gm.bad_request("Cannot update a revoked key")

            serializer = AgentccAPIKeyUpdateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(self._format_errors(serializer.errors))

            if refusal := self._refuse_key_change(
                request, api_key, serializer.validated_data
            ):
                return refusal
            # The gateway may have ended an expired key for good, so a later
            # expiry must not show it as working again.
            if (
                "expires_at" in serializer.validated_data
                and api_key.expires_at is not None
                and api_key.expires_at <= timezone.now()
            ):
                return self._gm.bad_request(
                    "This key has expired and cannot be used again. "
                    "Create a new key instead."
                )
            if "expires_at" in serializer.validated_data:
                from agentcc.services import ee_agent_key_policy

                # An Omega EE agent key or a deployment grant has a fixed life:
                # an earlier expiry is allowed, a later one or none is not.
                if ee_agent_key_policy.extends_agent_key(
                    api_key, serializer.validated_data["expires_at"]
                ):
                    return self._gm.bad_request(ee_agent_key_policy.EXPIRY_FIXED)

            api_key = auth_bridge.update_key(api_key, **serializer.validated_data)
            org = getattr(request, "organization", None) or api_key.organization
            if org is not None:
                from accounts.models.audit_log import AuditAction, AuditScope
                from tfc.utils.audit import log_audit

                log_audit(
                    organization=org,
                    action=AuditAction.GATEWAY_KEY_UPDATED,
                    scope=AuditScope.ORGANIZATION,
                    target_id=api_key.id,
                    changes={
                        "updated_fields": sorted(serializer.validated_data.keys())
                    },
                    metadata={
                        "key_prefix": api_key.key_prefix,
                        "gateway_key_id": api_key.gateway_key_id,
                    },
                    actor=request.user,
                )
            return self._gm.success_response(AgentccAPIKeySerializer(api_key).data)

        except Http404:
            return self._gm.not_found("API key not found")
        except GatewayClientError as e:
            logger.exception("api_key_update_gateway_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("api_key_update_error", error=str(e))
            return self._gm.bad_request(str(e))

    def destroy(self, request, *args, **kwargs):
        # The gateway revokes the key first; if it cannot, the key is kept.
        try:
            api_key = self.get_object()
            if refusal := self._refuse_key_change(request, api_key):
                return refusal
            auth_bridge.retire_key(api_key)
        except Http404:
            return self._gm.not_found("API key not found")
        except GatewayClientError as e:
            logger.exception("api_key_destroy_gateway_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def revoke(self, request, pk=None):
        try:
            api_key = self.get_object()
            if refusal := self._refuse_key_change(request, api_key):
                return refusal
            api_key, gateway_failed = auth_bridge.revoke_key(api_key)
            org = getattr(request, "organization", None) or api_key.organization
            if org is not None:
                from accounts.models.audit_log import AuditAction, AuditScope
                from tfc.utils.audit import log_audit

                log_audit(
                    organization=org,
                    action=AuditAction.GATEWAY_KEY_REVOKED,
                    scope=AuditScope.ORGANIZATION,
                    target_id=api_key.id,
                    changes={"status": api_key.status},
                    metadata={
                        "key_prefix": api_key.key_prefix,
                        "gateway_key_id": api_key.gateway_key_id,
                        "gateway_failed": gateway_failed,
                    },
                    actor=request.user,
                )
            data = AgentccAPIKeySerializer(api_key).data
            if gateway_failed:
                data["warning"] = (
                    "Key revoked locally but the gateway could not be reached. "
                    "The gateway will be updated on next sync."
                )
            return self._gm.success_response(data)
        except Http404:
            return self._gm.not_found("API key not found")
        except Exception as e:
            logger.exception("api_key_revoke_error", error=str(e))
            return self._gm.bad_request(str(e))

    @validated_request(
        AgentccAPIKeyRotateSecretSerializer,
        responses={200: AgentccAPIKeyRotateSecretResponseSerializer},
    )
    @action(detail=True, methods=["post"], url_path="rotate-secret")
    def rotate_secret(self, request, pk=None):
        """Replace the key's secret in place (TH-14033).

        The key keeps its ID, name, budget, models, providers and limits. The
        new secret is in this response only. The old secret keeps working for
        the grace period chosen (24 hours by default).
        """
        try:
            api_key = self.get_object()
            if refusal := self._refuse_rotation(request, api_key):
                return refusal
            grace = request.validated_data["grace_period"]
            api_key, raw_key, gateway_failed = auth_bridge.rotate_key_secret(
                api_key, grace=grace
            )
        except Http404:
            return self._gm.not_found("API key not found")
        except SecretRotationRefused as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("api_key_rotate_secret_error", error=str(e))
            return self._gm.bad_request(str(e))
        # The new secret is committed. From here on, nothing may turn this
        # into an error: the secret would be lost, and rotating again to
        # recover would end the secret every app still uses.
        return self._gm.success_response(
            self._rotated_secret_result(
                request, api_key, raw_key, grace, gateway_failed
            )
        )

    def _rotated_secret_result(self, request, api_key, raw_key, grace, gateway_failed):
        try:
            self._audit_secret_event(
                request,
                api_key,
                "GATEWAY_KEY_SECRET_ROTATED",
                {"grace_period": grace, "gateway_failed": gateway_failed},
            )
        except Exception as e:
            logger.exception("api_key_rotate_secret_audit_error", error=str(e))
        warning = (
            "Secret rotated, but the gateway could not be reached. The "
            "gateway accepts the new secret after its next sync."
            if gateway_failed
            else ""
        )
        context = {"raw_key": raw_key, "grace_period": grace, "warning": warning}
        try:
            return AgentccAPIKeyRotateSecretResultSerializer(
                api_key, context=context
            ).data
        except Exception as e:
            logger.exception("api_key_rotate_secret_serialize_error", error=str(e))
            result = {
                "id": str(api_key.id),
                "key": raw_key,
                "status": api_key.status,
                "grace_period": grace,
                "key_prefix": api_key.key_prefix,
            }
            if warning:
                result["warning"] = warning
            return result

    @validated_request(
        EmptyRequestSerializer,
        responses={200: AgentccAPIKeyEndGracePeriodResponseSerializer},
    )
    @action(detail=True, methods=["post"], url_path="end-grace-period")
    def end_grace_period(self, request, pk=None):
        """Stop the previous secret now, before its grace period runs out."""
        try:
            api_key = self.get_object()
            if refusal := self._refuse_key_change(request, api_key):
                return refusal
            api_key, gateway_failed = auth_bridge.end_previous_secret(api_key)
        except Http404:
            return self._gm.not_found("API key not found")
        except SecretRotationRefused as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception("api_key_end_grace_period_error", error=str(e))
            return self._gm.bad_request(str(e))
        # Committed: an audit failure must not report the change as refused.
        try:
            self._audit_secret_event(
                request,
                api_key,
                "GATEWAY_KEY_SECRET_GRACE_ENDED",
                {"gateway_failed": gateway_failed},
            )
        except Exception as e:
            logger.exception("api_key_end_grace_period_audit_error", error=str(e))
        warning = (
            "Grace period ended, but the gateway could not be reached. "
            "The previous secret stops working after the gateway's next sync."
            if gateway_failed
            else ""
        )
        data = AgentccAPIKeyWithWarningSerializer(
            api_key, context={"warning": warning}
        ).data
        return self._gm.success_response(data)

    def _audit_secret_event(self, request, api_key, action, extra):
        """Audit a rotation event: who acted, the key and the grace expiry.

        Never a secret or a secret's hash.
        """
        from accounts.models.audit_log import AuditAction, AuditScope
        from tfc.utils.audit import log_audit

        org = getattr(request, "organization", None) or api_key.organization
        if org is None:
            return
        org_api_key = getattr(request, "org_api_key", None)
        actor_metadata = (
            {"actor_type": "api_key", "actor_api_key_id": str(org_api_key.pk)}
            if org_api_key is not None
            else {"actor_type": "user"}
        )
        expires_at = api_key.previous_key_expires_at
        log_audit(
            organization=org,
            action=getattr(AuditAction, action),
            scope=AuditScope.ORGANIZATION,
            target_id=api_key.id,
            changes={
                "previous_key_expires_at": (
                    expires_at.isoformat() if expires_at else None
                )
            },
            metadata={
                "key_prefix": api_key.key_prefix,
                "previous_key_prefix": api_key.previous_key_prefix,
                "gateway_key_id": api_key.gateway_key_id,
                **actor_metadata,
                **extra,
            },
            actor=request.user,
        )

    @action(detail=False, methods=["post"])
    def sync(self, request):
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            count = auth_bridge.sync_keys(org=org)
            return self._gm.success_response({"synced": count})
        except GatewayClientError as e:
            logger.exception("api_key_sync_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("api_key_sync_error", error=str(e))
            return self._gm.bad_request(str(e))
