"""Does a frozen calibration set judge as well as today's live feedback search?

    python -m ee.agent_bench.calibration_check --organization <id> [--template <id> ...]
        [--verdicts --max-calls 400]

To be answered before an organization with corrections is switched to a v2 engine. A
frozen set does not know corrections that came after it. So the corrections of a
template are put in order of time and cut: the older part is the set, as if it had
been published then, and each later correction is a question with a known answer. For
that question the live search may use everything that was there before it, the frozen
one only the set. Nothing from later is ever shown, and never the correction itself.

Without ``--verdicts`` no model is asked: it only compares which corrections the two
searches choose. With it, the v2 judge answers each question twice, once with each
choice, and the person's own correction says who was right.

It only reads. No set is built or published, and only counts are printed.
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import sys
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from ee.agent_bench.stats import mcnemar_exact, wilson

MIN_CORRECTIONS = 10
FROZEN_SHARE = 0.5
_KINDS = {"Pass/Fail": "pass_fail", "score": "score", "choices": "choice"}
# (template, inputs, content blocks) -> the judge's verdict, None without one.
Judge = Callable[[Any, dict[str, str], list[Any]], Any]


@dataclass
class Question:
    feedback_id: str
    inputs: dict[str, str]
    corrected: str
    before: list[str]  # corrections that existed when it was made


@dataclass
class Choice:
    ids: list[str] = field(default_factory=list)
    blocks: list[Any] = field(default_factory=list)


def split_by_time(ids: Sequence[str], share: float = FROZEN_SHARE) -> int:
    """How many of the oldest corrections make the frozen set. At least five: a judge
    is shown up to five."""
    return max(5, int(len(ids) * share))


def _inputs_of(
    feedback_ids: Sequence[str], template: Any, organization_id: str
) -> dict[str, dict[str, str]]:
    """What was judged when each correction was made, as stored beside its vectors.
    Corrections with an image or a recording are left out."""
    from agentic_eval.core.database.ch_vector import ClickHouseVectorDB
    from agentic_eval.core.embeddings.embedding_manager import FEEDBACK_TABLE_NAME

    wanted = set(template.config.get("required_keys") or [])
    wanted |= set(template.config.get("optional_keys") or [])
    found: dict[str, dict[str, str]] = {}
    other_media: set[str] = set()
    db = ClickHouseVectorDB()
    try:
        rows = db.execute_read(
            f"SELECT metadata.key, metadata.value FROM {FEEDBACK_TABLE_NAME}"
            " WHERE deleted = 0 AND eval_id = %(eval_id)s"
            " AND metadata.value[indexOf(metadata.key, 'organization_id')]"
            " = %(organization_id)s"
            " AND metadata.value[indexOf(metadata.key, 'feedback_id')] IN %(ids)s",
            {
                "eval_id": str(template.id),
                "organization_id": organization_id,
                "ids": tuple(feedback_ids),
            },
        )
    finally:
        db.close()
    for keys, values in rows:
        stored = dict(zip(keys, values, strict=False))
        name = stored["feedback_id"]
        if stored.get("input_type") != "text":
            other_media.add(name)
        found.setdefault(name, {}).update(
            {key: stored[key] for key in wanted if stored.get(key)}
        )
    return {k: v for k, v in found.items() if v and k not in other_media}


def questions(template: Any, organization_id: str) -> tuple[list[str], list[Question]]:
    """The frozen part, oldest first, and the later corrections as questions."""
    from model_hub.models.evals_metric import Feedback
    from model_hub.services.eval_calibration import feedback_vector_revisions

    rows = list(
        Feedback.no_workspace_objects.filter(
            eval_template_id=template.id, organization_id=organization_id
        )
        .order_by("created_at", "id")
        .values_list("id", "value")
    )
    revisions = feedback_vector_revisions(
        [str(row[0]) for row in rows],
        eval_template_id=template.id,
        organization_id=organization_id,
    )
    kept = [(str(name), value) for name, value in rows if str(name) in revisions]
    if len(kept) < MIN_CORRECTIONS:
        return [], []
    ids = [name for name, _ in kept]
    cut = split_by_time(ids)
    inputs = _inputs_of(ids[cut:], template, organization_id)
    asked = [
        Question(name, inputs[name], value, ids[:position])
        for position, (name, value) in enumerate(kept)
        if position >= cut and name in inputs
    ]
    return ids[:cut], asked


def live_choice(template: Any, organization_id: str, asked: Question) -> Choice:
    """Today's search of the evaluation engine, over what existed at that time."""
    from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
    from agentic_eval.core.embeddings.feedback_image_guard import (
        process_feedback_examples_safely,
    )
    from model_hub.utils.optimization_feedback import DatasetFeedbackVectorDB

    manager = EmbeddingManager()
    manager.db_client.close()
    manager.db_client = DatasetFeedbackVectorDB(asked.before)
    try:
        examples = manager.retrieve_avg_rag_based_examples(
            eval_id=template.id,
            inputs=list(asked.inputs.values()),
            input_cols=list(asked.inputs),
            organization_id=organization_id,
            workspace_id=None,
        )
        blocks = process_feedback_examples_safely(
            manager,
            examples,
            inputs=list(asked.inputs),
            feedback_col_name="feedback_comment",
            corrected_label_col_name="feedback_value",
            organization_id=organization_id,
        )
    finally:
        manager.close()
    return Choice(
        [one[0]["feedback_id"] for one in examples], blocks if examples else []
    )


