"""The Tone story's re-score, for the Insights demo seed
(``seed_insights_demo``).

The eval story (``_insights_demo_scenarios.seed_eval_story``) explains
support-agent's Tone pass rate stepping down when Tone v4 went live. Its page
then offers "Re-score with both versions": the same rows of the eval scored
with the version before the change and the version after, which tells a
change in how the eval measures from a change in what it measures. This
module writes one such re-score, finished, as the app's own start writes it
(``tracer.services.why.rescore.start``) and its run then answers it:

- the re-score, with the rows read from the days before the change and the
  days from it (``ROWS_PER_SIDE`` each, the eval's own scored traces);
- two copies of Tone, one pinned to v3 and one to v4, each marked as the
  re-score's own so the eval lane leaves them out;
- the Instant eval task and run that asked both copies of every row, its
  rows, and each copy's result on each row.

v3 passes about ``OLD_PASS`` of the rows on both sides and v4 about
``NEW_PASS``: the rows did not change, the eval did, so the split reads the
whole move as the eval's. Every result comes from a hash of its row, never
from the seed's random stream.
"""

from __future__ import annotations

from datetime import timedelta

from model_hub.models.evals_metric import EvalTemplateVersion
from tracer.management.commands import _insights_demo_scenarios as scenarios
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalLogger, EvalTargetType

# Rows read on each side of the change, and how many days each side spans.
ROWS_PER_SIDE = 200
SIDE_DAYS = timedelta(days=3)
# Each version's pass share, the same on both sides.
OLD_PASS = 0.91
NEW_PASS = 0.79
UNIT = "traces"


def rescore_id(project_pk):
    return seed.seed_id(project_pk, "rescore", scenarios.EVAL_STORY)


def copy_id(project_pk, side: str):
    return seed.seed_id(project_pk, "rescore", scenarios.EVAL_STORY, side)


def task_id(project_pk):
    return seed.seed_id(project_pk, "rescore", scenarios.EVAL_STORY, "task")


def rescore_rows(projects_by_key: dict) -> dict:
    """The re-score's own rows, by model, for a reset: its run's task and
    the two pinned copies (the re-score goes with its explanation, the run
    and its rows with the task). The task's results and rows are taken out
    first, with the Ask runs' (``task_ids``)."""
    project = projects_by_key.get(scenarios.EVAL_STORY_EVAL[0])
    if project is None:
        return {}
    return {
        EvalTask: [task_id(project.id)],
        CustomEvalConfig: [copy_id(project.id, side) for side in ("old", "new")],
    }


def task_ids(projects_by_key: dict) -> list:
    project = projects_by_key.get(scenarios.EVAL_STORY_EVAL[0])
    return [task_id(project.id)] if project is not None else []


def _rows(plan, onset, end) -> tuple[dict, dict]:
    """``({side: [(trace id, root span id, time)]}, {side: (start, end)})``:
    the eval's scored traces (each unit's last, where its result is),
    ``ROWS_PER_SIDE`` a side in hash order, read from the days before the
    onset and the days from it, and those two windows."""
    from tracer.management.commands import _insights_demo_spans as spans

    project = plan.project
    windows = {
        "before": (onset - SIDE_DAYS, onset),
        "after": (onset, min(onset + SIDE_DAYS, end)),
    }
    found: dict[str, list] = {side: [] for side in windows}
    units = [*getattr(plan, "earlier", ()), *plan.units]
    for unit in units:
        entry = unit.entry
        if not scenarios.eval_logged(plan.spec.key, entry["index"]):
            continue
        at = entry["last_seen"]
        sides = [side for side, (lo, hi) in windows.items() if lo <= at < hi]
        if not sides:
            continue
        side = sides[0]
        last = len(seed._conversation(entry))
        trace = spans.trace_id(project.id, entry["unit_id"], last)
        root = spans.span_id(project.id, entry["unit_id"], last, "root")
        order = scenarios.draw(plan.spec.key, entry["index"], "rescore")
        found[side].append((order, trace, root, at))
    return {
        side: [row[1:] for row in sorted(rows)[:ROWS_PER_SIDE]]
        for side, rows in found.items()
    }, windows


