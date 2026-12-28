"""What Simulate found when it tried a fix on a topic's failing sessions.

A topic's Simulate fix hands its failing sessions (or traces, or calls) to a
Simulate environment as an evidence import. Run Epoch on that import runs
the agent as it is on the drafted cases, then tries changes to it; a run
that ends with a winning change stores its verdict, which holds the target
cases' pass rate before the change and with it (``target_pass_rate``). The
Topics cards say that result ("88% with fix · was 61%") and offer the
topic's fix plan.

An import made from a topic's page belongs to that topic, which it names, unless
most of its sources were picked beside the topic's. In another lens, and where it
names none, it belongs to the topic that holds at least half of its sources; a
result that is another topic's says so (``through``),
for a topic's own sessions were tried only as far as the two share them. Each
topic shows its newest run, one of its own before one through another. Nothing is
written for this: the link is read from the import, its sources and the lens's
assignments.

Read-only, with no model call. Bounded: the project's newest ``MAX_JOBS``
Run Epoch jobs and their retries, the newest ``MAX_RUNS`` of those runs
with a winner, at most ``MAX_SOURCES`` sources of each one's import, and
one assignment read for those sources.
"""

from __future__ import annotations

from collections import Counter
from typing import NamedTuple

from tracer.models.topics import Topic
from tracer.services.topics import store
from tracer.services.topics.loop import TOPIC_KEY, TOPIC_SOURCES

# The newest runs with a winning change read for a project.
MAX_RUNS = 20
# The newest Run Epoch jobs of a project whose runs are read, and how many
# retries deep each job's epoch is followed.
MAX_JOBS = 50
MAX_RETRIES = 10
# The sources of one import read to find its topic (Simulate fix hands over
# at most 200).
MAX_SOURCES = 200
# An import is a topic's when at least this share of its sources are there.
MIN_SHARE = 0.5
# The imports whose sources are units Topics sorts.
UNIT_SOURCES = ("session", "trace", "call")


