"""Annotation labels and human scores for the Insights demo seed.

The hub's filters list a project's annotation labels beside its evals, with
an Annotator row first (SPEC-v7-filters §13): "Resolution quality"
(categorical), "Helpful" (thumbs) and "Rating" (stars), and a note. A seed
with spans had none, so those rows and their value controls had nothing to
filter. support-agent now gets the three labels (notes allowed), and a
reviewer's scores on a share of this week's spanned sessions: each on the
session's last trace, where it ended, as a trace-level score the
annotation queue writes. The values follow how the session ended, so the
filters agree with Topics: a resolved session reads Resolved, Helpful up and
4 or 5 stars; a failed one Not resolved (or Partly), mostly down and 1 to 3
stars, with a note on the release's own failures.

Which sessions and every value come from a hash of the session, so the
seed's random stream stays as it was. The reviewer is the user the seed is
run for, or the organization's first owner. A reset takes the labels out,
and their scores with them.
"""

from __future__ import annotations

import hashlib

from django.utils import timezone

from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.management.commands import _insights_demo_spans as spans

MARK = "seed_insights_demo:annotations"
# The projects that get them, by spec key.
PROJECTS = frozenset({"support"})
# The share of this week's spanned sessions a reviewer scored.
SHARE = 0.04
QUALITY = "Resolution quality"
HELPFUL = "Helpful"
RATING = "Rating"
QUALITY_OPTIONS = ("Resolved", "Partly resolved", "Not resolved")
# (key, name, type, settings)
LABELS: tuple[tuple[str, str, str, dict], ...] = (
    (
        "quality",
        QUALITY,
        "categorical",
        {
            "rule_prompt": "",
            "multi_choice": False,
            "options": [{"label": option} for option in QUALITY_OPTIONS],
            "auto_annotate": False,
            "strategy": None,
        },
    ),
    ("helpful", HELPFUL, "thumbs_up_down", {}),
    ("rating", RATING, "star", {"no_of_stars": 5}),
)
RELEASE_NOTE = "Said the refund was issued while the refund tool still showed pending."
FAILED_NOTE = "The customer had to ask again; the answer did not settle it."


def _seed_id(*parts):
    from tracer.management.commands.seed_insights_demo import seed_id

    return seed_id(*parts)


def label_id(project_pk, key: str):
    return _seed_id(project_pk, "annotation-label", key)


def label_ids(projects_by_key: dict) -> list:
    """The labels the seed writes, for a reset: their scores go with them."""
    return [
        label_id(project.id, key)
        for spec_key, project in projects_by_key.items()
        if spec_key in PROJECTS
        for key, *_ in LABELS
    ]


def draw(unit_id: str, salt: str) -> float:
    """A fixed number in [0, 1) for one session and one use."""
    digest = hashlib.sha256(f"{MARK}:{salt}:{unit_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def scored(entry: dict) -> bool:
    return draw(entry["unit_id"], "scored") < SHARE


def values(entry: dict) -> dict:
    """``{label key: Score.value}`` for one session, from how it ended."""
    outcome = entry["outcome"]
    resolved = outcome == "resolved"
    if resolved:
        quality = "Resolved"
    elif outcome == "partially_resolved":
        quality = "Partly resolved"
    else:
        quality = "Not resolved"
    # A reviewer mostly agrees with how it ended; now and then not.
    helpful = resolved != (draw(entry["unit_id"], "helpful") < 0.08)
    stars = (4, 5) if resolved else (1, 2, 3)
    rating = stars[int(draw(entry["unit_id"], "rating") * len(stars))]
    return {
        "quality": {"selected": [quality]},
        "helpful": {"value": "up" if helpful else "down"},
        "rating": {"rating": rating},
    }


def note(entry: dict) -> str | None:
    """A reviewer's note on a session the release broke, and on some other
    failed ones."""
    if entry.get("release_failure"):
        return RELEASE_NOTE
    if entry["outcome"] != "resolved" and draw(entry["unit_id"], "note") < 0.3:
        return FAILED_NOTE
    return None


def _labels(project) -> dict:
    found = {}
    for key, name, kind, settings in LABELS:
        label = AnnotationsLabels(
            id=label_id(project.id, key),
            name=name,
            type=kind,
            settings=settings,
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            project=project,
            allow_notes=True,
            description=f"{name}, scored by a reviewer.",
        )
        label.validate_settings()
        label.save(force_insert=True)
        found[key] = label
    return found


def seed_annotations(plans, user) -> list[str]:
    """The labels, and a reviewer's scores on a share of each spanned
    session project's sessions this week. A line for each project."""
    lines = []
    for plan in plans:
        if plan.spec.key not in PROJECTS:
            continue
        if spans.SPANNED.get(plan.spec.key) != spans.SESSIONS:
            continue
        project = plan.project
        labels = _labels(project)
        rows = []
        for unit in plan.units:
            entry = unit.entry
            if not scored(entry):
                continue
            last = len(spans.seed._conversation(entry))
            trace = spans.trace_id(project.id, entry["unit_id"], last)
            remark = note(entry)
            for key, value in values(entry).items():
                rows.append(
                    Score(
                        id=_seed_id(project.id, "annotation", key, trace),
                        source_type="trace",
                        trace_id=trace,
                        label=labels[key],
                        value=value,
                        annotator=user,
                        notes=remark if key == "quality" else None,
                        organization_id=project.organization_id,
                        workspace_id=project.workspace_id,
                        tracer_project_id=project.id,
                        value_updated_at=entry["last_seen"],
                    )
                )
        Score.objects.bulk_create(rows, batch_size=1000)
        stamps = {row.pk: row.value_updated_at or timezone.now() for row in rows}
        spans.seed.stamp_rows(Score, stamps)
        sessions = len(rows) // max(1, len(LABELS))
        lines.append(
            f"{plan.spec.name}: {len(LABELS)} annotation labels, scored on "
            f"{sessions:,} sessions by a reviewer."
        )
    return lines
