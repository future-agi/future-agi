"""Bounded, tenant-scoped join of saved eval cells and unified human scores."""

import json
import math
import random
from collections import Counter, defaultdict
from datetime import timedelta
from typing import Any

from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError

from evaluations.decision_models import is_decision_model
from model_hub.models.choices import CellStatus, OwnerChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.score import Score
from model_hub.services.eval_agreement_stats import (
    consensus,
    finite,
    statistics,
    stored_verdict,
)
from model_hub.utils.workspace_scope import workspace_filter


class AgreementTooLarge(APIException):
    status_code = 413
    default_detail = "Too many records for this report. Select a dataset or label."


def bounded(query, limit):
    result = list(query[: limit + 1])
    if len(result) > limit:
        raise AgreementTooLarge()
    return result


def _on_dataset(workspace, field_name="workspace"):
    """Scores and labels that count on a dataset ``workspace`` shows: its own, and
    those stored without a workspace, never another workspace's."""
    return workspace_filter(workspace, field_name) | Q(
        **{f"{field_name}__isnull": True}
    )


def agreement_report(
    organization,
    workspace,
    template_id,
    params,
    *,
    include_pairs=False,
    datasets=None,
    authorize=None,
):
    """One label source's report.

    ``datasets`` limits the sources to datasets the caller may read, and
    ``authorize(dataset_id, permission)`` refuses the export of their content.
    """
    if organization is None or workspace is None:
        raise NotFound("Evaluation not found.")
    scope = {"organization": organization, "deleted": False}
    own = workspace_filter(workspace)
    template = EvalTemplate.no_workspace_objects.filter(
        Q(own, **scope)
        | Q(organization__isnull=True, owner=OwnerChoices.SYSTEM.value, deleted=False),
        id=template_id,
    ).first()
    if template is None:
        raise NotFound("Evaluation not found.")
    for field, model, visible in (
        ("dataset_id", Dataset, own),
        ("label_id", AnnotationsLabels, _on_dataset(workspace)),
    ):
        if (
            params.get(field)
            and not model.no_workspace_objects.filter(
                visible, id=params[field], **scope
            ).exists()
        ):
            raise NotFound("Label source not found.")
    bindings_query = UserEvalMetric.no_workspace_objects.filter(
        own,
        workspace_filter(workspace, "dataset__workspace"),
        template=template,
        dataset__organization=organization,
        dataset__deleted=False,
        column_deleted=False,
        **scope,
    ).select_related("dataset")
    if params.get("dataset_id"):
        bindings_query = bindings_query.filter(dataset_id=params["dataset_id"])
    if datasets is not None:
        bindings_query = bindings_query.filter(dataset__in=datasets)
    bindings = {str(b.id): b for b in bounded(bindings_query.order_by("id"), 100)}
    columns = bounded(
        Column.no_workspace_objects.filter(
            source="evaluation",
            source_id__in=bindings,
            dataset_id__in=[b.dataset_id for b in bindings.values()],
            deleted=False,
        ).order_by("-updated_at", "-id"),
        200,
    )
    # The latest live result column for each binding, never one from another dataset.
    columns_by_binding: dict[Any, Any] = {}
    for column in columns:
        if column.dataset_id == bindings[column.source_id].dataset_id:
            columns_by_binding.setdefault(column.source_id, column)
    bindings = {key: b for key, b in bindings.items() if key in columns_by_binding}
    scores_query = Score.no_workspace_objects.filter(
        _on_dataset(workspace),
        _on_dataset(workspace, "label__workspace"),
        workspace_filter(workspace, "dataset_row__dataset__workspace"),
        **scope,
        source_type="dataset_row",
        score_source="human",
        annotator__isnull=False,
        dataset_row__deleted=False,
        dataset_row__dataset_id__in=[b.dataset_id for b in bindings.values()],
        dataset_row__dataset__organization=organization,
        dataset_row__dataset__deleted=False,
        label__deleted=False,
        label__organization=organization,
    )
    if params.get("label_id"):
        scores_query = scores_query.filter(label_id=params["label_id"])
    # Discovery reads only distinct source metadata. A large, unrelated source
    # must not consume the selected source's vote/cell budget.
    label_sources = bounded(
        scores_query.order_by("dataset_row__dataset_id", "label_id")
        .values("dataset_row__dataset_id", "label_id", "label__name", "label__type")
        .distinct(),
        1000,
    )
    sources = []
    for binding_id, binding in bindings.items():
        for label in label_sources:
            if label["dataset_row__dataset_id"] == binding.dataset_id:
                sources.append(
                    {
                        "key": f"{binding_id}:{label['label_id']}",
                        "binding_name": binding.name,
                        "dataset_name": binding.dataset.name,
                        "label_name": label["label__name"],
                        "binding_id": binding_id,
                        "dataset_id": str(binding.dataset_id),
                        "label_id": str(label["label_id"]),
                        "label_type": label["label__type"],
                    }
                )
    if len(sources) > 1000:
        raise AgreementTooLarge()
    sources.sort(
        key=lambda s: (s["dataset_name"], s["binding_name"], s["label_name"], s["key"])
    )
    selected = next((s for s in sources if s["key"] == params.get("source")), None)
    if params.get("source") and selected is None:
        raise NotFound("Label source not found.")
    selected = selected or (sources[0] if sources else None)
    metadata = [
        {k: s[k] for k in ("key", "binding_name", "dataset_name", "label_name")}
        for s in sources
    ]
    if selected is None:
        return {"sources": metadata, "report": None}
    column = columns_by_binding[selected["binding_id"]]
    binding = bindings[selected["binding_id"]]
    include_mode = params.get("include")
    if include_mode == "training" and authorize is not None:
        authorize(selected["dataset_id"], "download")
    compare_model = (params.get("compare_judge_model") or "").strip() or None
    need_pairs = bool(
        include_pairs
        or include_mode in {"pairs", "training"}
        or compare_model is not None
    )
    try:
        report = selected_report(
            organization,
            workspace,
            selected,
            column,
            scores_query,
            include_pairs=need_pairs,
        )
    except AgreementTooLarge:
        if params.get("source"):
            raise
        # Keep discovery usable even when the first source is too large.
        report = None
    out = {"sources": metadata, "report": report}
    if report is None:
        return out
    raw_pairs = report.pop("pairs", None) if not include_pairs else report.get("pairs")
    notes = report.pop("notes", None) if not include_pairs else report.get("notes")
    report["judge_model"] = judge_model_of(binding, template)
    report["editable"] = template.owner == OwnerChoices.USER.value
    report["instructions_current"] = judged_instructions(
        binding, template
    ) == _instructions_of(template.config, template.criteria)
    if include_mode == "pairs" and raw_pairs is not None:
        out["pairs"] = raw_pairs
        report["labelled_rows"] = [p["row_id"] for p in raw_pairs]
        reasons = _reasons_of(column, [d["row_id"] for d in report["disagreements"]])
        report["disagreements"] = [
            {
                **d,
                "judge_reason": reasons.get(d["row_id"]) or "",
                "human_note": "; ".join((notes or {}).get(d["row_id"]) or []),
            }
            for d in report["disagreements"]
        ]
    training = None
    if raw_pairs is not None and (include_mode == "training" or params.get("split")):
        training = _training(
            template, binding, column, report, raw_pairs, notes, params
        )
    if include_mode == "training":
        out["training"] = training
    if compare_model and raw_pairs is not None and not report.get("numeric"):
        if report["judge_model"] is None:
            raise ValidationError("This evaluation reads no judge model to compare.")
        if compare_model == report["judge_model"]:
            raise ValidationError(
                "Choose another model than the one this evaluation judges with."
            )
        if params.get("split"):
            kept = split_rows(training, params["split"], params.get("leave_out_leaked"))
            raw_pairs = [p for p in raw_pairs if p["row_id"] in kept]
        if include_pairs:
            report["compared_pairs"] = raw_pairs
        sibling = find_judge_binding(binding, template, compare_model)
        report["compare"] = build_compare_report(
            pairs=raw_pairs,
            current_judge_model=report["judge_model"],
            compare_judge_model=compare_model,
            sibling=sibling,
            states=stored_verdicts(sibling, selected["label_type"], raw_pairs),
        )
    return out


