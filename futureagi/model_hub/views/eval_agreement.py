"""Read agreement between stored evaluation results and human labels."""

from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.eval_improve import EvalImproveCurrent
from model_hub.services.eval_agreement import agreement_report, confidence_report
from model_hub.services.eval_improve import improvement_options
from tfc.utils.api_contracts import validated_request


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
    disagreements = EvalAgreementPair(many=True)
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


class EvalAgreementView(APIView):
    permission_classes = [IsAuthenticated]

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
        if params.get("view") == "confidence":
            conf = confidence_report(
                org,
                ws,
                template_id,
                run_id=params.get("run_id"),
            )
            return Response({"status": True, "result": conf})
        result = agreement_report(org, ws, template_id, params)
        result["improvement"] = improvement_options(org, ws, template_id)
        return Response({"status": True, "result": result})
