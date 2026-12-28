"""Turn live Topics on for a project whose sessions are stored, each one read and sorted.

``e2e/lib/live-topics-seed.ts`` copies this file into the stack's backend container and
runs it there. The product gets here by setting Topics up: a model reads each session
(how it ended, what went wrong) and sorts it into topics it found and named. The
stack's model only echoes, so nothing it reads could end resolved or not, and no flow
could know which sessions a topic should hold. So this leaves what a finished setup
leaves, and only that:

- the project's settings, live and past its first sort (``run_finish``,
  tfc/temporal/topics/enable.py), each built-in grouping's topics as version 1;
- the topics given here;
- one reading for each session, and its place in its topic, both through
  ``tracer.services.topics.store``, as the sort writes them.

Every session must be stored already: its canonical id and its own times come with
it. ``last_swept_at`` is now, so the sweep starts after them, and a session sent later
is read once it was quiet for ten minutes, longer than a flow takes.

Prints one JSON line, then exits without interpreter shutdown (see the bottom).
"""

import json
import os
import sys

LENSES = ("want", "short", "feel")
VERSION = 1


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    from django.db import transaction
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime

    from tracer.models.project import Project
    from tracer.models.topics import (
        AssignedBy,
        Topic,
        TopicConfig,
        TopicConfigStatus,
        TopicTaxonomyVersion,
    )
    from tracer.services.topics import store

    project = Project.no_workspace_objects.get(
        id=os.environ["SEED_PROJECT_ID"], organization_id=os.environ["SEED_ORG_ID"]
    )
    wanted = json.loads(os.environ["SEED_TOPICS"])
    now = timezone.now()
    seeded = []
    with transaction.atomic():
        TopicConfig.no_workspace_objects.create(
            project=project,
            enabled=True,
            status=TopicConfigStatus.LIVE,
            lenses=list(LENSES),
            enabled_at=now,
            last_swept_at=now,
            backfill_progress={"finished_at": now.isoformat()},
        )
        for lens in LENSES:
            TopicTaxonomyVersion.no_workspace_objects.create(
                project=project, lens=lens, version=VERSION, frozen_at=now
            )
        for one in wanted:
            sessions = [
                {**session, "started_at": parse_datetime(session["started_at"])}
                for session in one["sessions"]
            ]
            topic = Topic.no_workspace_objects.create(
                project=project,
                lens=one["lens"],
                name=one["name"],
                created_version=VERSION,
                first_seen_at=min(session["started_at"] for session in sessions),
            )
            for session in sessions:
                failure = session.get("failure") or ""
                fact = store.upsert_fact(
                    project,
                    store.SESSIONS,
                    session["id"],
                    started_at=session["started_at"],
                    last_seen_at=session["started_at"],
                    summary=session["summary"],
                    outcome=session["outcome"],
                    failure_present=bool(failure),
                    failure_mode=failure,
                )
                store.assign(
                    project,
                    topic.lens,
                    fact,
                    str(topic.id),
                    distance=0.1,
                    assigned_by=AssignedBy.CENTROID,
                    taxonomy_version=VERSION,
                )
            seeded.append(
                {"id": str(topic.id), "name": topic.name, "sessions": len(sessions)}
            )
    sys.stdout.write(json.dumps({"topics": seeded}) + "\n")


if __name__ == "__main__":
    # Exit at once after the result is out, never through interpreter shutdown, as
    # e2e/lib/evidence_epoch_seed.py does and says why.
    import traceback

    try:
        main()
    except BaseException:  # noqa: BLE001 - reported, then a failing exit status
        traceback.print_exc()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