# The evaluators that send each row to one judge model. The others compute their
# verdict, or take the model from the evaluator itself.
_JUDGE_EVALUATORS = {"CustomPromptEvaluator", "AgentEvaluator"}
# A cell still running after this long has lost its worker: a scoring task may
# run for one hour.
STALE_RUNNING = timedelta(hours=2)


def judge_model_of(binding, template):
    """The model a dataset evaluation judges with, in the order the runner reads
    it, or None when the evaluator reads no judge model."""
    config = template.config if isinstance(template.config, dict) else {}
    if (
        template.template_type != "single"
        or config.get("eval_type_id") not in _JUDGE_EVALUATORS
    ):
        return None
    own = binding.config if isinstance(binding.config, dict) else {}
    run_config = own.get("run_config")
    for model in (
        run_config.get("model") if isinstance(run_config, dict) else None,
        own.get("model"),
        binding.model,
        config.get("model"),
        template.model,
    ):
        if model:
            return str(model)
    return None


def _definition_of(binding):
    """What a dataset evaluation judges by, without the model."""
    config = binding.config if isinstance(binding.config, dict) else {}
    run_config = config.get("run_config")
    run_config = run_config if isinstance(run_config, dict) else {}
    return (
        config.get("mapping") or {},
        config.get("config") or {},
        {k: v for k, v in run_config.items() if k != "model" and v is not None},
        binding.pinned_version_id,
        binding.kb_id,
    )


