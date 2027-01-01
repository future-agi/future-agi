import hashlib
import hmac
import json

import requests as http_requests
import structlog
from django.db import IntegrityError
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.permissions import GatewaySettingsWritePermissionMixin
from agentcc.request_log_scope import limit_webhook_deliveries
from agentcc.serializers.webhook import (
    WEBHOOK_NAME_TAKEN,
    AgentccWebhookEventListResponseSerializer,
    AgentccWebhookEventSerializer,
    AgentccWebhookListResponseSerializer,
    AgentccWebhookSerializer,
)
from agentcc.services.url_safety import (
    WEBHOOK_PRIVATE_URL_ERROR,
    WEBHOOK_UNRESOLVABLE_URL_ERROR,
    build_ssrf_safe_session,
    ensure_public_http_url,
)
from agentcc.services.webhook_credential_access import (
    WEBHOOK_CREDENTIALS_UNAVAILABLE,
    read_delivery_material,
)
from agentcc.services.webhook_credential_storage import (
    WebhookCredentialStorageError,
)
from agentcc.services.webhook_delivery import (
    REDIRECT_STATUSES,
    WEBHOOK_REDIRECTED,
    fixed_webhook_error,
    post_to_webhook,
    retry_webhook_event,
    shown_delivery_error,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class AgentccWebhookViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """CRUD for outbound webhook endpoints. Org-scoped."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccWebhookSerializer
    queryset = AgentccWebhook.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    @validated_request(responses={200: AgentccWebhookListResponseSerializer})
    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccWebhookSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("webhook_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(AgentccWebhookSerializer(instance).data)
        except Exception as e:
            logger.exception("webhook_retrieve_error", error=str(e))
            return self._gm.not_found("Webhook not found")

    def create(self, request, *args, **kwargs):
        org = getattr(request, "organization", None)
        if org is None:
            return self._gm.bad_request("Organization context is required")

        from tfc.ee_gating import EEResource, check_ee_can_create

        current_count = AgentccWebhook.no_workspace_objects.filter(
            organization_id=str(org.id), deleted=False
        ).count()
        check_ee_can_create(
            EEResource.GATEWAY_WEBHOOKS,
            org_id=str(org.id),
            current_count=current_count,
        )

        try:
            serializer = AgentccWebhookSerializer(
                data=request.data, context={"organization": org}
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            webhook = serializer.save(organization=org)
            return self._gm.success_response(AgentccWebhookSerializer(webhook).data)
        except IntegrityError:
            # Taken by another request since the check above.
            return self._gm.bad_request({"name": [WEBHOOK_NAME_TAKEN]})
        except Exception as e:
            logger.exception("webhook_create_error", error=str(e))
            return self._gm.bad_request(str(e))

    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            serializer = AgentccWebhookSerializer(
                instance, data=request.data, partial=kwargs.get("partial", False)
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            webhook = serializer.save()
            return self._gm.success_response(AgentccWebhookSerializer(webhook).data)
        except IntegrityError:
            return self._gm.bad_request({"name": [WEBHOOK_NAME_TAKEN]})
        except Exception as e:
            logger.exception("webhook_update_error", error=str(e))
            return self._gm.bad_request(str(e))

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            instance.deleted = True
            instance.deleted_at = timezone.now()
            instance.save(update_fields=["deleted", "deleted_at", "updated_at"])
            return self._gm.success_response({"deleted": True})
        except Exception as e:
            logger.exception("webhook_delete_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        """Send a test event to the webhook endpoint."""
        try:
            instance = self.get_object()
            test_payload = {
                "event": "test",
                "webhook_id": str(instance.id),
                "message": "This is a test event from Agentcc.",
            }
            body = json.dumps(test_payload)

            try:
                material = read_delivery_material(instance)
            except WebhookCredentialStorageError:
                AgentccWebhookEvent.objects.create(
                    organization=instance.organization,
                    webhook=instance,
                    event_type="test",
                    payload=test_payload,
                    status=AgentccWebhookEvent.FAILED,
                    attempts=1,
                    last_attempt_at=timezone.now(),
                    last_error=WEBHOOK_CREDENTIALS_UNAVAILABLE,
                )
                return self._gm.success_response(
                    {
                        "status_code": None,
                        "success": False,
                        "error": WEBHOOK_CREDENTIALS_UNAVAILABLE,
                    }
                )

            headers = {"Content-Type": "application/json"}
            headers.update(material.headers or {})

            if material.secret:
                sig = hmac.new(
                    material.secret.encode(),
                    body.encode(),
                    hashlib.sha256,
                ).hexdigest()
                headers["X-Agentcc-Signature"] = f"sha256={sig}"

            ensure_public_http_url(
                instance.url,
                WEBHOOK_PRIVATE_URL_ERROR,
                unresolvable_message=WEBHOOK_UNRESOLVABLE_URL_ERROR,
            )
            http = build_ssrf_safe_session(
                WEBHOOK_PRIVATE_URL_ERROR,
                unresolvable_message=WEBHOOK_UNRESOLVABLE_URL_ERROR,
            )
            try:
                status_code = post_to_webhook(
                    http, instance.url, body, headers, timeout=5
                )
                delivered = 200 <= status_code < 300
                error = WEBHOOK_REDIRECTED if status_code in REDIRECT_STATUSES else ""
                AgentccWebhookEvent.objects.create(
                    organization=instance.organization,
                    webhook=instance,
                    event_type="test",
                    payload=test_payload,
                    status=(
                        AgentccWebhookEvent.DELIVERED
                        if delivered
                        else AgentccWebhookEvent.FAILED
                    ),
                    attempts=1,
                    last_attempt_at=timezone.now(),
                    last_response_code=status_code,
                    last_error=error,
                )
                result: dict[str, object] = {
                    "status_code": status_code,
                    "success": delivered,
                }
                if error:
                    result["error"] = error
                return self._gm.success_response(result)
            except (http_requests.RequestException, ConnectionError, ValueError) as e:
                fixed_err = fixed_webhook_error(e)
                AgentccWebhookEvent.objects.create(
                    organization=instance.organization,
                    webhook=instance,
                    event_type="test",
                    payload=test_payload,
                    status=AgentccWebhookEvent.FAILED,
                    attempts=1,
                    last_attempt_at=timezone.now(),
                    last_error=fixed_err,
                )
                return self._gm.success_response(
                    {
                        "status_code": None,
                        "success": False,
                        "error": shown_delivery_error(fixed_err),
                    }
                )
            finally:
                http.close()
        except (ConnectionError, ValueError) as e:
            return self._gm.bad_request(shown_delivery_error(fixed_webhook_error(e)))
        except Exception as e:
            logger.exception("webhook_test_error", error=str(e))
            return self._gm.bad_request(shown_delivery_error(fixed_webhook_error(e)))


class AgentccWebhookEventViewSet(
    GatewaySettingsWritePermissionMixin,
    BaseModelViewSetMixinWithUserOrg,
    ReadOnlyModelViewSet,
):
    """Read-only view of webhook event delivery records."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccWebhookEventSerializer
    queryset = AgentccWebhookEvent.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        # Read by those who read the request's log (request_log_scope.py).
        qs = limit_webhook_deliveries(super().get_queryset(), self.request)
        webhook_id = self.request.query_params.get("webhook_id")
        if webhook_id:
            qs = qs.filter(webhook_id=webhook_id)
        status = self.request.query_params.get("status")
        if status:
            qs = qs.filter(status=status)
        event_type = self.request.query_params.get("event_type")
        if event_type:
            qs = qs.filter(event_type=event_type)
        return qs

    @validated_request(responses={200: AgentccWebhookEventListResponseSerializer})
    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()[:100]
            serializer = AgentccWebhookEventSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("webhook_event_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(
                AgentccWebhookEventSerializer(instance).data
            )
        except Exception as e:
            logger.exception("webhook_event_retrieve_error", error=str(e))
            return self._gm.not_found("Webhook event not found")

    @action(detail=True, methods=["post"])
    def retry(self, request, pk=None):
        """Manually retry a failed webhook event delivery."""
        try:
            instance = self.get_object()
            if not retry_webhook_event(instance):
                return self._gm.bad_request("Event already delivered")

            return self._gm.success_response(
                AgentccWebhookEventSerializer(instance).data
            )
        except Exception as e:
            logger.exception("webhook_event_retry_error", error=str(e))
            return self._gm.bad_request(str(e))