def frozen_choice(
    template: Any, organization_id: str, asked: Question, frozen: list[str]
) -> Choice:
    """The search of a v2 judge over a set of these corrections. The class is private
    to the service because everybody else must go through a published set, and
    publishing one is what this check must not do."""
    from model_hub.services.eval_calibration import (
        _FrozenSearch,
        feedback_vector_revisions,
    )

    revisions = feedback_vector_revisions(
        frozen, eval_template_id=template.id, organization_id=organization_id
    )
    search = _FrozenSearch(revisions, template.id, organization_id)
    try:
        columns = list(asked.inputs)
        examples = search.nearest(list(asked.inputs.values()), columns, None)
        blocks = search.written_out(examples, columns, None)
    finally:
        search.close()
    return Choice([one[0]["feedback_id"] for one in examples], blocks)


def check_template(
    template: Any, organization_id: str, judge: Judge | None = None
) -> dict[str, Any] | None:
    """Counts for one template, or None when it has too few corrections."""
    from model_hub.utils.judge_agreement import normalize_human, normalize_judge

    organization_id = str(organization_id)
    frozen, asked = questions(template, organization_id)
    if not frozen:
        return None
    output = template.config.get("output") or "Pass/Fail"
    kind = "choice" if template.choice_scores else _KINDS.get(output, "pass_fail")
    out: dict[str, Any] = {
        "template": str(template.id),
        "set_size": len(frozen),
        "questions": len(asked),
        "same_choice": 0,
        "shared_examples": 0.0,
        "without_examples": {"live": 0, "frozen": 0},
    }
    right = {"live": 0, "frozen": 0}
    only = {"live": 0, "frozen": 0}
    silent = judged = 0
    for one in asked:
        choices = {
            "live": live_choice(template, organization_id, one),
            "frozen": frozen_choice(template, organization_id, one, frozen),
        }
        live, old = set(choices["live"].ids), set(choices["frozen"].ids)
        out["same_choice"] += live == old
        out["shared_examples"] += len(live & old) / len(live | old) if live | old else 1
        for name, choice in choices.items():
            out["without_examples"][name] += not choice.ids
        truth = normalize_human(one.corrected, kind)
        if judge is None or truth is None:
            continue
        judged += 1
        hits = {}
        for name, choice in choices.items():
            answer = judge(template, one.inputs, choice.blocks)
            silent += answer is None
            label = None if answer is None else normalize_judge(answer, kind)
            hits[name] = label is not None and label == truth
            right[name] += hits[name]
        for name, rival in (("live", "frozen"), ("frozen", "live")):
            only[name] += hits[name] and not hits[rival]
    if asked:
        out["shared_examples"] = round(out["shared_examples"] / len(asked), 4)
    if judge is not None:
        out["verdicts"] = {
            "judged": judged,
            "right": right,
            "only_right_in": only,
            "without_verdict": silent,
            "p": mcnemar_exact(only["live"], only["frozen"]),
        }
    return out


