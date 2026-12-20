"""Deterministic, synthetic support traffic for an isolated E2E organization.

Compute the real report statistics and change tests from the same sessions
inserted for drilldown. No customer data, network calls or model credentials.
"""
import json
import os
import random
from datetime import timedelta
from uuid import uuid5

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
django.setup()

from django.db import transaction
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from ee.agenthub.insights.stats import compare_runs, measure
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.project import Project
from tracer.models.why import ChangeMarker, WhyExplanation
from tracer.services.clickhouse.v2.deterministic_id import deterministic_trace_session_id
from tracer.services.why import change_points, compare, decompose, explain, explanations, lanes
from tracer.services.why.collectors import agent

# ID, title, sessions/day, stable resolution rate, example questions.
TOPICS = [
    ("refunds", "Refund status", 13, .92, [
        "My return arrived last week. When should the credit reach my card?",
        "How do I track a refund after sending my order back?",
        "My bank still shows a pending refund. Has it been issued?",
    ]),
    ("orders", "Track an order", 10, .91, [
        "Can I see the latest tracking update for my delivery?",
        "Why has my package been at the same depot for three days?",
    ]),
    ("returns", "Start a return", 8, .83, [
        "The jacket is too small. Can I print a return label?",
        "Where should I drop off my return?",
    ]),
    ("address", "Change delivery address", 7, .71, [
        "My order has the wrong apartment number. Can I fix it?",
        "Can I have this delivered to my office instead?",
    ]),
    ("billing", "Duplicate charge", 5, .66, [
        "I see two charges on my card but only one order.",
        "Will the second charge disappear when my order ships?",
    ]),
    ("delivery", "Missing package", 4, .61, [
        "It says delivered but I cannot find the package.",
        "Can you share the photo from the courier?",
    ]),
    ("discount", "Apply a discount", 4, .86, [
        "My welcome code did not apply at checkout.",
        "Can I use store credit with this coupon?",
    ]),
    ("account", "Reset password", 3, .94, [
        "My password reset link has expired.",
        "The sign-in email has not arrived. Can you send it again?",
    ]),
    ("invoice", "Download invoice", 2, .95, [
        "I need a copy of the invoice for my last order.",
        "Where can I find a receipt with the tax breakdown?",
    ]),
    ("cancel", "Cancel subscription", 0, .45, [
        "I want to stop my monthly box before the next renewal.",
        "Can I cancel just the subscription and keep my account?",
    ]),
]
ATTRIBUTES = [
    {"key": "prompt_version", "type": "string", "description": "Prompt revision"},
    {"key": "channel", "type": "string", "description": "Customer support channel"},
    {"key": "region", "type": "string", "description": "Delivery region"},
]
SUBS = [
    ("card", "Card refunds"), ("pending", "Pending returns"), ("bank", "Bank delays"),
]
ROLLOUT_DAY = 8
ROLL_OUT = [0] * ROLLOUT_DAY + [.42, .51, .58, .61, .63, .65]
REPORT = "What do customers need help with?"


def generate(start, current):
    rng = random.Random(721 if current else 615)
    ratings = random.Random(511 if current else 418)
    rows = []
    for day in range(14):
        for key, name, daily, rate, prompts in TOPICS:
            if key == "cancel":
                count = [0] * 6 + [1, 2, 3, 5, 8, 9, 12, 15]
                n = count[day] if current else 0
            else:
                n = daily + rng.choice([-1, 0, 0, 1])
                if current and key == "refunds" and day >= ROLLOUT_DAY:
                    n += 17
            on_new = round(ROLL_OUT[day] * n) if current else 0
            # Draw the two cohorts separately to keep the regression and
            # small control group legible even with fewer than 1,000 rows.
            for new, size in [(False, n - on_new), (True, on_new)]:
                target = .25 if key == "refunds" and new else rate
                resolved = int(target * size + rng.random())
                statuses = ["resolved"] * resolved + rng.choices(
                    ["partially_resolved", "escalated", "unresolved", "abandoned"],
                    weights=[3, 3, 5, 1], k=size - resolved,
                )
                rng.shuffle(statuses)
                for outcome in statuses:
                    which = rng.randrange(len(prompts))
                    text = prompts[which]
                    instant = start + timedelta(days=day, seconds=rng.randrange(86400))
                    sid = f"support-{instant:%y%m%d}-{len(rows):04d}"
                    failed = outcome != "resolved"
                    response = {
                        "resolved": "The agent verified the order and confirmed the next step.",
                        "partially_resolved": "The agent explained the policy but did not confirm the date.",
                        "escalated": "The customer asked to speak with a specialist.",
                        "unresolved": "The agent repeated the question instead of checking the order.",
                        "abandoned": "The customer left before the agent completed the lookup.",
                    }[outcome]
                    attrs = {
                        "prompt_version": "v2.4" if new else "v2.3",
                        "channel": rng.choice(["Web", "Web", "Mobile", "Email"]),
                        "region": rng.choice(["North America", "Europe", "Asia Pacific"]),
                    }
                    # Resolution does not imply satisfaction. An otherwise
                    # successful case can end neutrally, and some customers
                    # still leave positive feedback after a handoff.
                    score = rng.choice([1, 2, 3] if failed else [4, 4, 5])
                    if ratings.random() < .19:
                        score = 4 if failed else 3
                    rows.append({
                        "unit_id": sid, "session_id": sid,
                        "user_id": f"customer-{rng.randrange(480):04d}",
                        "label": name, "time": instant,
                        "excerpt": text, "summary": text, "lens_answer": name,
                        "content": f"Customer: {text}\nSummary: {response}",
                        "topic": name, "category_id": key,
                        "sub_category_id": SUBS[which][0] if key == "refunds" else "",
                        "metrics": {
                            "turns": rng.randint(4, 9) if failed else rng.randint(2, 5),
                            "errors": int(failed and rng.random() < .31),
                            "latency_ms": rng.randint(450, 1600) + (1300 if failed else 0),
                            "cost": round(rng.uniform(.008, .044) + (.036 if failed else 0), 5),
                        },
                        "facets": {
                            "outcome": outcome, "failure_present": failed,
                            "sentiment": score,
                            "attributes": attrs,
                        },
                    })
    return rows