def find_judge_binding(binding, template, model):
    """The dataset's evaluation that differs from ``binding`` only by its model."""
    wanted = _definition_of(binding)
    # Not by workspace: the evaluation made to compare with one stored without a
    # workspace gets the caller's, and must be found again instead of made twice.
    siblings = (
        UserEvalMetric.no_workspace_objects.filter(
            template=template,
            dataset_id=binding.dataset_id,
            organization_id=binding.organization_id,
            column_deleted=False,
            deleted=False,
        )
        .exclude(pk=binding.pk)
        .order_by("-created_at", "-id")
    )
    return next(
        (
            sibling
            for sibling in siblings
            if judge_model_of(sibling, template) == model
            and _definition_of(sibling) == wanted
        ),
        None,
    )


def result_column(binding):
    return (
        Column.no_workspace_objects.filter(
            source="evaluation",
            source_id=str(binding.id),
            dataset_id=binding.dataset_id,
            deleted=False,
        )
        .order_by("-updated_at", "-id")
        .first()
    )


def stored_verdicts(binding, label_type, pairs):
    """``{row_id: {"state", "verdict"}}`` of the rows ``binding`` has a cell for.

    ``state`` is scored, running or failed; a row without a cell is absent.
    """
    column = result_column(binding) if binding is not None else None
    if column is None:
        return {}
    numeric = label_type in {"numeric", "star"}
    stale = timezone.now() - STALE_RUNNING
    states: dict[str, dict[str, Any]] = {}
    row_ids = [pair["row_id"] for pair in pairs]
    for start in range(0, len(row_ids), 1000):
        for cell in (
            Cell.no_workspace_objects.filter(
                column=column,
                row_id__in=row_ids[start : start + 1000],
                dataset_id=binding.dataset_id,
                deleted=False,
            )
            .order_by("-updated_at", "-id")
            .only("row_id", "value", "status", "updated_at")
        ):
            verdict = None
            if cell.status == CellStatus.PASS.value:
                verdict = stored_verdict(cell.value, numeric, None)
                state = "failed" if verdict is None else "scored"
            elif (
                cell.status == CellStatus.RUNNING.value
                and cell.updated_at is not None
                and cell.updated_at > stale
            ):
                state = "running"
            else:
                state = "failed"
            states.setdefault(str(cell.row_id), {"state": state, "verdict": verdict})
    return states


def _instructions_of(config, criteria):
    config = config if isinstance(config, dict) else {}
    return str(config.get("rule_prompt") or criteria or "").strip()


def judged_instructions(binding, template):
    """The instructions a dataset evaluation judges by: the copy it was added with,
    which a run reads before the evaluator's own."""
    own = binding.config if isinstance(binding.config, dict) else {}
    return _instructions_of(own.get("config"), None) or _instructions_of(
        template.config, template.criteria
    )


