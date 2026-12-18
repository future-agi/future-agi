"""One synthetic appointment report and two release notes for an isolated E2E stack.

The browser must start the real Why workflow. This fixture supplies no
change points, verdict, attribution, or recovery status.
"""

import json
import os
from datetime import timedelta

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
django.setup()

from django.db import transaction
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from ee.agenthub.insights.stats import measure
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.project import Project
from tracer.models.why import ChangeMarker
from tracer.services.clickhouse.v2.deterministic_id import deterministic_trace_session_id

TOPIC = "Reschedule an appointment"
REPORT = "Were appointments successfully rescheduled?"
ATTRIBUTES = [
    {"key": "code_sha", "type": "string", "description": "Git revision"},
    {"key": "tool_name", "type": "string", "description": "First booking operation"},
    {"key": "service_version", "type": "string", "description": "Release"},
    {"key": "model", "type": "string", "description": "Serving model"},
    {"key": "prompt_version", "type": "string", "description": "Prompt version"},
]
REVISIONS = [
    "7c4e9d21f873ba5b016dc2faba6a593b9a08e12f",
    "1e5b7a4f68ccab507e2fb21ac73427e68a93f061",
    "b91d30c8ac51c9afe448dc72f14430a0d66729e4",
]
# Six full UTC days per release. 294, 174 and 288 of 300 were resolved.
MISSES = [(1, 0, 2, 1, 2, 0), (21, 22, 20, 21, 20, 22), (2, 3, 1, 2, 1, 3)]
RELEASES = [
    "Called preview instead of committing the appointment.",
    "Restored booking.update and verified the saved time.",
]


def sessions(project, start):
    for version, daily in enumerate(MISSES):
        for day, count in enumerate(daily):
            offset = version * 6 + day
            for i in range(50):
                external = f"appointment-{offset:02d}-{i:02d}"
                sid = str(deterministic_trace_session_id(project.pk, external))
                # Distribute failures across the day instead of giving all
                # failures to the earliest customers in each release.
                failed = (17 * i + offset) % 50 < count
                slot = f"{1 + i % 5}:{'30' if i % 2 else '00'} pm"
                question = f"Could you move my appointment to {slot} tomorrow?"
                reply = (
                    "The new time was discussed, but the original booking remained."
                    if failed
                    else f"The booking system confirmed the updated appointment at {slot}."
                )
                yield {
                    "unit_id": sid,
                    "session_id": sid,
                    "user_id": f"customer-{offset:02d}-{i:02d}",
                    "time": start + timedelta(days=offset, hours=7, minutes=i * 15),
                    "label": TOPIC,
                    "summary": reply,
                    "excerpt": question,
                    "content": f"Customer: {question}\nSummary: {reply}",
                    "lens_answer": TOPIC,
                    "topic": TOPIC,
                    "category_id": "reschedule",
                    "sub_category_id": "",
                    "facets": {
                        "outcome": "unresolved" if failed else "resolved",
                        "failure_present": failed,
                        "sentiment": 2 if failed else 4,
                        "attributes": {
                            "code_sha": REVISIONS[version],
                            "tool_name": "booking.preview" if version == 1 else "booking.update",
                            "service_version": f"v{version + 1}",
                            "model": "scheduler-standard",
                            "prompt_version": "v12",
                        },
                    },
                    "metrics": {
                        "external_session_id": external,
                        "turns": 3,
                        "errors": 0,
                        "latency_ms": 650 + i,
                        "cost": 0.014,
                    },
                }


@transaction.atomic
def main():
    org = Organization.objects.get(pk=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(pk=os.environ["SEED_WORKSPACE_ID"], organization=org)
    project = Project.no_workspace_objects.create(
        name="Booking assistant",
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    common = {"project": project, "organization": org, "workspace": workspace}
    end = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=18)
    rows = list(sessions(project, start))
    topics = [{
        "id": "reschedule", "name": TOPIC, "level": 1, "parent_id": None,
        "description": "", "children": [], "has_children": False, "status": "active",
    }]
    # Compute the report from the same units used by the investigation.
    result = measure(
        [{**row, "time": row["time"].isoformat(), "key": row["unit_id"]} for row in rows],
        topics, [], ATTRIBUTES,
    )
    taxonomy = {"tops": topics, "subs": []}
    scope = {"preset": "Custom", "filters": [], "window": [start.isoformat(), end.isoformat()]}
    result.update({
        "taxonomy": taxonomy,
        "sample_size": len(rows),
        "population_size": len(rows),
        "excluded": 0,
        "failed": 0,
        "skipped": 0,
        "engine": {"kind": "synthetic"},
        "summary": {"title": REPORT, "findings": [], "highlights": [], "examples": []},
    })
    config = InsightConfig.objects.create(
        **common, name=REPORT, question=REPORT, lens="usage", unit="sessions",
        sample_size=1000, attributes=ATTRIBUTES, taxonomy=taxonomy, scope=scope,
    )
    run = InsightRun.objects.create(
        **common, config=config, unit="sessions", status="completed", stage="done", scope=scope,
        settings={"lens": "usage", "name": REPORT, "question": REPORT,
                  "attributes": ATTRIBUTES, "sampling": "all"},
        population_size=len(rows), sample_size=len(rows), analysed_count=len(rows),
        taxonomy_mode="discover", result=result, started_at=end - timedelta(minutes=2),
        finished_at=end, source_created_at=start,
    )
    InsightRun.no_workspace_objects.filter(pk=run.pk).update(created_at=end)
    InsightUnit.objects.bulk_create(
        [InsightUnit(run=run, status="done", included=True, **row) for row in rows],
        batch_size=200,
    )
    for version, summary in enumerate(RELEASES, start=1):
        ChangeMarker.no_workspace_objects.create(
            **common, kind="release", name=f"Booking service v{version + 1}",
            at=start + timedelta(days=6 * version), source="api",
            metadata={
                "component": "code",
                "previous": REVISIONS[version - 1],
                "current": REVISIONS[version],
                "summary": summary,
                "url": f"https://example.invalid/booking/commit/{REVISIONS[version]}",
            },
        )
    return {
        "projectId": str(project.id), "projectName": project.name,
        "runId": str(run.id), "sessions": len(rows), "topicName": TOPIC,
        "revisions": REVISIONS, "summaries": RELEASES,
    }


print(json.dumps(main()))