def _rate(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if 0.0 <= value <= 1.0 else None


def _epoch_imports(project) -> dict[str, str]:
    """``{run id: import id}`` for the epochs the project's newest Run Epoch
    jobs ran on imports of its units, retries included: a job names the
    epoch it launched, and a retry is a new run naming the one it restarts."""
    from simulate.models.agent_fix import AgentFixIssueJob, AgentFixRun

    jobs = (
        AgentFixIssueJob.no_workspace_objects.filter(
            organization_id=project.organization_id,
            fix_run__isnull=False,
            evidence_import__deleted=False,
            evidence_import__project_id=project.id,
            evidence_import__source_kind__in=UNIT_SOURCES,
        )
        .order_by("-created_at")
        .values_list("fix_run_id", "evidence_import_id")[:MAX_JOBS]
    )
    owner = {str(run_id): str(import_id) for run_id, import_id in jobs}
    frontier = set(owner)
    for _ in range(MAX_RETRIES):
        if not frontier:
            break
        retries = AgentFixRun.no_workspace_objects.filter(
            retried_from_id__in=list(frontier)
        ).values_list("pk", "retried_from_id")
        frontier = set()
        for run_id, parent_id in retries:
            key = str(run_id)
            if key not in owner:
                owner[key] = owner[str(parent_id)]
                frontier.add(key)
    return owner


def _finished_runs(project) -> list[dict]:
    """The project's newest runs that found a winning change, newest first:
    ``{fix_run_id, import_id, environment_id, finished_at, with_fix, was,
    cases}``, from the winner's verdict on the run's target cases."""
    try:
        from simulate.models.agent_fix import AgentFixCandidate
    except ImportError:
        return []
    owner = _epoch_imports(project)
    if not owner:
        return []
    rows = (
        AgentFixCandidate.no_workspace_objects.filter(
            fix_run_id__in=list(owner),
            outcome=AgentFixCandidate.Outcome.WINNER,
            verdict__isnull=False,
            fix_run__deleted=False,
            fix_run__closed_as="",
            fix_run__finished_at__isnull=False,
        )
        .order_by("-fix_run__finished_at")
        .values(
            "verdict",
            "fix_run_id",
            "fix_run__finished_at",
            "fix_run__environment_id",
            "fix_run__plan",
        )[:MAX_RUNS]
    )
    runs: list[dict] = []
    seen: set = set()
    for row in rows:
        if row["fix_run_id"] in seen:
            continue
        seen.add(row["fix_run_id"])
        verdict = row["verdict"] if isinstance(row["verdict"], dict) else {}
        rates = verdict.get("target_pass_rate")
        if not isinstance(rates, list | tuple) or len(rates) != 2:
            continue
        was, with_fix = _rate(rates[0]), _rate(rates[1])
        if was is None or with_fix is None:
            continue
        plan = row["fix_run__plan"] if isinstance(row["fix_run__plan"], dict) else {}
        target = plan.get("target")
        runs.append(
            {
                "fix_run_id": str(row["fix_run_id"]),
                "import_id": owner[str(row["fix_run_id"])],
                "environment_id": str(row["fix_run__environment_id"]),
                "finished_at": row["fix_run__finished_at"],
                "with_fix": round(with_fix, 4),
                "was": round(was, 4),
                "cases": target if isinstance(target, int) and target > 0 else None,
            }
        )
    return runs


def _import_sources(import_ids: list[str]) -> dict[str, list[str]]:
    """``{import id: [canonical unit id]}``: the sources each import was
    made from (generated variants left out), at most ``MAX_SOURCES`` each."""
    if not import_ids:
        return {}
    try:
        from simulate.models.evidence_import import EvidenceImportCase
    except ImportError:
        return {}
    rows = EvidenceImportCase.no_workspace_objects.filter(
        evidence_import_id__in=import_ids,
        variant=0,
        position__lt=MAX_SOURCES,
    ).values_list("evidence_import_id", "source_id")
    sources: dict[str, list[str]] = {}
    for import_id, source_id in rows:
        sources.setdefault(str(import_id), []).append(
            store.canonical_unit_id(source_id)
        )
    return sources


class Owner(NamedTuple):
    """The topic an import was made from, as it is now."""

    topic_id: str
    lens: str
    name: str


def _import_owners(
    project, import_ids: list[str], sources: dict[str, list[str]]
) -> dict[str, Owner]:
    """``{import id: Owner}`` of the imports made from a topic's page; a merged
    topic's belong to the one it was merged into. Where others were picked beside
    the topic's (TOPIC_SOURCES), the import is its only while at least
    ``MIN_SHARE`` of the ``sources`` are its own."""
    if not import_ids:
        return {}
    try:
        from simulate.models.evidence_import import EvidenceImport
    except ImportError:
        return {}
    named: dict[str, str] = {}
    for import_id, selection in EvidenceImport.no_workspace_objects.filter(
        id__in=import_ids, selection__has_key=TOPIC_KEY
    ).values_list("id", "selection"):
        topic = (selection or {}).get(TOPIC_KEY) or {}
        picked = topic.get(TOPIC_SOURCES)
        if picked is not None:
            own = {store.canonical_unit_id(source_id) for source_id in picked}
            ids = sources.get(str(import_id), [])
            if sum(uid in own for uid in ids) < MIN_SHARE * len(ids):
                continue
        named[str(import_id)] = str(topic.get("topic_id"))
    if not named:
        return {}
    merged = store.merge_map(project)
    live = {import_id: merged.get(old, old) for import_id, old in named.items()}
    topics = {
        str(topic.id): Owner(str(topic.id), topic.lens, topic.name)
        for topic in Topic.all_objects.filter(
            project_id=project.id, id__in=set(live.values())
        ).only("id", "lens", "name")
    }
    return {
        import_id: topics[topic_id]
        for import_id, topic_id in live.items()
        if topic_id in topics
    }


def pick_results(
    runs: list[dict],
    sources: dict[str, list[str]],
    topic_of: dict[str, str],
    owners: dict[str, Owner] | None = None,
    lens: str = "want",
) -> list[dict]:
    """Each topic's newest run (``runs`` come newest first), one through another
    topic only until there is one of its own. A run counts for the topic its
    import was made from (``owners``); in another ``lens``, and where it names
    none, for the topic that holds at least ``MIN_SHARE`` of its sources
    (``topic_of``: unit id to topic id; a unit in Other has none)."""
    results: dict[str, dict] = {}
    for run in runs:
        ids = sources.get(run["import_id"]) or []
        counted = Counter(topic_of[uid] for uid in ids if uid in topic_of)
        owner = (owners or {}).get(run["import_id"])
        if owner is not None and owner.lens == lens:
            topic_id, through = owner.topic_id, None
        elif counted:
            topic_id, held = counted.most_common(1)[0]
            if held < MIN_SHARE * len(ids):
                continue
            through = owner.name if owner is not None else None
        else:
            continue
        before = results.get(topic_id)
        if before and (before["through"] is None or through is not None):
            continue
        results[topic_id] = {
            "topic_id": topic_id,
            "with_fix": run["with_fix"],
            "was": run["was"],
            "cases": run["cases"],
            "tried": len(ids),
            "held": counted[topic_id],
            "through": through,
            "finished_at": run["finished_at"],
            "fix_run_id": run["fix_run_id"],
            "environment_id": run["environment_id"],
        }
    return list(results.values())


def simulation_results(project, lens: str) -> list[dict]:
    """``[{topic_id, with_fix, was, cases, tried, held, through, finished_at,
    fix_run_id, environment_id}]``: the newest run with a winning change for
    each topic of the lens that has one, on how many sessions it was
    ``tried``, how many of them the topic holds, and the name of the topic
    whose they were, or None for its own."""
    runs = _finished_runs(project)
    if not runs:
        return []
    import_ids = sorted({run["import_id"] for run in runs})
    sources = _import_sources(import_ids)
    unit_ids = sorted({uid for ids in sources.values() for uid in ids})
    if not unit_ids:
        return []
    found = store.topics_for_units(project, unit_ids, [lens])
    topic_of = {
        unit_id: entry["topic_id"]
        for unit_id, entries in found.items()
        for entry in entries
        if entry.get("lens") == lens and entry.get("topic_id")
    }
    owners = _import_owners(project, import_ids, sources)
    return pick_results(runs, sources, topic_of, owners, lens)
