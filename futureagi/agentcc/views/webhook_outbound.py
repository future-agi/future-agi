import requests as http_requests
import structlog
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.permissions import GatewayAdminActionsMixin
from agentcc.serializers.webhook import (
    AgentccWebhookEventSerializer,
    AgentccWebhookSerializer,
)
from agentcc.services.url_safety import (
    WEBHOOK_PRIVATE_URL_ERROR,
    build_ssrf_safe_session,
    ensure_public_http_url,
)
from agentcc.services.webhook_credential_access import WEBHOOK_CREDENTIALS_UNAVAILABLE
from agentcc.services.webhook_credential_storage import WebhookCredentialStorageError
from agentcc.services.webhook_delivery import (
    WEBHOOK_FAILED,
    WEBHOOK_REDIRECTED,
    delivery_error,
    is_redirect,
    signed_request,
)
from agentcc.views._errors import exception_response
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

DELIVER_EVENT_ACTIVITY = "deliver_agentcc_webhook_event_activity"
# The request waits at most this long for Temporal to accept the start.
START_TIMEOUT_SECONDS = 2


def _start_event_delivery(event_id):
    """Start one event's delivery on Temporal; on failure the schedule delivers it."""
    try:
        from tfc.temporal.drop_in import runner

        runner.start_activity(
            DELIVER_EVENT_ACTIVITY,
            args=(event_id,),
            queue="default",
            dispatch_timeout_seconds=START_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning(
            "webhook_event_retry_start_failed",
            event_id=event_id,
            error_type=type(exc).__name__,
        )


class AgentccWebhookViewSet(
    GatewayAdminActionsMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """CRUD for outbound webhook endpoints. Org-scoped."""

    permission_classes = [IsAuthenticated]
    # A webhook carries the org's receiver credentials (headers, signing
    # secret) and decides where the backend sends events: changing, deleting
    # or test-sending one is for an Owner or Admin. Reading stays open
    # (header values are masked, the secret is never read).
    gateway_admin_actions = frozenset(
        {"create", "update", "partial_update", "destroy", "test"}
    )
    serializer_class = AgentccWebhookSerializer
    queryset = AgentccWebhook.no_workspace_objects.all()
    _gm = GeneralMethods()

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccWebhookSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except WebhookCredentialStorageError:
            return self._gm.bad_request(WEBHOOK_CREDENTIALS_UNAVAILABLE)
        except Exception as e:
            return exception_response(
                self._gm, e, logger=logger, event="webhook_list_error", log_detail=False
            )

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(AgentccWebhookSerializer(instance).data)
        except WebhookCredentialStorageError:
            return self._gm.bad_request(WEBHOOK_CREDENTIALS_UNAVAILABLE)
        except Exception as e:
            logger.warning("webhook_retrieve_error", error_type=type(e).__name__)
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
            serializer = AgentccWebhookSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            webhook = serializer.save(organization=org)
            return self._gm.success_response(AgentccWebhookSerializer(webhook).data)
        except ValidationError as e:
            return self._gm.bad_request(e.detail)
        except WebhookCredentialStorageError:
            return self._gm.bad_request(WEBHOOK_CREDENTIALS_UNAVAILABLE)
        except Exception as e:
            return exception_response(
                self._gm,
                e,
                logger=logger,
                event="webhook_create_error",
                log_detail=False,
            )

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
        except ValidationError as e:
            return self._gm.bad_request(e.detail)
        except WebhookCredentialStorageError:
            return self._gm.bad_request(WEBHOOK_CREDENTIALS_UNAVAILABLE)
        except Exception as e:
            return exception_response(
                self._gm,
                e,
                logger=logger,
                event="webhook_update_error",
                log_detail=False,
            )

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
            return exception_response(
                self._gm,
                e,
                logger=logger,
                event="webhook_delete_error",
                log_detail=False,
            )

    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        """Send a test event to the webhook endpoint."""
        # A failure answers and records one of webhook_delivery's fixed
        # messages, never the exception's text (it can quote a header value).
        # Transport logs keep only the type/status. The docstring above is the
        # API contract's operation description.
        try:
            instance = self.get_object()
            test_payload = {
                "event": "test",
                "webhook_id": str(instance.id),
                "message": "This is a test event from Agentcc.",
            }
            try:
                body, headers = signed_request(test_payload, instance)
            except WebhookCredentialStorageError:
                return self._gm.bad_request(WEBHOOK_CREDENTIALS_UNAVAILABLE)

            ensure_public_http_url(instance.url, WEBHOOK_PRIVATE_URL_ERROR)
            http = build_ssrf_safe_session(WEBHOOK_PRIVATE_URL_ERROR)
            try:
                resp = http.post(
                    instance.url,
                    data=body,
                    headers=headers,
                    timeout=5,
                    allow_redirects=False,
                )
                delivered = 200 <= resp.status_code < 300
                # Redirects are not followed; say why instead of a bare 3xx.
                redirected = is_redirect(resp.status_code)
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
                    last_response_code=resp.status_code,
                    last_error=WEBHOOK_REDIRECTED if redirected else "",
                )
                result = {
                    "status_code": resp.status_code,
                    "success": delivered,
                }
                if redirected:
                    result["error"] = WEBHOOK_REDIRECTED
                return self._gm.success_response(result)
            except (http_requests.RequestException, ConnectionError, ValueError) as e:
                error = delivery_error(e)
                logger.warning(
                    "webhook_test_failed",
                    webhook_id=str(instance.id),
                    # InvalidHeader and transport URLs may carry the receiver's
                    # saved credentials. Keep the type/status, never the text.
                    error_type=type(e).__name__,
                    status_code=getattr(
                        getattr(e, "response", None), "status_code", None
                    ),
                )
                AgentccWebhookEvent.objects.create(
                    organization=instance.organization,
                    webhook=instance,
                    event_type="test",
                    payload=test_payload,
                    status=AgentccWebhookEvent.FAILED,
                    attempts=1,
                    last_attempt_at=timezone.now(),
                    last_error=error,
                )
                return self._gm.success_response(
                    {
                        "status_code": None,
                        "success": False,
                        "error": error,
                    }
                )
            finally:
                http.close()
        except (ConnectionError, ValueError) as e:
            # url_safety's refusal before any session: its fixed message.
            return self._gm.bad_request(delivery_error(e))
        except Http404:
            return self._gm.not_found("Webhook not found")
        except Exception as e:
            logger.warning("webhook_test_error", error_type=type(e).__name__)
            return self._gm.bad_request(WEBHOOK_FAILED)


class AgentccWebhookEventViewSet(
    GatewayAdminActionsMixin, BaseModelViewSetMixinWithUserOrg, ReadOnlyModelViewSet
):
    """Delivery records with Owner/Admin-only replay."""

    permission_classes = [IsAuthenticated]
    # Replay sends the saved payload with the org's receiver credentials;
    # only gateway admins may trigger it. Members retain read access.
    gateway_admin_actions = frozenset({"retry"})
    serializer_class = AgentccWebhookEventSerializer
    queryset = AgentccWebhookEvent.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_queryset(self):
        qs = super().get_queryset()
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

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()[:100]
            serializer = AgentccWebhookEventSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            return exception_response(
                self._gm,
                e,
                logger=logger,
                event="webhook_event_list_error",
                log_detail=False,
            )

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(
                AgentccWebhookEventSerializer(instance).data
            )
        except Exception as e:
            logger.warning("webhook_event_retrieve_error", error_type=type(e).__name__)
            return self._gm.not_found("Webhook event not found")

    @action(detail=True, methods=["post"])
    def retry(self, request, pk=None):
        """Retry a webhook event now: reset it to pending and start its delivery.

        Uses an atomic conditional update so retrying never wipes an active
        worker delivery lease or dispatches concurrent duplicate deliveries,
        and refuses retrying events on inactive/deleted webhooks (DJ-106).
        """
        try:
            now = timezone.now()
            with transaction.atomic():
                instance = self.get_object()
                if instance.status == AgentccWebhookEvent.DELIVERED:
                    return self._gm.bad_request("Event already delivered")
                webhook = getattr(instance, "webhook", None)
                if not webhook or not webhook.is_active or webhook.deleted:
                    return self._gm.bad_request("Webhook is inactive")

                # Atomically transition only non-delivered events whose active
                # delivery lease is NOT held (FAILED, DEAD_LETTER, or expired PENDING).
                retryable = Q(
                    status__in=[
                        AgentccWebhookEvent.FAILED,
                        AgentccWebhookEvent.DEAD_LETTER,
                    ]
                ) | Q(
                    status=AgentccWebhookEvent.PENDING,
                    next_retry_at__isnull=False,
                    next_retry_at__lte=now,
                )
                updated = (
                    AgentccWebhookEvent.no_workspace_objects.filter(id=instance.id)
                    .filter(retryable)
                    .update(
                        status=AgentccWebhookEvent.PENDING,
                        attempts=0,
                        next_retry_at=None,
                        last_error="",
                        updated_at=now,
                    )
                )
                if updated != 1:
                    return self._gm.custom_error_response(
                        409,
                        "Event delivery is already in progress or queued",
                        code="delivery_in_progress",
                    )
                instance.refresh_from_db()
                event_id = str(instance.id)
                transaction.on_commit(lambda: _start_event_delivery(event_id))

            return self._gm.success_response(
                AgentccWebhookEventSerializer(instance).data
            )
        except Exception as e:
            return exception_response(
                self._gm,
                e,
                logger=logger,
                event="webhook_event_retry_error",
                log_detail=False,
            )
