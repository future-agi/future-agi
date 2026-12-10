"""Reviewed Upload plans over HTTP. Decisions stay in the upload plan service."""

from model_hub.serializers import skills_hub as legacy
from model_hub.serializers import skills_upload_plans as s
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.r3 import upload_plans
from model_hub.views.skills_context_foundation import IDEMPOTENCY, contract, header_uuid
from model_hub.views.skills_uploads import SkillMultipartParser
from model_hub.views.skills_workflows import PrivateWorkflowView


class UploadPlanPreviewView(PrivateWorkflowView):
    parser_classes = [SkillMultipartParser]

    @contract(s.UploadPlan, body=legacy.ImportPreviewRequest)
    def post(self, request):
        uploads = []
        for upload in request.validated_data["files"]:
            content = upload.read(upload.size + 1)
            if len(content) > upload.size:
                raise SkillsHubError(
                    "payload_too_large",
                    "The upload exceeds its declared size.",
                    status=413,
                )
            uploads.append(
                (getattr(upload, "skill_relative_path", upload.name), content)
            )
        plan = upload_plans.preview_upload_plan(
            principal=request.skill_principal, uploads=uploads
        )
        return self.output(request, s.UploadPlan, plan)


class UploadPlanPublishView(PrivateWorkflowView):
    @contract(
        s.UploadPublishResult,
        body=s.UploadPublishInput,
        manual_parameters=[IDEMPOTENCY],
    )
    def post(self, request, plan_id):
        return self.output(
            request,
            s.UploadPublishResult,
            upload_plans.publish_upload_item(
                principal=request.skill_principal,
                plan_id=plan_id,
                idempotency_key=header_uuid(request, "Idempotency-Key"),
                **request.validated_data,
            ),
        )


class UploadPlanReviseView(PrivateWorkflowView):
    @contract(s.UploadPlan, body=s.UploadReviseInput)
    def post(self, request, plan_id):
        return self.output(
            request,
            s.UploadPlan,
            upload_plans.revise_upload_plan(
                principal=request.skill_principal,
                plan_id=plan_id,
                **request.validated_data,
            ),
        )
