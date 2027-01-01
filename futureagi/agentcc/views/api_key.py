from collections.abc import Mapping

import structlog
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.http import Http404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from accounts.models import Organization
from accounts.permissions import RefusesSupportSession
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.permissions import (
    GATEWAY_KEY_OF_A_WORKSPACE_MESSAGE,
    GATEWAY_KEY_WORKSPACE_REQUIRED,
    GATEWAY_KEY_WORKSPACE_REQUIRED_MESSAGE,
    CanManageGatewayAPIKeys,
    GatewaySettingsWritePermissionMixin,
    IsOrgGatewayAdmin,
    active_workspace,
    is_gateway_admin,
)
from agentcc.serializers.api_key import (
    AgentccAPIKeyCreateSerializer,
    AgentccAPIKeyDetailResponseSerializer,
    AgentccAPIKeyDetailSerializer,
    AgentccAPIKeyEndGracePeriodResponseSerializer,
    AgentccAPIKeyLimitsResponseSerializer,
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
from agentcc.services import (
    auth_bridge,
    deployment_grants,
    ee_agent_key_policy,
    key_replacement,
    org_config_writer,
)
from agentcc.services.api_key_scope import scope_api_keys_for_request, workspace_of
from agentcc.services.auth_bridge import SecretRotationRefused
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.ip_allowlist import adds_ip_entries
from agentcc.services.key_budget_follow import (
    follow_key_budget_after_rename,
    follow_key_budget_on_rotation,
    key_name_budget_conflict,
    owner_budget_refusal,
    prepare_key_budget_before_rename,
)
from agentcc.services.key_metadata import (
    KEY_LIMITS,
    KEY_LIMITS_ENFORCED,
    MAX_KEY_LIMIT,
    edited_limits,
    key_allowed_ips,
    with_new_limits,
)
from agentcc.services.managed_models_default import ensure_first_org_config
from model_hub.utils.workspace_scope import request_workspace_filter
from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
from tfc.middleware.workspace_context import restored_workspace_context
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
    {
        "allowed_models",
        "allowed_providers",
        "allowed_ips",
        "metadata_enforcement",
        "expires_at",
        *KEY_LIMITS,
    }
)

# A create request with either field is a rotation, and never makes a new key.
KEY_ROTATION_FIELDS = ("rotates_key_id", "revoke_rotated_key")


