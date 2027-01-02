"""A completed report that compares two groups, for the Insights demo seed.

A change explanation's Report starts a report that compares two groups: the
units that ran a prompt version against the ones that ran the earlier
versions (``scope["compare"]`` with its ``split``). A run can't complete on a
stack without the models Insights reads with, so the demo's comparison is
seeded: ``seed_compare_report`` copies the analysed units of a completed
report (the seed's usage report, ``seed_insights_demo.seed_report``), puts
each in its group with ``group_of`` and saves a new report on the same
project whose scope compares the two groups. Its categories are measured
again over the copies (``ee.agenthub.insights.stats.measure``), and what
differs between the groups is written by the report stage itself
(``ee.agenthub.insights.contrast``) from the numbers alone, as a run whose
model can't be reached writes it. The findings are its statements.

The seed builder calls it once the usage report is saved, for example:

    seed_compare_report(
        seed_report(seed),
        question="What do Prompt v2.4 sessions do differently from earlier versions?",
        groups={"a": "Prompt v2.4", "b": "earlier versions"},
        group_of=by_attribute("prompt_version", "v2.4"),
        split={"lane": "prompt", "value": str(version_pk)},
    )

Its ids are derived from the source run's, so a reseed replaces the same rows.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from django.db import transaction

from tracer.models.insights import InsightConfig, InsightRun, InsightUnit

NAMESPACE = uuid.UUID("6f0d5c7e-2d1b-4b8e-9a51-0c7a9c2f4e31")
GROUPS = ("a", "b")


def compare_config_id(source_run_id) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, f"compare-config:{source_run_id}")


def compare_run_id(source_run_id) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, f"compare-run:{source_run_id}")


def by_attribute(key: str, value: str):
    """``group_of`` for a split by a report attribute the units carry (the
    seed's units carry ``prompt_version``): "a" for ``value``, "b" for any
    other value, no group without one."""

    def group_of(unit) -> str | None:
        found = ((unit.facets or {}).get("attributes") or {}).get(key)
        if found in (None, ""):
            return None
        return "a" if str(found) == value else "b"

    return group_of


def in_category(group_of, category_id: str):
    """``group_of`` limited to one category of the source report (its own
    units or its subcategories'), as a change explanation's Report reads
    only the topic that moved: no group for a unit elsewhere."""

    def grouped(unit) -> str | None:
        if category_id not in (unit.category_id, unit.sub_category_id):
            return None
        group: str | None = group_of(unit)
        return group

    return grouped


def _row(unit: InsightUnit, group: str) -> dict:
    return {
        "key": str(unit.pk),
        "unit_id": unit.unit_id,
        "user_id": unit.user_id,
        "session_id": unit.session_id,
        "time": unit.time.isoformat() if unit.time else "",
        "summary": unit.summary,
        "facets": unit.facets or {},
        "metrics": {**(unit.metrics or {}), "group": group},
        "category_id": unit.category_id,
        "sub_category_id": unit.sub_category_id,
    }


def _findings(contrast: dict) -> list[dict]:
    """The report's findings: a statement per difference, notable ones first,
    in the shape the built-in summary writes."""
    by_id = {d["id"]: d for d in contrast["differences"]}
    findings = []
    for statement in contrast["statements"]:
        difference = by_id[statement["difference_id"]]
        findings.append(
            {
                "headline": statement["headline"],
                "detail": statement["detail"],
                "action": "",
                "severity": "high" if difference["notable"] else "medium",
                "category_ids": [difference["category_id"]],
                "refs": [],
                "evidence": [],
            }
        )
    return findings


def seed_compare_report(
    source_run: InsightRun,
    *,
    question: str,
    groups: dict,
    group_of,
    split: dict | None = None,
    windows: dict | None = None,
    population_size: int | None = None,
) -> InsightRun:
    """Save a completed report comparing two groups of ``source_run``'s
    analysed units. ``groups`` names them (``{"a": label, "b": label}``);
    ``group_of(unit)`` gives each unit's group ("a", "b" or None to leave it
    out). ``split`` is what tells them apart in the app (``{lane, value}``,
    as a change explanation's Report sends it); without one, ``windows``
    (``{"a": [start, end], "b": [...]}``, ISO times) must give each group its
    days. ``population_size`` is what the copies were sampled from when
    ``group_of`` reads only part of the source (one topic); the source's
    otherwise. Replaces an earlier seed of the same source."""
    from ee.agenthub.insights import contrast
    from ee.agenthub.insights.llm import Spend
    from ee.agenthub.insights.stats import measure

    source = InsightRun.no_workspace_objects.select_related("config").get(
        id=source_run.id
    )
    taxonomy = (source.result or {}).get("taxonomy") or {"tops": [], "subs": []}
    attributes = (source.settings or {}).get("attributes") or []
    picked = []
    for unit in InsightUnit.objects.filter(
        run=source, status="done", included=True
    ).order_by("pk"):
        group = group_of(unit)
        if group in GROUPS:
            picked.append((unit, group))
    compare = {
        name: {
            "label": str(groups[name])[:80],
            **({"window": list(windows[name])} if windows else {}),
        }
        for name in GROUPS
    }
    if split:
        compare["split"] = {"lane": split["lane"], "value": str(split["value"])}
    scope = {**(source.scope or {}), "compare": compare}
    compared = contrast.compare_of(scope)
    if compared is None:
        raise ValueError("Give the groups a split or both their windows.")

    population = (
        population_size if population_size is not None else source.population_size
    )
    rows = [_row(unit, group) for unit, group in picked]
    measured = measure(rows, taxonomy["tops"], taxonomy["subs"], attributes)
    for category in measured["categories"]:
        category["has_children"] = bool(category.get("children"))
    measured["categories"] = [
        c for c in measured["categories"] if c["stats"]["count"] > 0
    ]
    result = {
        **measured,
        "taxonomy": taxonomy,
        "sample_size": len(rows),
        "population_size": population,
        "excluded": 0,
        "failed": 0,
        "skipped": 0,
        "engine": {"kind": "synthetic"},
    }
    run_id = compare_run_id(source.id)
    result["contrast"] = contrast.contrast(
        SimpleNamespace(id=run_id, unit=source.unit, settings={"question": question}),
        result,
        rows,
        {},
        Spend(),
        compared,
        use_model=False,
    )
    findings = _findings(result["contrast"])
    result["summary"] = {
        "title": question,
        "findings": findings,
        "key_points": [],
        "highlights": [],
        "examples": [],
        "verification": {"numbers": True, "quotes": False, "audit": False},
        "status": "complete" if findings else "failed",
        **({} if findings else {"error": "empty"}),
    }
    result["report_status"] = "complete" if findings else "partial"

    config_id = compare_config_id(source.id)
    with transaction.atomic():
        InsightRun._base_manager.filter(id=run_id).delete()
        InsightConfig._base_manager.filter(id=config_id).delete()
        config = InsightConfig.no_workspace_objects.create(
            id=config_id,
            project_id=source.project_id,
            organization_id=source.organization_id,
            workspace_id=source.workspace_id,
            created_by_id=source.created_by_id,
            name=question,
            unit=source.unit,
            lens="custom",
            question=question,
            sample_size=len(rows) or source.sample_size,
            attributes=attributes,
            taxonomy=taxonomy,
            scope=scope,
        )
        run = InsightRun.no_workspace_objects.create(
            id=run_id,
            config=config,
            project_id=source.project_id,
            organization_id=source.organization_id,
            workspace_id=source.workspace_id,
            created_by_id=source.created_by_id,
            status="completed",
            stage="done",
            unit=source.unit,
            scope=scope,
            settings={
                **(source.settings or {}),
                "lens": "custom",
                "name": question,
                "question": question,
            },
            population_size=population,
            sample_size=len(rows),
            analysed_count=len(rows),
            taxonomy_mode="discover",
            result=result,
            started_at=source.started_at,
            finished_at=source.finished_at,
            source_created_at=source.source_created_at,
        )
        InsightUnit.objects.bulk_create(
            [
                InsightUnit(
                    run=run,
                    unit_id=unit.unit_id,
                    label=unit.label,
                    user_id=unit.user_id,
                    session_id=unit.session_id,
                    time=unit.time,
                    excerpt=unit.excerpt,
                    content=unit.content,
                    summary=unit.summary,
                    lens_answer=unit.lens_answer,
                    topic=unit.topic,
                    facets=unit.facets,
                    metrics={**(unit.metrics or {}), "group": group},
                    included=True,
                    category_id=unit.category_id,
                    sub_category_id=unit.sub_category_id,
                    status="done",
                )
                for unit, group in picked
            ],
            batch_size=500,
        )
    return run
