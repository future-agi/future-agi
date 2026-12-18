from typing import Any

"""Bounded, tenant-scoped join of saved eval cells and unified human scores."""

import json
import math
import random
from collections import defaultdict

from django.db.models import F, Q
from django.db.models.functions import Coalesce
from rest_framework.exceptions import APIException, NotFound, ValidationError

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.score import Score
from model_hub.services.eval_agreement_stats import (
    consensus,
    statistics,
    stored_verdict,
)


class AgreementTooLarge(APIException):
    status_code = 413
    default_detail = "Too many records for this report. Select a dataset or label."


def bounded(query, limit):
    result = list(query[: limit + 1])
    if len(result) > limit:
        raise AgreementTooLarge()
    return result


def agreement_report(
    organization, workspace, template_id, params, *, include_pairs=False
):
    if organization is None or workspace is None:
        raise NotFound("Evaluation not found.")
    scope = {"organization": organization, "workspace": workspace, "deleted": False}
    template = EvalTemplate.no_workspace_objects.filter(
        Q(**scope)
        | Q(organization__isnull=True, owner=OwnerChoices.SYSTEM.value, deleted=False),
        id=template_id,
    ).first()
    if template is None:
        raise NotFound("Evaluation not found.")
    for field, model in (("dataset_id", Dataset), ("label_id", AnnotationsLabels)):
        if (
            params.get(field)
            and not model.no_workspace_objects.filter(
                id=params[field], **scope
            ).exists()
        ):
            raise NotFound("Label source not found.")
    bindings_query = UserEvalMetric.no_workspace_objects.filter(
        template=template,
        dataset__organization=organization,
        dataset__workspace=workspace,
        dataset__deleted=False,
        column_deleted=False,
        **scope,
    ).select_related("dataset")
    if params.get("dataset_id"):
        bindings_query = bindings_query.filter(dataset_id=params["dataset_id"])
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
        **scope,
        source_type="dataset_row",
        score_source="human",
        annotator__isnull=False,
        dataset_row__deleted=False,
        dataset_row__dataset_id__in=[b.dataset_id for b in bindings.values()],
        dataset_row__dataset__organization=organization,
        dataset_row__dataset__workspace=workspace,
        dataset_row__dataset__deleted=False,
        label__deleted=False,
        label__organization=organization,
        label__workspace=workspace,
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
    include_mode = params.get("include")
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
    if include_mode == "pairs" and raw_pairs is not None:
        out["pairs"] = raw_pairs
        report["labelled_rows"] = [p["row_id"] for p in raw_pairs]
    if include_mode == "training" and raw_pairs is not None:
        tpl_cfg = template.config if isinstance(template.config, dict) else {}
        instructions = str(
            tpl_cfg.get("prompt")
            or tpl_cfg.get("instructions")
            or getattr(template, "description", "")
            or ""
        )
        out["training"] = build_training_split(
            eval_name=template.name,
            instructions=instructions,
            version_number=getattr(template, "version_number", None),
            report=report,
            pairs=raw_pairs,
            train_share=params.get("train_share"),
            validation_share=params.get("validation_share"),
            test_share=params.get("test_share"),
            seed=params.get("seed"),
            notes=notes,
        )
    if compare_model and raw_pairs is not None and not report.get("numeric"):
        binding = bindings.get(selected["binding_id"])
        current_model = _binding_judge_model(binding, template)
        candidate_verdicts = _stored_verdicts_for_model(
            organization,
            workspace,
            template,
            selected["dataset_id"],
            selected["label_type"],
            compare_model,
            [p["row_id"] for p in raw_pairs],
        )
        report["compare"] = build_compare_report(
            pairs=raw_pairs,
            current_judge_model=current_model,
            compare_judge_model=compare_model,
            candidate_verdicts=candidate_verdicts,
        )
    return out


def _binding_judge_model(binding, template):
    for container in (
        getattr(binding, "config", None),
        getattr(template, "config", None),
    ):
        if isinstance(container, dict):
            run_cfg = container.get("run_config")
            if isinstance(run_cfg, dict) and run_cfg.get("model"):
                return str(run_cfg["model"])
            if container.get("model"):
                return str(container["model"])
    return None