def seed_rescore(seed_run, plan, explanation) -> str:
    """Writes the finished re-score of the eval story's explanation over
    ``plan``'s units (support-agent's, every unit written). Returns a line."""
    from tracer.models.why import RESCORE_CONFIG_KEY, WhyRescore
    from tracer.services.why import explanations
    from tracer.views.instant_eval import INSTANT_TASK_PREFIX

    project, timeline = seed_run.project, seed_run.timeline
    spec = next(e for e in scenarios.EVALS["support"] if e.key == "tone")
    onset = scenarios.changed_at(spec, timeline)
    config = CustomEvalConfig.objects.select_related("eval_template").get(
        pk=scenarios.eval_config_id(project.id, spec.key)
    )
    old_version, new_version = (
        EvalTemplateVersion.objects.get(
            pk=scenarios.eval_version_id(project.id, spec.key, number)
        )
        for number in spec.versions[-2:]
    )
    picked, windows = _rows(plan, onset, timeline.end)
    if min(len(rows) for rows in picked.values()) < 2:
        return "Why re-score: not written (too few scored rows)."
    rescore = WhyRescore.objects.create(
        id=rescore_id(project.id),
        explanation=explanation,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=seed_run.user,
        custom_eval_config=config,
        old_version=old_version,
        new_version=new_version,
        unit=UNIT,
        windows=explanations.plain(
            {
                side: {
                    "start": windows[side][0],
                    "end": windows[side][1],
                    "row_ids": [trace for trace, _, _ in picked[side]],
                }
                for side in picked
            }
        ),
        credits_estimate=0,
        status="completed",
    )
    copies = {}
    for side, version in (("old", old_version), ("new", new_version)):
        marked = dict(config.config or {})
        marked[RESCORE_CONFIG_KEY] = {
            "rescore_id": str(rescore.id),
            "explanation_id": str(explanation.pk),
            "source_config_id": str(config.pk),
            "side": side,
        }
        copies[side] = CustomEvalConfig.objects.create(
            id=copy_id(project.id, side),
            eval_template=config.eval_template,
            name=(
                f"{config.name} · {side} v{version.version_number} · "
                f"re-score {str(rescore.id)[:8]}"
            ),
            config=marked,
            mapping=config.mapping,
            project=project,
            filters=config.filters,
            model=version.model or "",
            pinned_version=version,
        )
    rows = [row for side in ("before", "after") for row in picked[side]]
    task = EvalTask.objects.create(
        id=task_id(project.id),
        project=project,
        name=f"{INSTANT_TASK_PREFIX} · Re-score {config.name}"[:255],
        filters={
            "project_id": str(project.id),
            "instant_eval_run": True,
            "instant_config_ids": [str(copies["old"].id), str(copies["new"].id)],
            "instant_ids": [trace for trace, _, _ in rows],
        },
        sampling_rate=100,
        spans_limit=len(rows),
        run_type=RunType.HISTORICAL,
        row_type=UNIT,
        status=EvalTaskStatus.COMPLETED,
        last_run=timeline.end,
    )
    task.evals.set([copies["old"], copies["new"]])
    InstantEvalRun.objects.create(
        eval_task=task,
        project=project,
        organization_id=project.organization_id,
        created_by=seed_run.user,
        unit=UNIT,
        row_type=UNIT,
        filters=[],
        population=len(rows),
        population_is_lower_bound=False,
        sample_size=None,
        rows_requested=len(rows),
        questions=2,
        credits_estimate=0,
        answers_synced=True,
    )
    InstantEvalRow.objects.bulk_create(
        [
            InstantEvalRow(
                task=task,
                row_id=trace,
                unit=UNIT,
                sample_rank=rank,
                time=at,
                trace_id=trace,
            )
            for rank, (trace, _, at) in enumerate(rows)
        ]
    )
    results = []
    for side, share in (("old", OLD_PASS), ("new", NEW_PASS)):
        copy = copies[side]
        for trace, root, _ in rows:
            passed = scenarios.draw("support", trace, f"rescore:{side}") < share
            results.append(
                EvalLogger(
                    id=seed.seed_id(project.id, "rescore", side, trace),
                    target_type=EvalTargetType.TRACE,
                    trace_id=trace,
                    observation_span_id=root,
                    eval_task_id=str(task.id),
                    custom_eval_config=copy,
                    eval_id=str(config.eval_template_id),
                    eval_type_id="CustomPromptEvaluator",
                    status="completed",
                    output_bool=passed,
                    output_float=1.0 if passed else 0.0,
                    eval_explanation=f"Tone: {'pass' if passed else 'fail'}.",
                    results_explanation={},
                )
            )
    EvalLogger.objects.bulk_create(results, batch_size=1000)
    WhyRescore.objects.filter(pk=rescore.pk).update(
        old_config=copies["old"], new_config=copies["new"], eval_task=task
    )
    before, after = (len(picked[side]) for side in ("before", "after"))
    return (
        f"Why re-score: Tone v{old_version.version_number} and "
        f"v{new_version.version_number} on {before} rows before the change and "
        f"{after} from it."
    )
