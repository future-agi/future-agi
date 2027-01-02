"""Preview and send a rollback of one skill label move.

Mounted beside the label routes; the permission classes are the ordinary
Skills ones, except that a support session may only preview. The service
decides between a label move and a release request.
"""

from drf_yasg import openapi
from rest_framework.permissions import SAFE_METHODS

from accounts.permissions import RefusesSupportSession
from model_hub.serializers import skills_label_rollback as rs
from model_hub.services.skills_hub import rollback
from model_hub.views.skills_context_foundation import header_uuid
from model_hub.views.skills_hub import SkillsView, contract

IDEMPOTENCY_FOR_REVIEW = openapi.Parameter(
    "Idempotency-Key",
    openapi.IN_HEADER,
    type=openapi.TYPE_STRING,
    format="uuid",
    required=False,
    description=(
        "Required when the rollback is sent for review. On a direct label move "
        "it is optional; when sent, the move records a receipt under it and an "
        "exact retry returns that move."
    ),
)
OPERATION_KEY = openapi.Parameter(
    "operation_key",
    openapi.IN_PATH,
    type=openapi.TYPE_STRING,
    format="uuid",
    required=True,
)


class _NoStore(SkillsView):
    def finalize_response(self, request, response, *args, **kwargs):
        # Previews can carry a private review packet; never cache either route.
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class SkillLabelRollbackView(_NoStore, SkillsView):
    def get_permissions(self):
        # A session support started for the user may preview a rollback, not send it.
        permissions = list(super().get_permissions())
        if self.request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    @contract(rs.LabelRollbackPreview, query=rs.LabelRollbackQuery)
    def get(self, request, skill_id, label):
        return self.output(
            request,
            rs.LabelRollbackPreview,
            rollback.rollback_preview(
                principal=request.skill_principal,
                skill=self.skill(request, skill_id),
                label=label,
                event_id=request.validated_query_data["event_id"],
            ),
        )

    @contract(
        rs.LabelRollbackResult,
        body=rs.LabelRollbackRequest,
        status=201,
        manual_parameters=[IDEMPOTENCY_FOR_REVIEW],
    )
    def post(self, request, skill_id, label):
        result = rollback.rollback_label(
            principal=request.skill_principal,
            actor=self.actor(request),
            skill=self.skill(request, skill_id),
            label=label,
            idempotency_key=header_uuid(request, "Idempotency-Key", required=False),
            **request.validated_data,
        )
        return self.output(
            request,
            rs.LabelRollbackResult,
            result,
            status=201 if result["path"] == "release_request" else 200,
        )


class SkillLabelRollbackReceiptView(_NoStore, SkillsView):
    """Read-only reconciliation of one keyed rollback send by its sender."""

    @contract(rs.LabelRollbackReceipt, manual_parameters=[OPERATION_KEY])
    def get(self, request, skill_id, label, operation_key):
        return self.output(
            request,
            rs.LabelRollbackReceipt,
            rollback.rollback_receipt(
                principal=request.skill_principal,
                skill=self.skill(request, skill_id),
                label=label,
                operation_key=operation_key,
            ),
        )
