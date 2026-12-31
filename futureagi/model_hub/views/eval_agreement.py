"""Read agreement between stored evaluation results and human labels."""

from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from evaluations.decision_models import is_decision_model
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.eval_improve import EvalImproveCurrent
from model_hub.services.dataset_share import (
    access_view,
    require_permission,
    respond_to_refusal,
)
from model_hub.services.eval_agreement import agreement_report, confidence_report
from model_hub.services.eval_improve import improvement_options, own_credential
from model_hub.services.eval_judge_scoring import (
    plan_judge_scoring,
    start_judge_scoring,
)
from model_hub.services.eval_run_admission import run_refusal
from model_hub.utils.jev_templates import validate_jev_binding
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope


class EvalAgreementQuery(serializers.Serializer):
    source = serializers.CharField(required=False, max_length=100)  # type: ignore[assignment]
    dataset_id = serializers.UUIDField(required=False)
    label_id = serializers.UUIDField(required=False)
    include = serializers.ChoiceField(choices=["pairs", "training"], required=False)
    view = serializers.ChoiceField(choices=["confidence"], required=False)
    run_id = serializers.UUIDField(required=False)
    compare_judge_model = serializers.CharField(required=False, max_length=200)
    train_share = serializers.IntegerField(required=False, min_value=0, max_value=100)
    validation_share = serializers.IntegerField(
        required=False, min_value=0, max_value=100
    )
    test_share = serializers.IntegerField(required=False, min_value=0, max_value=100)
    seed = serializers.CharField(required=False, max_length=100)
    # Compare on one file of the split only, without the rows it leaves out.
    split = serializers.ChoiceField(
        choices=["train", "validation", "test"], required=False
    )
    leave_out_leaked = serializers.BooleanField(required=False)


class EvalJudgeScoringRequest(serializers.Serializer):
    source = serializers.CharField(max_length=100)  # type: ignore[assignment]
    compare_judge_model = serializers.CharField(max_length=200)
    # Score every row again, not only those without a stored score.
    rescore = serializers.BooleanField(required=False, default=False)
    split = serializers.ChoiceField(
        choices=["train", "validation", "test"], required=False
    )
    train_share = serializers.IntegerField(required=False, min_value=0, max_value=100)
    validation_share = serializers.IntegerField(
        required=False, min_value=0, max_value=100
    )
    test_share = serializers.IntegerField(required=False, min_value=0, max_value=100)
    seed = serializers.CharField(required=False, max_length=100)
    leave_out_leaked = serializers.BooleanField(required=False)


class EvalJudgeScoringResult(serializers.Serializer):
    binding_id = serializers.UUIDField()
    evaluation_name = serializers.CharField()
    judge_model = serializers.CharField()
    queued = serializers.IntegerField()


class EvalJudgeScoringResponse(serializers.Serializer):
    status = serializers.BooleanField()
    result = EvalJudgeScoringResult()


class EvalAgreementSource(serializers.Serializer):
    key = serializers.CharField()
    dataset_name = serializers.CharField()
    binding_name = serializers.CharField()
    label_name = serializers.CharField()


class EvalAgreementLabelStatistics(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]
    precision = serializers.FloatField(allow_null=True)
    recall = serializers.FloatField(allow_null=True)
    f1 = serializers.FloatField()
    support = serializers.IntegerField()


class EvalAgreementPair(serializers.Serializer):
    row_id = serializers.UUIDField()
    human = serializers.JSONField()
    judge = serializers.JSONField()


class EvalAgreementDisagreement(EvalAgreementPair):
    # Both only with include=pairs, and "" where nothing is stored.
    judge_reason = serializers.CharField(required=False, allow_blank=True)
    human_note = serializers.CharField(required=False, allow_blank=True)


class EvalAgreementReport(EvalAgreementSource):
    n = serializers.IntegerField()
    binding_id = serializers.UUIDField()
    dataset_id = serializers.UUIDField()
    label_id = serializers.UUIDField()
    label_type = serializers.CharField()
    numeric = serializers.BooleanField()
    accuracy = serializers.FloatField(allow_null=True)
    kappa = serializers.FloatField(allow_null=True)
    mad = serializers.FloatField(allow_null=True)
    spearman = serializers.FloatField(allow_null=True)
    labels = serializers.ListField(child=serializers.CharField())
    matrix = serializers.ListField(
        child=serializers.ListField(child=serializers.IntegerField())
    )
    per_label = EvalAgreementLabelStatistics(many=True)
    excluded = serializers.IntegerField()
    disagreements = EvalAgreementDisagreement(many=True)
    # None when the evaluator reads no judge model.
    judge_model = serializers.CharField(allow_null=True, required=False)
    # Its versions belong to this workspace; a built-in's never do.
    editable = serializers.BooleanField(required=False)
    # False when the evaluator was edited after this evaluation was added: these
    # verdicts then say nothing about a version saved now.
    instructions_current = serializers.BooleanField(required=False)
    labelled_rows = serializers.ListField(child=serializers.CharField(), required=False)
    compare = serializers.DictField(allow_null=True, required=False)