def _judge_answer(template, human):
    """The reviewer's verdict as this judge writes it, or None for a verdict it
    can never return."""
    config = template.config if isinstance(template.config, dict) else {}
    output = config.get("output")
    if output == "Pass/Fail" or (output is None and not template.choices):
        return {
            "pass": "Pass",
            "passed": "Pass",
            "up": "Pass",
            "fail": "Fail",
            "failed": "Fail",
            "down": "Fail",
        }.get(str(human).strip().lower())
    if output == "choices":
        choices = template.choices or list(template.choice_scores or {})
        return human if human in choices else None
    return human


def _reasons_of(column, row_ids):
    """The judge's own stored reason per row."""
    reasons: dict[str, str] = {}
    for start in range(0, len(row_ids), 1000):
        for row_id, infos in (
            Cell.no_workspace_objects.filter(
                column=column, row_id__in=row_ids[start : start + 1000], deleted=False
            )
            .order_by("-updated_at", "-id")
            .values_list("row_id", "value_infos")
        ):
            if isinstance(infos, str):
                try:
                    infos = json.loads(infos)
                except ValueError:
                    infos = None
            reason = infos.get("reason") if isinstance(infos, dict) else None
            reasons.setdefault(str(row_id), reason if isinstance(reason, str) else "")
    return reasons


def _inputs_text(inputs):
    """One judge call's inputs, each named, whole."""
    parts = []
    for key, value in inputs.items():
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        parts.append(f"<{key}>{text}</{key}>")
    return "\n".join(parts)


def _training(template, binding, column, report, pairs, notes, params):
    from model_hub.services.eval_improve import labelled_inputs

    # Refuses wrong shares before any input is read.
    shares = training_shares(params)
    prompt = judged_instructions(binding, template)
    version = EvalTemplateVersion.objects.resolve_for_metric(binding)
    if version and prompt != _instructions_of(
        version.config_snapshot, version.criteria
    ):
        version = None  # These verdicts are not known to be a saved version's.
    row_ids = [pair["row_id"] for pair in pairs]
    return build_training_split(
        eval_name=template.name,
        instructions=prompt or template.description or "",
        instructions_from="prompt" if prompt else "description",
        version_number=version.version_number if version else None,
        report=report,
        pairs=pairs,
        shares=shares,
        notes=notes,
        inputs={
            row_id: _inputs_text(values)
            for row_id, values in labelled_inputs(binding, row_ids).items()
        },
        reasons=_reasons_of(column, row_ids),
        answer=lambda human: _judge_answer(template, human),
    )


def _compared_input(text):
    return " ".join(str(text).split()).lower()


def split_rows(training, split, leave_out_leaked=False):
    """Row ids of one training file: usable rows, without those whose input a
    train row has when they are left out of the file."""
    usable = [row for row in training["rows"] if row["user"] and row["assistant"]]
    train = {_compared_input(r["user"]) for r in usable if r["split"] == "train"}
    return {
        row["row_id"]
        for row in usable
        if row["split"] == split
        and not (
            leave_out_leaked
            and split != "train"
            and _compared_input(row["user"]) in train
        )
    }


def training_shares(params):
    """``(train, validation, test, seed)`` of a split, or ValidationError."""
    seed = params.get("seed")
    try:
        t_share = int(params.get("train_share"))
        v_share = int(params.get("validation_share"))
        s_share = int(params.get("test_share"))
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            "Train, validation and test shares must be integers summing to 100."
        ) from exc
    seed_text = str(seed).strip() if seed is not None else ""
    if (
        t_share <= 0
        or s_share <= 0
        or v_share < 0
        or (t_share + v_share + s_share) != 100
        or not seed_text
    ):
        raise ValidationError(
            "Choose train, validation and test shares summing to 100 with non-empty train/test and a seed."
        )
    return t_share, v_share, s_share, seed_text