def category(key, name, parent=None):
    return {
        "id": key, "name": name, "description": "", "status": "active",
        "level": 2 if parent else 1, "parent_id": parent,
        "children": [sid for sid, _ in SUBS] if key == "refunds" else [],
        "has_children": key == "refunds",
    }


def create_run(config, common, start, rows, previous=None):
    # Same identity as fi-collector, so a topic hands the original session
    # to Ask and Observe when this journey also sends the source traces.
    for row in rows:
        sid = row["session_id"]
        row["metrics"]["external_session_id"] = sid
        row["session_id"] = row["unit_id"] = str(deterministic_trace_session_id(common["project"].pk, sid))
    ids = {row["category_id"] for row in rows}
    tops = [category(k, name) for k, name, *_ in TOPICS if k in ids]
    subs = [category(k, name, "refunds") for k, name in SUBS]
    units = [
        {**row, "key": row["unit_id"], "time": row["time"].isoformat()}
        for row in rows
    ]
    result = measure(units, tops, subs, ATTRIBUTES)
    count = len(rows)
    end = start + timedelta(days=14)
    scope = {"preset": "Custom", "filters": [], "window": [start.isoformat(), end.isoformat()]}
    result.update({
        "taxonomy": {"tops": tops, "subs": subs},
        "sample_size": count, "population_size": count,
        "excluded": 0, "failed": 0, "skipped": 0,
        "engine": {"kind": "synthetic"},
    })
    refund = result["categories"][0]["stats"]
    refund_rate = refund["outcomes"]["resolved"] / refund["count"]
    findings = []
    if previous:
        changes = compare_runs(result, previous.result)
        changes.update(previous_run_id=str(previous.id), previous_finished_at=previous.finished_at.isoformat())
        result["changes"] = changes
        old = previous.result["categories"][0]["stats"]
        old_rate = old["outcomes"]["resolved"] / old["count"]
        findings.append({
            "headline": f"Refund resolution fell from {old_rate:.0%} to {refund_rate:.0%}.",
            "detail": "Compare the two prompt versions in the refund conversations.",
            "severity": "high", "action": "", "category_ids": ["refunds"], "refs": [], "evidence": [],
        })
        new_count = sum(row["category_id"] == "cancel" for row in rows)
        findings.append({
            "headline": f"Subscription cancellations appeared in {new_count} conversations.",
            "detail": "These requests were absent from the previous report.",
            "severity": "medium", "action": "", "category_ids": ["cancel"], "refs": [], "evidence": [],
        })
    result["summary"] = {"title": REPORT, "findings": findings, "highlights": [], "examples": []}
    run = InsightRun.objects.create(
        config=config, **common, unit="sessions", status="completed", stage="done", scope=scope,
        settings={"lens": "usage", "name": REPORT, "question": REPORT,
                  "attributes": ATTRIBUTES, "sampling": "all"},
        population_size=count, sample_size=count, analysed_count=count,
        taxonomy_mode="classify" if previous else "discover",
        result=result, started_at=end - timedelta(minutes=2), finished_at=end,
        source_created_at=start,
    )
    InsightRun.no_workspace_objects.filter(pk=run.pk).update(created_at=end)
    InsightUnit.objects.bulk_create(
        [InsightUnit(run=run, status="done", included=True, **row) for row in rows],
        batch_size=200,
    )
    return run