class EvalAgreementImprovement(EvalImproveCurrent):
    mode = serializers.ChoiceField(choices=["improve"])


class EvalAgreementResult(serializers.Serializer):
    sources = EvalAgreementSource(many=True, required=False)
    report = EvalAgreementReport(allow_null=True, required=False)
    improvement = EvalAgreementImprovement(allow_null=True, required=False)
    pairs = EvalAgreementPair(many=True, required=False)
    training = serializers.DictField(allow_null=True, required=False)
    runs = serializers.ListField(child=serializers.DictField(), required=False)
    run_id = serializers.CharField(allow_null=True, required=False)
    n = serializers.IntegerField(required=False)
    bins = serializers.ListField(child=serializers.DictField(), required=False)


class EvalAgreementResponse(serializers.Serializer):
    status = serializers.BooleanField()
    result = EvalAgreementResult()


def _authorizer(request, datasets):
    """Refuse an operation the caller's access to the source's dataset lacks."""

    def authorize(dataset_id, permission):
        dataset = datasets.filter(pk=dataset_id).first()
        if dataset is None:
            raise NotFound("Label source not found.")
        require_permission(access_view(request, dataset), permission)

    return authorize


class EvalAgreementView(APIView):
    permission_classes = [IsAuthenticated]

    @respond_to_refusal
    @validated_request(
        query_serializer=EvalAgreementQuery,
        responses={200: EvalAgreementResponse},
        reject_unknown_fields=True,
        strict_response_validation=True,
    )
    def get(self, request, template_id):
        params = request.validated_query_data
        org = getattr(request, "organization", None)
        ws = getattr(request, "workspace", None)
        # Only rows of datasets this person may open.
        datasets = scoped_dataset_queryset(request, enforce_access=True)
        if params.get("view") == "confidence":
            conf = confidence_report(
                org,
                ws,
                template_id,
                run_id=params.get("run_id"),
                datasets=datasets,
            )
            return Response({"status": True, "result": conf})
        result = agreement_report(
            org,
            ws,
            template_id,
            params,
            datasets=datasets,
            authorize=_authorizer(request, datasets),
        )
        result["improvement"] = improvement_options(org, ws, template_id)
        return Response({"status": True, "result": result})

    @respond_to_refusal
    @validated_request(
        request_serializer=EvalJudgeScoringRequest,
        responses={
            200: EvalJudgeScoringResponse,
            **MODEL_HUB_ERROR_RESPONSES,
            402: MODEL_HUB_ERROR_RESPONSES[400],
            413: MODEL_HUB_ERROR_RESPONSES[400],
            503: MODEL_HUB_ERROR_RESPONSES[500],
        },
        reject_unknown_fields=True,
        operation_id="eval_agreement_score_judge",
        operation_description=(
            "Score a label source's rows with another judge model. The scores are "
            "stored as an evaluation on the same dataset, with the usual credit "
            "check and charge. The comparison is then read with "
            "compare_judge_model."
        ),
    )
    @primary_required
    def post(self, request, template_id):
        workspace = getattr(request, "workspace", None)
        if workspace is None or not request.user.can_write_to_workspace(workspace):
            return Response(
                build_error_envelope(
                    "Workspace write access required", status_code=403
                ),
                status=403,
            )
        datasets = scoped_dataset_queryset(request, enforce_access=True)
        plan = plan_judge_scoring(
            getattr(request, "organization", None),
            workspace,
            template_id,
            request.validated_data,
            datasets=datasets,
            authorize=_authorizer(request, datasets),
        )
        refusal = validate_jev_binding(
            plan.template, model=plan.model, runtime_config=plan.config
        )
        if refusal is not None:
            return refusal
        if not is_decision_model(plan.model):
            # Refuses a model without a key before anything is written.
            own_credential(plan.model, request.organization, workspace)
        refusal = run_refusal(
            plan.binding.organization_id, plan.model, plan.template, plan.config
        )
        if refusal is not None:
            return refusal
        return Response(
            {"status": True, "result": start_judge_scoring(plan, request.user)}
        )