def add_up(parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """All templates together, and what can be said about them."""
    n = sum(part["questions"] for part in parts)
    total: dict[str, Any] = {
        "templates": len(parts),
        "questions": n,
        "same_choice": sum(part["same_choice"] for part in parts),
    }
    verdicts = [part["verdicts"] for part in parts if "verdicts" in part]
    judged = sum(part["judged"] for part in verdicts)
    if judged:
        right = {
            name: sum(part["right"][name] for part in verdicts)
            for name in ("live", "frozen")
        }
        only = {
            name: sum(part["only_right_in"][name] for part in verdicts)
            for name in ("live", "frozen")
        }
        total["verdicts"] = {
            "judged": judged,
            "live": right["live"] / judged,
            "live_interval": wilson(right["live"], judged),
            "frozen": right["frozen"] / judged,
            "frozen_interval": wilson(right["frozen"], judged),
            "loss_by_freezing": (right["live"] - right["frozen"]) / judged,
            "p": mcnemar_exact(only["live"], only["frozen"]),
        }
    return total


def model_judge(recorder: Any, organization_id: str) -> Judge:
    """The v2 judge as the product builds it for this template, on the recorder."""
    from ee.agent_bench.judge.run import evaluator_class
    from ee.agent_bench.recorder import MODEL
    from ee.agent_runtime.contracts import EngineChoice
    from evaluations.engine.instance import create_eval_instance

    def judge(template: Any, inputs: dict[str, str], blocks: list[Any]) -> Any:
        tape = recorder.open_run(uuid.uuid4().hex)
        try:
            evaluator, _ = create_eval_instance(
                functools.partial(evaluator_class(), tape),
                template,
                model=MODEL,
                organization_id=organization_id,
            )
            # The organization is not switched yet: that is why this check runs.
            evaluator._choose_engine = lambda _: EngineChoice("python_v2", "setting")
            evaluator.check_internet = False
            keys = template.config.get("required_keys") or []
            optional = template.config.get("optional_keys") or []
            done = evaluator.run(
                **inputs, required_keys=keys, optional_keys=optional, few_shots=blocks
            )
            return done.eval_results[0]["data"]["result"]
        except Exception:  # noqa: BLE001 - counted as "without_verdict"
            return None
        finally:
            recorder.forget(tape)
            recorder.raise_if_halted()

    return judge


def _templates(organization_id: str, named: Sequence[str]) -> Iterator[Any]:
    from django.db.models import Count, Q

    from evaluations.constants import AGENT_EVALUATOR_TYPE_ID
    from model_hub.models.evals_metric import EvalTemplate, Feedback

    counted = (
        Feedback.no_workspace_objects.filter(organization_id=organization_id)
        .values("eval_template_id")
        .annotate(n=Count("id"))
        .filter(n__gte=MIN_CORRECTIONS)
        .values_list("eval_template_id", flat=True)
    )
    chosen = EvalTemplate.no_workspace_objects.filter(
        Q(organization_id=organization_id) | Q(organization__isnull=True),
        id__in=list(counted),
        config__eval_type_id=AGENT_EVALUATOR_TYPE_ID,
    )
    if named:
        chosen = chosen.filter(id__in=named)
    yield from chosen.order_by("id")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--organization", required=True, type=uuid.UUID)
    parser.add_argument("--template", nargs="*", default=[])
    parser.add_argument("--verdicts", action="store_true", help="asks the model")
    parser.add_argument("--max-calls", type=int, default=400)
    options = parser.parse_args()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    # Product logs can hold previews of what customers wrote.
    logging.disable(logging.CRITICAL)
    from ee.agent_bench.recorder import Recorder

    organization_id = str(options.organization)
    found = list(_templates(organization_id, options.template))

    def run(judge: Judge | None) -> list[dict[str, Any]]:
        checked = (check_template(one, organization_id, judge) for one in found)
        return [part for part in checked if part]

    if options.verdicts:
        # No log file: these are a customer's texts.
        with Recorder(max_calls=options.max_calls) as recorder:
            parts = run(model_judge(recorder, organization_id))
    else:
        parts = run(None)
    print(json.dumps({"templates": parts, "total": add_up(parts)}, indent=1))  # noqa: T201 - a command line tool
    return 0


if __name__ == "__main__":
    sys.exit(main())