def explain_refunds(common, start, rows, label, passes):
    """Save a synthetic eval snapshot using the product's analysis functions.

    The two cohorts are the actual v2.3 and v2.4 refund sessions. Each
    session supplies a single pass/fail value, so count and weight coincide.
    """
    end = start + timedelta(days=14)
    rollout = start + timedelta(days=ROLLOUT_DAY)
    days = [start + timedelta(days=i) for i in range(14)]
    daily = {day: [] for day in days}
    regions = {}
    for row in rows:
        if row["category_id"] != "refunds":
            continue
        day = row["time"].replace(hour=0, minute=0, second=0, microsecond=0)
        attrs = row["facets"]["attributes"]
        value = 100 if passes(row) else 0
        daily[day].append((attrs["prompt_version"] == "v2.4", value))
        region = attrs["region"]
        segment = regions.setdefault(region, decompose.Segment(region, "value"))
        if day < rollout:
            segment.n0 += 1
            segment.s0 += value
            segment.q0 += value**2
        else:
            segment.n1 += 1
            segment.s1 += value
            segment.q1 += value**2
    points, ramp, cells = [], [], []
    for day, sample in daily.items():
        count = len(sample)
        points.append({"t": day, "n": count, "value": sum(x for _, x in sample) / count})
        if day < rollout:
            continue
        ramp.append({"t": day, "share": sum(new for new, _ in sample) / count})
        for had in (True, False):
            values = [x for new, x in sample if new == had]
            n = len(values)
            cells.append({
                **dict.fromkeys(compare.SUMS, 0),
                "day": day, "had": had, "traces": n, "m_sum": n, "m_sq": n,
                "y_sum": sum(values), "ym_sum": sum(values), "y_sq": sum(x**2 for x in values),
            })
    change = change_points.split_at(points, rollout)
    gap = compare._stratified(cells, [compare.DAY])
    assert gap is not None, "The synthetic comparison needs both versions on each day"
    sides = {}
    for had, key in [(True, "with"), (False, "without")]:
        sums = compare._sums([cell for cell in cells if cell["had"] == had])
        sides[key] = {**compare._side(sums), "ci": gap["ci_" + key]}
    origin = "Saved prompt version"
    event = lanes.event("prompt", "support-v2.4", rollout, "Prompt v2.4", origin, ramp=ramp)
    event["diff"] = [
        {"op": "-", "text": "Look up the refund using the customer's order number."},
        {"op": "+", "text": "Ask the customer to confirm the order number before lookup."},
    ]
    comparisons = {event["id"]: {
        **sides, "effect": gap["gap"],
        "p": compare.p_value(gap["gap"], gap["ci_with"], gap["ci_without"]),
        "share": sides["with"]["items"] / sum(item["items"] for item in sides.values()),
    }}
    release_origin, releases = agent.collect(common["project"], start, end, None)
    events = [event, *releases]
    sources = lanes.source_states({"prompt": origin, "agent": release_origin})
    answer = explain.explain(change, sources, events, comparisons, bucket="day", metric=label)
    split = decompose.split(list(regions.values()), rate=True)
    request = explanations.request_for(
        {"type": "eval_metric", "id": str(uuid5(common["project"].id, label)), "output": "PASS_FAIL"},
        label, start, end, "day",
    )
    result = explanations.plain({
        "series": {"points": points, "unit": "%"}, "change": change,
        "events": events, "lanes": sources, "comparisons": comparisons,
        "decompose": {"segment_key": "attr:region", "split": {**split, "unit": "%"}},
        **answer,
    })
    return WhyExplanation.no_workspace_objects.create(
        **common, status="completed", stage="done", request=request, result=result, snapshot_at=end,
    )


@transaction.atomic
def main():
    organization = Organization.objects.get(pk=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(pk=os.environ["SEED_WORKSPACE_ID"], organization=organization)
    project = Project.no_workspace_objects.create(
        name="Support agent", organization=organization, workspace=workspace,
        model_type="GenerativeLLM", trace_type="observe",
    )
    common = {"project": project, "organization": organization, "workspace": workspace}
    config = InsightConfig.objects.create(
        **common, name=REPORT, lens="usage", unit="sessions", question=REPORT,
        sample_size=1000, attributes=ATTRIBUTES,
    )
    end = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=14)
    before = start - timedelta(days=14)
    previous = create_run(config, common, before, generate(before, False))
    rows = generate(start, True)
    current = create_run(config, common, start, rows, previous)
    config.taxonomy = current.result["taxonomy"]
    config.scope = current.scope
    config.save(update_fields=["taxonomy", "scope"])
    ChangeMarker.no_workspace_objects.create(
        **common, name="Support agent 1.8", source="ui", at=end - timedelta(days=2),
    )
    explain_refunds(common, start, rows, "short conversations", lambda r: r["metrics"]["turns"] <= 4)
    explain_refunds(common, start, rows, "positive sentiment", lambda r: r["facets"]["sentiment"] >= 4)
    explanation = explain_refunds(
        common, start, rows, "refund resolution", lambda r: r["facets"]["outcome"] == "resolved",
    )
    return {
        "explanationId": str(explanation.pk),
        "projectId": str(project.id), "projectName": project.name,
        "configId": str(config.id), "report": REPORT, "runId": str(current.id),
        "previousId": str(previous.id), "sessions": len(rows),
        "refunds": current.result["categories"][0]["stats"]["count"],
    }


print(json.dumps(main()))
