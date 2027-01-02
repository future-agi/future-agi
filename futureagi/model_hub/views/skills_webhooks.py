"""Workspace-admin routes for Skills webhook endpoints and recent deliveries."""

from rest_framework.permissions import SAFE_METHODS

from accounts.permissions import RefusesSupportSession
from model_hub.serializers import skills_hub_webhooks as s
from model_hub.serializers.skills_hub_v12 import PageQuery
from model_hub.services.skills_hub.events import endpoints
from model_hub.views.skills_context_foundation import IDEMPOTENCY, contract, header_uuid
from model_hub.views.skills_hub import SkillsView


class SkillWebhooksView(SkillsView):
    private_resource = True

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    @contract(s.WebhookEndpointPage, query=PageQuery)
    def get(self, request):
        query = request.validated_query_data
        return self.output(
            request,
            s.WebhookEndpointPage,
            endpoints.list_endpoints(
                principal=request.skill_principal,
                page=query["page"],
                page_size=query["page_size"],
            ),
        )

    @contract(
        s.WebhookEndpointCreated,
        body=s.WebhookEndpointInput,
        status=201,
        manual_parameters=[IDEMPOTENCY],
    )
    def post(self, request):
        # Authorize before reading the key, so non-admins learn nothing more.
        endpoints.require_webhook_admin(principal=request.skill_principal)
        result = endpoints.create_endpoint(
            principal=request.skill_principal,
            request=dict(request.validated_data),
            idempotency_key=header_uuid(request, "Idempotency-Key"),
        )
        response = self.output(
            request,
            s.WebhookEndpointCreated,
            result,
            status=201 if result["secret_available"] else 200,
        )
        response["Cache-Control"] = "private, no-store"
        return response


class SkillWebhookView(SkillsView):
    private_resource = True

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if self.request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    @contract(s.WebhookEndpointOut, body=s.WebhookEndpointUpdate)
    def patch(self, request, endpoint_id):
        return self.output(
            request,
            s.WebhookEndpointOut,
            endpoints.update_endpoint(
                principal=request.skill_principal,
                endpoint_id=endpoint_id,
                enabled=request.validated_data["enabled"],
                revision=request.validated_data["revision"],
            ),
        )


class SkillWebhookDeliveriesView(SkillsView):
    private_resource = True

    @contract(s.WebhookDeliveryPage, query=PageQuery)
    def get(self, request, endpoint_id):
        query = request.validated_query_data
        return self.output(
            request,
            s.WebhookDeliveryPage,
            endpoints.list_deliveries(
                principal=request.skill_principal,
                endpoint_id=endpoint_id,
                page=query["page"],
                page_size=query["page_size"],
            ),
        )