def _stored_verdicts_for_model(
    organization, workspace, template, dataset_id, label_type, model_name, row_ids
):
    """Read stored verdicts for a sibling binding configured with ``model_name``."""
    scope = {"organization": organization, "workspace": workspace, "deleted": False}
    siblings = UserEvalMetric.no_workspace_objects.filter(
        template=template,
        dataset_id=dataset_id,
        column_deleted=False,
        **scope,
    )
    target_binding = None
    for candidate in siblings:
        if _binding_judge_model(candidate, template) == model_name:
            target_binding = candidate
            break
    if target_binding is None:
        return {}
    column = (
        Column.no_workspace_objects.filter(
            source="evaluation",
            source_id=str(target_binding.id),
            dataset_id=dataset_id,
            deleted=False,
        )
        .order_by("-updated_at", "-id")
        .first()
    )
    if column is None:
        return {}
    numeric = label_type in {"numeric", "star"}
    cells = (
        Cell.no_workspace_objects.filter(
            column=column,
            row_id__in=row_ids,
            dataset_id=dataset_id,
            deleted=False,
        )
        .order_by("-updated_at", "-id")
        .only("row_id", "value", "status")
    )
    verdicts = {}
    for cell in cells:
        rid = str(cell.row_id)
        if rid in verdicts or cell.status != "pass":
            continue
        verdict = stored_verdict(cell.value, numeric, None)
        if verdict is not None:
            verdicts[rid] = verdict
    return verdicts


def build_training_split(
    *,
    eval_name,
    instructions,
    version_number,
    report,
    pairs,
    train_share,
    validation_share,
    test_share,
    seed,
    notes=None,
):
    """Build a deterministic, stratified train/validation/test export payload."""
    try:
        t_share = int(train_share)
        v_share = int(validation_share)
        s_share = int(test_share)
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
            row_notes = notes_map.get(rid) or []
            verdict_text = str(item["human"])
            if row_notes:
                verdict_text = (
                    f"{verdict_text} ({'; '.join(str(n) for n in row_notes)})"
                )
            rows.append(
                {
                    "row_id": rid,
                    "row_no": row_no,
                    "split": split_name,
                    "user": f"Row {rid}",
                    "assistant": verdict_text,
                    "human": item["human"],
                    "judge": item["judge"],
                }
            )
    return {
        "eval_name": eval_name or "",
        "dataset_name": (report or {}).get("dataset_name") or "",
        "version_number": version_number,
        "instructions": instructions or "",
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
    candidate_verdicts,
    scored_usd=None,
):
    """Compare a candidate judge's verdicts against both reviewers and the current judge."""
    verdict_map = candidate_verdicts or {}
    current_stats = statistics(pairs, numeric=False)
    other_pairs = [
        {"row_id": p["row_id"], "human": p["human"], "judge": verdict_map[p["row_id"]]}
        for p in pairs
        if p["row_id"] in verdict_map and verdict_map[p["row_id"]] is not None
    ]
    other_stats = statistics(other_pairs, numeric=False)
    jvj_pairs = [
        {"row_id": p["row_id"], "human": p["judge"], "judge": verdict_map[p["row_id"]]}
        for p in pairs
        if p["row_id"] in verdict_map and verdict_map[p["row_id"]] is not None
    ]
    jvj_stats = statistics(jvj_pairs, numeric=False)
    differ_rows = [p["row_id"] for p in jvj_pairs if p["human"] != p["judge"]]
    return {
        "judge_model": compare_judge_model,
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
        "judge_calls": len(pairs) + len(other_pairs),
        "scored_usd": scored_usd or {"current": 0.0, "other": 0.0},
    }


def _extract_confidence(raw):
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val if math.isfinite(val) and 0.0 <= val <= 1.0 else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped.startswith("{"):
            return None
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return None
        if isinstance(parsed, dict):
            for key in ("confidence", "top_probability", "probability"):
                raw_val = parsed.get(key)
                if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                    fval = float(raw_val)
                    if math.isfinite(fval) and 0.0 <= fval <= 1.0:
                        return fval
    return None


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


def confidence_report(organization, workspace, template_id, *, run_id=None):
    """Read stored decision-confidence histograms across tenant-scoped bindings."""
    if organization is None or workspace is None:
        raise NotFound("Evaluation not found.")
    scope = {"organization": organization, "workspace": workspace, "deleted": False}
    template = EvalTemplate.no_workspace_objects.filter(
        Q(**scope)
        | Q(organization__isnull=True, owner=OwnerChoices.SYSTEM.value, deleted=False),
        id=template_id,
    ).first()
    if template is None:
        raise NotFound("Evaluation not found.")
    bindings = list(
        UserEvalMetric.no_workspace_objects.filter(
            template=template,
            dataset__organization=organization,
            dataset__workspace=workspace,
            dataset__deleted=False,
            column_deleted=False,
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
        if matched_col is None:
            continue
        col = matched_col
        cells = list(
            Cell.no_workspace_objects.filter(
                column=col,
                dataset_id=b.dataset_id,
                deleted=False,
            )
            .order_by("-updated_at", "-id")
            .only("row_id", "value")[:5000]
        )
        entries = []
        seen = set()
        for cell in cells:
            rid = str(cell.row_id)
            if rid in seen:
                continue
            seen.add(rid)
            conf = _extract_confidence(cell.value)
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
            column=column,
            row_id__in=rows,
            dataset__organization=organization,
            dataset__workspace=workspace,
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
                id=selected["label_id"],
                organization=organization,
                workspace=workspace,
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