def _key_field_value(api_key, field):
    if field == "allowed_ips":
        return key_allowed_ips(api_key.metadata)
    return getattr(api_key, field)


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
        if self.action == "sync":
            permissions.append(IsOrgGatewayAdmin())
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

    @swagger_auto_schema(responses={200: AgentccAPIKeyLimitsResponseSerializer})
    @action(detail=True, methods=["get"], url_path="limits")
    def limits(self, request, pk=None):
        try:
            key = self.get_object()
            payload = get_gateway_client().key_limits(
                key.gateway_key_id, org_id=str(key.organization_id)
            )
            if not isinstance(payload, dict):
                payload = {}
            payload = {**payload, "object": "gateway.limits"}
            payload.setdefault("rate_limits", {})
            payload.setdefault("budgets", [])
            payload.setdefault("credits", {})
            payload.setdefault("account_pools", [])
            return self._gm.success_response(payload)
        except Http404:
            return self._gm.not_found("API key not found")
        except GatewayClientError as e:
            return self._gm.custom_error_response(
                e.status_code or 503, e.public_message, code=e.code
            )

    def get_queryset(self):
        """The organization's API keys visible to this request's workspace.

        A key with no workspace (and no workspace-scoped project) is
        organization-level and readable from any workspace in the organization.
        A key tagged with a workspace, or linked to a workspace-scoped project,
        is readable only from that workspace. When that workspace was deleted,
        an organization Admin or Owner, and the key's own person, read a key
        that is still active from any workspace. A request with no workspace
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

    def _fold_create_settings_into_metadata(self, data):
        metadata = dict(data.get("metadata") or {})
        if data.get("log_content"):
            metadata["log_content"] = data["log_content"]
        if data.get("allowed_ips"):
            metadata["allowed_ips"] = ",".join(data["allowed_ips"])
        metadata.pop(KEY_LIMITS_ENFORCED, None)
        return with_new_limits(
            metadata,
            {
                name: str(min(int(data[name]), MAX_KEY_LIMIT))
                for name in KEY_LIMITS
                if data.get(name) is not None
            },
        )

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

            source_key = None
            rotates_key_id = data.get("rotates_key_id")
            revoke_rotated_key = bool(data.get("revoke_rotated_key"))
            given = request.data if isinstance(request.data, dict) else {}
            expiry_copied = False

            # Only a key that takes the place of an organization-wide one can be
            # made without a workspace.
            workspace = active_workspace(request)
            if workspace is None and not revoke_rotated_key:
                return self._workspace_required()

            if rotates_key_id is not None:
                source_key = self.get_queryset().get(id=rotates_key_id)
                if refusal := self._refuse_key_change(request, source_key):
                    return refusal
                if source_key.status != AgentccAPIKey.ACTIVE:
                    return self._gm.bad_request("Cannot rotate a revoked API key.")
                if (
                    source_key.expires_at is not None
                    and source_key.expires_at <= timezone.now()
                ):
                    return self._gm.bad_request("Cannot rotate an expired API key.")

                if reason := key_replacement.refusal(source_key):
                    return self._not_replaced(reason)

                # What the request does not give comes from the old key.
                kept = key_replacement.settings_of(source_key)
                data = {
                    **data,
                    **{name: kept[name] for name in kept if name not in given},
                }
                if refusal := self._refuse_key_change(
                    request,
                    source_key,
                    key_replacement.changed_limits(source_key, data),
                ):
                    return refusal
                if data["expires_at"] is None:
                    data["expires_at"] = source_key.expires_at
                # True for a key without an expiry too: the new one has none.
                expiry_copied = data["expires_at"] == source_key.expires_at

            if conflict := key_name_budget_conflict(
                org,
                data["name"],
                allow_name=source_key.name if source_key is not None else None,
            ):
                return self._gm.bad_request(conflict)
            if refusal := owner_budget_refusal(
                is_gateway_admin(request),
                org,
                old_owner=source_key.owner if source_key is not None else "",
                new_owner=data.get("owner", ""),
            ):
                return self._gm.forbidden_response(refusal)

            project = None
            if data.get("project_id"):
                project = AgentccProject.no_workspace_objects.filter(
                    request_workspace_filter(request),
                    deleted=False,
                    organization=org,
                ).get(
                    id=data["project_id"],
                )
            elif source_key is not None and "project_id" not in given:
                project = source_key.project

            # A new key belongs to the active workspace, also when it is made beside
            # a key that stays. A replacement belongs to the workspace of the key
            # that it ends, whatever project the request gives it. The replacement
            # of an organization-wide key is organization-wide too, unless the
            # request gives it a project of a workspace: then it belongs to the
            # active workspace.
            key_workspace = workspace
            if source_key is not None and revoke_rotated_key:
                key_workspace = workspace_of(source_key)
                if (
                    key_workspace is None
                    and project is not None
                    and project.workspace_id is not None
                ):
                    if workspace is None:
                        return self._workspace_required()
                    key_workspace = workspace

            # A replacement stays with the person of the key that it ends. A key
            # made beside one that stays belongs to whoever makes it.
            person = (
                source_key.user
                if source_key is not None and revoke_rotated_key
                else request.user
            )

            # A key that replaces another one may have the addresses of that key,
            # or fewer, without the Security Pack: a leaked key must stay
            # replaceable. Any other address needs the pack.
            if adds_ip_entries(
                data.get("allowed_ips"),
                key_allowed_ips(source_key.metadata) if source_key is not None else [],
            ):
                check_ee_feature(EEFeature.IP_ALLOWLIST, org_id=str(org.id))

            provision_kwargs = {
                "name": data["name"],
                "owner": data.get("owner", ""),
                "user": person,
                "project": project,
                "models": data.get("allowed_models"),
                "providers": data.get("allowed_providers"),
                "allowed_ips": data.get("allowed_ips"),
                "metadata": self._fold_create_settings_into_metadata(data),
                "metadata_enforcement": data["metadata_enforcement"],
                "organization": org,
            }
            if data.get("expires_at") is not None:
                provision_kwargs["expires_at"] = data["expires_at"]

            # The row and the gateway both take the key's workspace from the context.
            with restored_workspace_context(workspace=key_workspace):
                api_key, raw_key = auth_bridge.provision_key(**provision_kwargs)

            gateway_failed = False
            gateway_revocation_confirmed = False
            revoke_warning = None

            if source_key is not None:
                refusal = None
                replaced_key = source_key
                # The new key is live on the gateway by now. Its budget follows
                # in the transaction that ends the old key, so a failure leaves
                # the old key and its budget as they were.
                try:
                    with transaction.atomic():
                        if revoke_rotated_key:
                            replaced_key, refusal = self._end_replaced_key(
                                org, source_key
                            )
                        if refusal is None:
                            follow_key_budget_on_rotation(
                                org,
                                replaced_key,
                                api_key,
                                revoke_rotated_key=revoke_rotated_key,
                                user=request.user,
                            )
                except Exception as exc:  # noqa: BLE001 - any failure must end the new key, which no budget holds
                    logger.exception(
                        "key_budget_follow_on_rotation_failed",
                        org_id=str(org.id),
                        source_key_id=str(source_key.id),
                        key_id=str(api_key.id),
                        error_class=type(exc).__name__,
                    )
                    refusal = (
                        status.HTTP_409_CONFLICT,
                        key_replacement.BUDGET_NOT_MOVED,
                        key_replacement.BUDGET_NOT_MOVED_CODE,
                    )
                if refusal is not None:
                    return self._refuse_replacement(api_key, *refusal)
                source_key = replaced_key

            if source_key is not None and revoke_rotated_key:
                # The old key is revoked and the new secret is only in this
                # response: any failure here is the gateway missing the revoke,
                # never an error that loses the secret.
                try:
                    source_key, gateway_failed = auth_bridge.revoke_key(source_key)
                except Exception as exc:  # noqa: BLE001 - after the commit: logged, reported as gateway_failed
                    logger.exception(
                        "gateway_unreachable_on_key_rotation",
                        key_id=source_key.gateway_key_id,
                        error_class=type(exc).__name__,
                    )
                    gateway_failed = True
                gateway_revocation_confirmed = not gateway_failed
                if gateway_failed:
                    revoke_warning = (
                        "Key revoked locally but the gateway could not be reached. "
                        "The gateway will be updated on next sync."
                    )

            from accounts.models.audit_log import AuditAction, AuditScope
            from tfc.utils.audit import log_audit

            create_audit_metadata = {
                "key_prefix": api_key.key_prefix,
                "gateway_key_id": api_key.gateway_key_id,
            }
            if source_key is not None:
                create_audit_metadata["rotated_from_key_id"] = str(source_key.id)

            log_audit(
                organization=org,
                action=AuditAction.GATEWAY_KEY_CREATED,
                scope=AuditScope.ORGANIZATION,
                target_id=api_key.id,
                changes={"name": api_key.name},
                metadata=create_audit_metadata,
                actor=request.user,
            )

            if source_key is not None and revoke_rotated_key:
                log_audit(
                    organization=org,
                    action=AuditAction.GATEWAY_KEY_REVOKED,
                    scope=AuditScope.ORGANIZATION,
                    target_id=source_key.id,
                    changes={"status": source_key.status},
                    metadata={
                        "key_name": source_key.name,
                        "key_prefix": source_key.key_prefix,
                        "gateway_key_id": source_key.gateway_key_id,
                        "rotated_to_key_id": str(api_key.id),
                        "gateway_failed": gateway_failed,
                    },
                    actor=request.user,
                )

            # A new org's first key works without a switch where the
            # deployment offers Future AGI models: its first org config turns
            # them on (best effort; never fails the key).
            ensure_first_org_config(org, user=request.user)

            result = AgentccAPIKeySerializer(api_key).data
            result["key"] = raw_key  # Only returned on creation.
            if source_key is not None:
                rotation = {
                    "rotated_key_id": str(source_key.id),
                    "status": source_key.status,
                    "expiry_copied": expiry_copied,
                    "gateway_revocation_confirmed": gateway_revocation_confirmed,
                }
                if revoke_warning:
                    rotation["warning"] = revoke_warning
                result["rotation"] = rotation
            return self._gm.create_response(result)

        except AgentccAPIKey.DoesNotExist:
            return self._gm.not_found("API key not found")
        except AgentccProject.DoesNotExist:
            return self._gm.not_found("Project not found")
        except FeatureUnavailable:
            raise
        except GatewayClientError as e:
            return self._gateway_failed("api_key_create_gateway_error", e)
        except Exception as e:
            logger.exception("api_key_create_error", error=str(e))
            return self._gm.bad_request(str(e))

    def _workspace_required(self):
        return self._gm.custom_error_response(
            status.HTTP_403_FORBIDDEN,
            GATEWAY_KEY_WORKSPACE_REQUIRED_MESSAGE,
            code=GATEWAY_KEY_WORKSPACE_REQUIRED,
        )

    def _not_replaced(self, reason, code=key_replacement.REFUSED_CODE):
        return self._gm.custom_error_response(
            status.HTTP_409_CONFLICT, reason, code=code
        )

    def _refuse_replacement(
        self, new_key: AgentccAPIKey, status_code: int, reason: str, code: str | None
    ) -> Response:
        """The refusal of a replacement whose new key exists already: ends that
        key, and says so when the gateway did not confirm it."""
        try:
            ended = auth_bridge.discard_new_key(new_key)
        except Exception as exc:  # noqa: BLE001 - the refusal is answered in any case, without the secret
            logger.exception(
                "replacement_key_not_ended",
                key_id=str(new_key.id),
                gateway_key_id=new_key.gateway_key_id,
                error_class=type(exc).__name__,
            )
            ended = False
        else:
            if not ended:
                logger.error(
                    "replacement_key_end_unconfirmed",
                    key_id=str(new_key.id),
                    gateway_key_id=new_key.gateway_key_id,
                )
        if not ended:
            reason = f"{reason} {key_replacement.NEW_KEY_NOT_CONFIRMED_ENDED}"
        response: Response = self._gm.custom_error_response(
            status_code, reason, code=code
        )
        return response

    def _gateway_failed(self, event, error):
        """The answer when the gateway did not make a change.

        A gateway that is down or not ready yet is a 503: the same request works
        later. Any other refusal is a 400 with the reason of the gateway.
        """
        logger.exception(event, error=str(error))
        if error.status_code in (None, status.HTTP_503_SERVICE_UNAVAILABLE):
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "The gateway is not available right now. Try again in a moment.",
                code="gateway_unavailable",
            )
        return self._gm.bad_request(f"Gateway error: {error}")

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

    def _end_replaced_key(
        self, org: Organization, source_key: AgentccAPIKey
    ) -> tuple[AgentccAPIKey, tuple[int, str, str | None] | None]:
        """Mark the key that a new one replaces as revoked, inside the caller's
        transaction. Returns the locked key, and the status, reason and code of
        the refusal if it cannot be replaced any more."""
        # The lock of every settings change, before the key's own.
        org_config_writer.lock_org(org.pk)
        deployment_grants.lock_grant_of(source_key)
        locked = AgentccAPIKey.no_workspace_objects.select_for_update().get(
            pk=source_key.pk
        )
        if locked.deleted or locked.status != AgentccAPIKey.ACTIVE:
            return locked, (
                status.HTTP_400_BAD_REQUEST,
                "Cannot rotate a revoked API key.",
                None,
            )
        if reason := key_replacement.refusal(locked):
            return locked, (
                status.HTTP_409_CONFLICT,
                reason,
                key_replacement.REFUSED_CODE,
            )
        if key_replacement.settings_of(locked) != key_replacement.settings_of(
            source_key
        ):
            return locked, (
                status.HTTP_409_CONFLICT,
                "This key was changed while it was being replaced, so "
                "it was not replaced. Try again.",
                key_replacement.CHANGED_CODE,
            )
        locked.status = AgentccAPIKey.REVOKED
        locked.save(update_fields=["status", "updated_at"])
        deployment_grants.key_revoked(locked)
        return locked, None

    def _refuse_key_change(self, request, api_key, updated_fields=()):
        """Return a 403 response when the caller may not change ``api_key``.

        A key of a workspace is changed only from that workspace while it is
        active: an organization Owner or Admin without an active workspace
        reads it and does not change it. Otherwise an Owner or Admin changes
        every key. Anyone else needs an active workspace, and changes only a key
        that was created for them, and not its limits.
        """
        # For a request with an active workspace, get_queryset already leaves out
        # the keys of the other workspaces.
        workspace = active_workspace(request)
        if workspace is None and workspace_of(api_key) is not None:
            return self._gm.forbidden_response(GATEWAY_KEY_OF_A_WORKSPACE_MESSAGE)
        if is_gateway_admin(request):
            return None
        if workspace is None:
            return self._gm.forbidden_response(
                "Choose or join a workspace to change or revoke a gateway API key."
            )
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

    def _refuse_expiry_change(self, api_key, expires_at):
        """Return a 400 response when ``api_key`` may not take ``expires_at``."""
        # The gateway dropped the key when it expired, and may have recorded it
        # as revoked for good, so a new expiry could not bring it back.
        if api_key.expires_at is not None and api_key.expires_at <= timezone.now():
            return self._gm.bad_request(
                "This key has expired, so its expiry cannot be changed. "
                "Create a new key."
            )
        if ee_agent_key_policy.extends_agent_key(api_key, expires_at):
            return self._gm.bad_request(ee_agent_key_policy.EXPIRY_FIXED)
        return None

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

            data = serializer.validated_data
            if "metadata" in data:
                limits = edited_limits(data["metadata"], api_key.metadata)
                if refusal := self._refuse_key_change(request, api_key, limits):
                    return refusal
            if "expires_at" in data and (
                refusal := self._refuse_expiry_change(api_key, data["expires_at"])
            ):
                return refusal

            org = getattr(request, "organization", None) or api_key.organization
            if "name" in data and (
                conflict := key_name_budget_conflict(
                    org, data["name"], allow_name=api_key.name
                )
            ):
                return self._gm.bad_request(conflict)
            if "owner" in data and (
                refusal := owner_budget_refusal(
                    is_gateway_admin(request),
                    org,
                    old_owner=api_key.owner,
                    new_owner=data["owner"],
                )
            ):
                return self._gm.forbidden_response(refusal)

            # Addresses can be taken off without the Security Pack.
            if org is not None and adds_ip_entries(
                data.get("allowed_ips"), key_allowed_ips(api_key.metadata)
            ):
                check_ee_feature(EEFeature.IP_ALLOWLIST, org_id=str(org.id))

            # Read first: update_key changes api_key in place.
            before = {field: _key_field_value(api_key, field) for field in data}
            old_name = api_key.name
            moved_before = False
            if (
                "name" in data
                and (data["name"] or "").strip() != (old_name or "").strip()
            ):
                moved_before = prepare_key_budget_before_rename(
                    org, api_key, old_name, data["name"], user=request.user
                )
            api_key = auth_bridge.update_key(api_key, **data)
            if (
                not moved_before
                and "name" in data
                and (api_key.name or "").strip() != (old_name or "").strip()
            ):
                follow_key_budget_after_rename(
                    org, api_key, old_name, api_key.name, user=request.user
                )
            changed = sorted(
                field
                for field in data
                if _key_field_value(api_key, field) != before[field]
            )
            if org is not None and changed:
                from accounts.models.audit_log import AuditAction, AuditScope
                from tfc.utils.audit import log_audit

                log_audit(
                    organization=org,
                    action=AuditAction.GATEWAY_KEY_UPDATED,
                    scope=AuditScope.ORGANIZATION,
                    target_id=api_key.id,
                    changes={"updated_fields": changed},
                    metadata={
                        "key_name": api_key.name,
                        "key_prefix": api_key.key_prefix,
                        "gateway_key_id": api_key.gateway_key_id,
                    },
                    actor=request.user,
                )
            return self._gm.success_response(AgentccAPIKeySerializer(api_key).data)

        except Http404:
            return self._gm.not_found("API key not found")
        except FeatureUnavailable:
            raise
        except GatewayClientError as e:
            return self._gateway_failed("api_key_update_gateway_error", e)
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
            return self._gateway_failed("api_key_destroy_gateway_error", e)

        from accounts.models.audit_log import AuditAction, AuditScope
        from tfc.utils.audit import log_audit

        log_audit(
            organization=api_key.organization,
            action=AuditAction.GATEWAY_KEY_REVOKED,
            scope=AuditScope.ORGANIZATION,
            target_id=api_key.id,
            changes={"deleted": True},
            metadata={
                "key_name": api_key.name,
                "key_prefix": api_key.key_prefix,
                "gateway_key_id": api_key.gateway_key_id,
            },
            actor=request.user,
        )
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
                        "key_name": api_key.name,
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
                "key_name": api_key.name,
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
            return self._gateway_failed("api_key_sync_error", e)
        except Exception as e:
            logger.exception("api_key_sync_error", error=str(e))
            return self._gm.bad_request(str(e))
