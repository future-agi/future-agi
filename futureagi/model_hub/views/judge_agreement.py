import uuid

from django.db.models import Q
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.choices import CellStatus, EvalOutputType, FeedbackSourceChoices
from model_hub.models.develop_dataset import Cell
from model_hub.models.evals_metric import EvalTemplate, Feedback
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.judge_agreement import (
    JudgeAgreementQuerySerializer,
    JudgeAgreementResponseSerializer,
)
from model_hub.utils import judge_agreement as agreement_utils
from model_hub.utils.eval_list import derive_output_type
from model_hub.views.separate_evals import (
    _get_accessible_eval_template_for_request,
    _request_organization,
    _request_workspace_filter,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

NOTE_REASON = "Free-text (reason) evals have no label to compare."


def _comparison_kind(template):
    """Return (output_type, kind); kind is None when nothing is comparable."""
    config = template.config or {}
    output_type = derive_output_type(template)
    if config.get("output") == EvalOutputType.REASON.value:
        return output_type, None
    if output_type == "pass_fail":
        return output_type, "pass_fail"
    if output_type == "deterministic":
        multi = bool(template.multi_choice or config.get("multi_choice"))
        return output_type, "multi_choice" if multi else "choice"
    return output_type, "score"


def _report(template, output_type, reason=None):
    return {
        "template_id": str(template.id),
        "output_type": output_type,
        "comparable": reason is None,
        "reason_if_not": reason,
        "n_feedback": 0,
        "n_pairs": 0,
        "n_skipped": {"no_cell": 0, "errored_cell": 0, "unparseable": 0, "post": 0},
        "truncated": False,
        "overall": None,
        "slices": {"by_metric": [], "by_source": [], "by_timing": []},
    }


class JudgeAgreementView(APIView):
    """
    GET /model-hub/eval-templates/<id>/judge-agreement/

    Read-only agreement between judge results (dataset/experiment eval cells)
    and human feedback. Only rows people chose to review are compared, so this
    is not overall judge accuracy. The headline uses "pre" pairs: the judge
    result was written at or before the feedback.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=JudgeAgreementQuerySerializer,
        responses={200: JudgeAgreementResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def get(self, request, template_id, *args, **kwargs):
        org = _request_organization(request)
        try:
            from ee.usage.services.entitlements import Entitlements
        except ImportError:
            pass
        else:
            feat_check = Entitlements.check_feature(
                str(org.id), "has_agreement_metrics"
            )
            if not feat_check.allowed:
                return self._gm.forbidden_response(feat_check.reason)

        try:
            template = _get_accessible_eval_template_for_request(template_id, request)
        except EvalTemplate.DoesNotExist:
            return self._gm.not_found(get_error_message("EVAL_TEMP_NOT_FOUND"))

        output_type, kind = _comparison_kind(template)
        if kind is None:
            return self._gm.success_response(
                _report(template, output_type, NOTE_REASON)
            )
        return self._gm.success_response(
            self._build(request, org, template, output_type, kind)
        )

    @staticmethod
    def _build(request, org, template, output_type, kind):
        query = request.validated_query_data
        limit = query["limit"]
        threshold = 0.5 if template.pass_threshold is None else template.pass_threshold
        report = _report(template, output_type)

        feedback_qs = (
            Feedback.no_workspace_objects.filter(
                Q(eval_template_id=template.id)
                | Q(user_eval_metric__template_id=template.id),
                organization=org,
                deleted=False,
                custom_eval_config_id__isnull=True,
                user_eval_metric__deleted=False,
                user_eval_metric__dataset__deleted=False,
                source__in=[
                    FeedbackSourceChoices.DATASET.value,
                    FeedbackSourceChoices.EXPERIMENT.value,
                ],
            )
            .filter(_request_workspace_filter(request))
            .order_by("-created_at")
        )
        if query.get("source"):
            feedback_qs = feedback_qs.filter(source=query["source"])
        if query.get("user_eval_metric_id"):
            feedback_qs = feedback_qs.filter(
                user_eval_metric_id=query["user_eval_metric_id"]
            )
        fetched = list(
            feedback_qs.values(
                "source",
                "source_id",
                "row_id",
                "user_id",
                "user_eval_metric_id",
                "value",
                "created_at",
            )[: limit + 1]
        )
        report["truncated"] = len(fetched) > limit
        fetched = fetched[:limit]
        report["n_feedback"] = len(fetched)
        skipped = report["n_skipped"]

        # Newest first, so the first entry per (column, row, user) is the latest.
        latest: dict[tuple[uuid.UUID, uuid.UUID, uuid.UUID], int] = {}
        for index, fb in enumerate(fetched):
            try:
                col = uuid.UUID(str(fb["source_id"]))
                row = uuid.UUID(str(fb["row_id"]))
            except ValueError:
                skipped["unparseable"] += 1
                continue
            latest.setdefault((col, row, fb["user_id"]), index)

        cells = {}
        if latest:
            # Feedback.source_id/row_id are text, so re-scope cells to the org.
            cell_rows = Cell.no_workspace_objects.filter(
                column_id__in={key[0] for key in latest},
                row_id__in={key[1] for key in latest},
                row__dataset__organization=org,
                row__dataset__deleted=False,
                row__deleted=False,
                column__deleted=False,
            ).filter(
                Q(column__dataset__isnull=True)
                | Q(column__dataset__organization=org, column__dataset__deleted=False)
            )
            fields = ("column_id", "row_id", "value", "status", "updated_at")
            for col_id, row_id, *rest in cell_rows.values_list(*fields):
                cells[(col_id, row_id)] = rest

        pairs = []
        for (col, row, _), index in latest.items():
            fb = fetched[index]
            cell = cells.get((col, row))
            if cell is None:
                skipped["no_cell"] += 1
                continue
            cell_value, cell_status, cell_updated = cell
            if cell_status != CellStatus.PASS.value:
                skipped["errored_cell"] += 1
                continue
            judge = agreement_utils.normalize_judge(cell_value, kind, threshold)
            human = agreement_utils.normalize_human(fb["value"], kind, threshold)
            if judge is None or human is None:
                skipped["unparseable"] += 1
                continue
            pairs.append(
                {
                    "judge": judge,
                    "human": human,
                    "metric": str(fb["user_eval_metric_id"]),
                    "source": fb["source"],
                    "timing": "pre" if cell_updated <= fb["created_at"] else "post",
                }
            )

        pre = [pair for pair in pairs if pair["timing"] == "pre"]
        skipped["post"] = len(pairs) - len(pre)
        # n_pairs counts every comparable pair; overall and slices use pre only.
        report["n_pairs"] = len(pairs)
        labels = None
        if kind in ("pass_fail", "score"):
            labels = agreement_utils.PASS_FAIL_LABELS
        detail = kind != "multi_choice"
        report["overall"] = agreement_utils.confusion(
            [(pair["judge"], pair["human"]) for pair in pre], labels, detail
        )
        timed = pairs if query["include_post"] else pre
        for name, key, rows in (
            ("by_metric", "metric", pre),
            ("by_source", "source", pre),
            ("by_timing", "timing", timed),
        ):
            report["slices"][name] = agreement_utils.slice_pairs(
                rows, key, labels, detail
            )
        return report