def build_training_split(
    *,
    eval_name,
    instructions,
    instructions_from,
    version_number,
    report,
    pairs,
    shares,
    inputs,
    reasons,
    answer,
    notes=None,
):
    """A deterministic, stratified train/validation/test export payload.

    ``user`` holds the judge's own inputs and ``assistant`` the reply the judge is
    asked for: the reviewers' verdict and why. A row without its inputs, or with a
    verdict this judge never returns, keeps an empty text and is left out of the
    files by their writer.
    """
    t_share, v_share, s_share, seed_text = shares
    notes_map = notes if isinstance(notes, dict) else {}
    by_label = defaultdict(list)
    for pair in sorted(pairs, key=lambda item: str(item["row_id"])):
        by_label[str(pair["human"])].append(pair)

    split_ids: dict[str, list[Any]] = {"train": [], "validation": [], "test": []}
    rows = []
    row_no = 0
    for label in sorted(by_label):
        group = list(by_label[label])
        rng = random.Random(f"{seed_text}:{label}")
        rng.shuffle(group)
        total = len(group)
        if total == 1:
            n_train, n_val, n_test = 1, 0, 0
        else:
            n_test = max(1, round(total * s_share / 100))
            n_val = round(total * v_share / 100) if v_share > 0 else 0
            n_train = total - n_test - n_val
            if n_train < 1:
                deficit = 1 - n_train
                take_val = min(n_val, deficit)
                n_val -= take_val
                deficit -= take_val
                n_test = max(1, n_test - deficit)
                n_train = total - n_test - n_val
        assignments = (
            [("train", item) for item in group[:n_train]]
            + [("validation", item) for item in group[n_train : n_train + n_val]]
            + [("test", item) for item in group[n_train + n_val :]]
        )
        for split_name, item in assignments:
            row_no += 1
            rid = str(item["row_id"])
            split_ids[split_name].append(rid)
            rationale = "; ".join(str(note) for note in notes_map.get(rid) or [])
            if not rationale and item["judge"] == item["human"]:
                # The judge's own reason explains the verdict the reviewers share.
                rationale = reasons.get(rid) or ""
            result = answer(item["human"])
            rows.append(
                {
                    "row_id": rid,
                    "row_no": row_no,
                    "split": split_name,
                    "user": inputs.get(rid) or "",
                    "assistant": (
                        json.dumps(
                            {"explanation": rationale, "result": result},
                            ensure_ascii=False,
                        )
                        if result is not None
                        else ""
                    ),
                    "rationale": rationale,
                    "human": item["human"],
                    "judge": item["judge"],
                }
            )
    return {
        "eval_name": eval_name or "",
        "dataset_name": (report or {}).get("dataset_name") or "",
        "version_number": version_number,
        "instructions": instructions or "",
        "instructions_from": instructions_from,
        "seed": seed_text,
        "shares": {
            "train": t_share,
            "validation": v_share,
            "test": s_share,
        },
        "split": split_ids,
        "rows": rows,
    }


def build_compare_report(
    *,
    pairs,
    current_judge_model,
    compare_judge_model,
    sibling,
    states,
):
    """Another judge's stored verdicts against the reviewers and the current judge.

    Both judges are measured on the same rows: those both have a stored score for.
    Nothing is scored here; ``coverage`` says which rows are still missing one.
    """
    scored = [p for p in pairs if states.get(p["row_id"], {}).get("state") == "scored"]
    other_pairs = [
        {
            "row_id": p["row_id"],
            "human": p["human"],
            "judge": states[p["row_id"]]["verdict"],
        }
        for p in scored
    ]
    jvj_pairs = [
        {
            "row_id": p["row_id"],
            "human": p["judge"],
            "judge": states[p["row_id"]]["verdict"],
        }
        for p in scored
    ]
    try:
        current_stats = statistics(scored, numeric=False)
        other_stats = statistics(other_pairs, numeric=False)
        jvj_stats = statistics(jvj_pairs, numeric=False)
    except ValueError as exc:
        raise AgreementTooLarge(str(exc)) from exc
    differ_rows = [p["row_id"] for p in jvj_pairs if p["human"] != p["judge"]]
    found = Counter(
        states[p["row_id"]]["state"] for p in pairs if p["row_id"] in states
    )
    return {
        "judge_model": compare_judge_model,
        "binding_id": str(sibling.id) if sibling is not None else None,
        "evaluation_name": sibling.name if sibling is not None else None,
        "coverage": {
            "total": len(pairs),
            "scored": found["scored"],
            "running": found["running"],
            "failed": found["failed"],
            "missing": len(pairs) - sum(found.values()),
        },
        **other_stats,
        "current": {
            "judge_model": current_judge_model,
            **current_stats,
        },
        "judge_vs_judge": {
            "agreement": jvj_stats["accuracy"],
            "kappa": jvj_stats["kappa"],
            "differ_rows": differ_rows,
            "n": jvj_stats["n"],
        },
    }


def _json_object(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _top_answer_probability(infos):
    """The probability of a decision judge's most likely answer, from the result its
    cell stores, or None when the cell holds no such answer."""
    metadata = _json_object(_json_object(infos).get("metadata"))
    answer = _json_object(metadata.get("jev") or metadata.get("decision"))
    shares = list(_json_object(answer.get("distribution")).values())
    yes = finite(answer.get("probability"))
    if not shares and yes is not None:
        # A yes/no question stores the probability of yes only.
        shares = [yes, 1 - yes]
    top = max((s for s in map(finite, shares) if s is not None), default=None)
    return top if top is not None and 0.0 <= top <= 1.0 else None


def build_confidence_histogram(
    cells_by_run, runs, *, selected_run_id=None, num_bins=10
):
    """Bin stored top-answer confidence probabilities into uniform [0, 1] buckets."""
    run_list = list(runs or [])
    if not run_list:
        return {"runs": [], "run_id": None, "n": 0, "bins": []}
    valid_ids = {str(r["id"]) for r in run_list}
    active_id = (
        str(selected_run_id)
        if selected_run_id is not None and str(selected_run_id) in valid_ids
        else str(run_list[0]["id"])
    )
    step = 1.0 / num_bins
    bins = [
        {
            "x0": round(i * step, 4),
            "x1": round((i + 1) * step, 4),
            "count": 0,
            "row_ids": [],
        }
        for i in range(num_bins)
    ]
    n = 0
    for entry in cells_by_run.get(active_id, []):
        prob = entry.get("confidence")
        if prob is None or not isinstance(prob, (int, float)) or isinstance(prob, bool):
            continue
        fval = float(prob)
        if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
            continue
        idx = min(num_bins - 1, int(fval * num_bins))
        bins[idx]["count"] += 1
        bins[idx]["row_ids"].append(str(entry["row_id"]))
        n += 1
    return {
        "runs": run_list,
        "run_id": active_id,
        "n": n,
        "bins": bins,
    }


def confidence_report(
    organization, workspace, template_id, *, run_id=None, datasets=None
):
    """Read stored decision-confidence histograms across tenant-scoped bindings."""
    if organization is None or workspace is None:
        raise NotFound("Evaluation not found.")
    scope = {"organization": organization, "deleted": False}
    own = workspace_filter(workspace)
    template = EvalTemplate.no_workspace_objects.filter(
        Q(own, **scope)
        | Q(organization__isnull=True, owner=OwnerChoices.SYSTEM.value, deleted=False),
        id=template_id,
    ).first()
    if template is None:
        raise NotFound("Evaluation not found.")
    bindings = list(
        UserEvalMetric.no_workspace_objects.filter(
            own,
            workspace_filter(workspace, "dataset__workspace"),
            template=template,
            dataset__organization=organization,
            dataset__deleted=False,
            column_deleted=False,
            **({"dataset__in": datasets} if datasets is not None else {}),
            **scope,
        )
        .select_related("dataset")
        .order_by("-updated_at", "id")[:50]
    )
    if not bindings:
        return {"runs": [], "run_id": None, "n": 0, "bins": []}
    binding_ids = [str(b.id) for b in bindings]
    columns = list(
        Column.no_workspace_objects.filter(
            source="evaluation",
            source_id__in=binding_ids,
            deleted=False,
        ).order_by("-updated_at", "-id")[:100]
    )
    col_by_binding: dict[Any, Any] = {}
    for col in columns:
        col_by_binding.setdefault(col.source_id, col)
    runs = []
    cells_by_run = {}
    for b in bindings:
        bid = str(b.id)
        matched_col = col_by_binding.get(bid)
        # Only a decision judge stores probabilities; no other cell is read.
        if matched_col is None or not is_decision_model(judge_model_of(b, template)):
            continue
        col = matched_col
        cells = list(
            Cell.no_workspace_objects.filter(
                column=col,
                dataset_id=b.dataset_id,
                deleted=False,
            )
            .order_by("-updated_at", "-id")
            .only("row_id", "value_infos")[:5000]
        )
        entries = []
        seen = set()
        for cell in cells:
            rid = str(cell.row_id)
            if rid in seen:
                continue
            seen.add(rid)
            conf = _top_answer_probability(cell.value_infos)
            if conf is not None:
                entries.append({"row_id": rid, "confidence": conf})
        if entries:
            runs.append(
                {
                    "id": bid,
                    "label": f"{b.dataset.name} · {b.name}",
                    "dataset_id": str(b.dataset_id),
                    "experiment_id": None,
                }
            )
            cells_by_run[bid] = entries
    return build_confidence_histogram(cells_by_run, runs, selected_run_id=run_id)


def _latest_notes(rows):
    notes: dict[str, list[Any]] = {}
    for row_id, votes in rows.items():
        reviewers = set()
        notes[str(row_id)] = []
        for vote in votes:
            if vote.annotator_id in reviewers:
                continue
            reviewers.add(vote.annotator_id)
            if vote.notes:
                notes[str(row_id)].append(vote.notes)
    return notes


def selected_report(
    organization, workspace, selected, column, scores_query, *, include_pairs=False
):
    score_fields = ["dataset_row_id", "annotator_id", "value"]
    if include_pairs:
        score_fields.append("notes")
    scores = bounded(
        scores_query.filter(
            dataset_row__dataset_id=selected["dataset_id"],
            label_id=selected["label_id"],
        )
        .annotate(value_time=Coalesce("value_updated_at", "created_at"))
        .order_by("-value_time", "-created_at", "-id")
        .only(*score_fields),
        10000,
    )
    rows = defaultdict(list)
    for score in scores:
        rows[score.dataset_row_id].append(score)
    cells = bounded(
        Cell.no_workspace_objects.filter(
            workspace_filter(workspace, "dataset__workspace"),
            column=column,
            row_id__in=rows,
            dataset__organization=organization,
            dataset__deleted=False,
            dataset_id=F("column__dataset_id"),
            row__dataset_id=F("dataset_id"),
            row__deleted=False,
            column__deleted=False,
            deleted=False,
        )
        .order_by("-updated_at", "-id")
        .only("row_id", "value", "status"),
        20000,
    )
    latest_cells: dict[Any, Any] = {}
    for cell in cells:
        latest_cells.setdefault(cell.row_id, cell)
    numeric = selected["label_type"] in {"numeric", "star"}
    allowed_choices: set[str] | None = None
    if selected["label_type"] == "categorical":
        settings = (
            AnnotationsLabels.no_workspace_objects.filter(
                _on_dataset(workspace),
                id=selected["label_id"],
                organization=organization,
                deleted=False,
            )
            .values_list("settings", flat=True)
            .first()
            or {}
        )
        allowed_choices = set()
        for option in settings.get("options") or []:
            values = (
                [option.get("label"), option.get("value")]
                if isinstance(option, dict)
                else [option]
            )
            allowed_choices.update(str(value) for value in values if value is not None)
    pairs = []
    for row_id, votes in rows.items():
        human = consensus(votes, selected["label_type"])
        cell = latest_cells.get(row_id)
        judge = (
            stored_verdict(cell.value, numeric, allowed_choices)
            if cell and cell.status == "pass"
            else None
        )
        if human is not None and judge is not None:
            pairs.append({"row_id": str(row_id), "human": human, "judge": judge})
    pairs.sort(key=lambda pair: pair["row_id"])
    try:
        summary = statistics(pairs, numeric)
    except ValueError as exc:
        raise AgreementTooLarge(str(exc)) from exc
    return {
        **selected,
        **summary,
        "excluded": len(rows) - len(pairs),
        "disagreements": [p for p in pairs if p["human"] != p["judge"]][:100],
        # Internal callers need the complete population, not the capped list
        # of disagreements. The public stored-report contract stays unchanged.
        **({"pairs": pairs, "notes": _latest_notes(rows)} if include_pairs else {}),
    }
