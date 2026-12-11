"""Find the newest saved dump for this checkout's migrate inputs.

Only a dump that a trusted run of this repository saved, and only once the job
that saved it has succeeded: never one from a fork or another workflow. Backend
CI trusts its pushes and its pull requests whose head is this repository, on
any branch: the migrate inputs are the whole key, and any writer can already
change the workflow that saves it. It also trusts a merge group into dev, run
by the queue entrypoint (backend-queue-ci.yml), under the same checks. A group
names this repository as its head even when it holds a fork's pull request,
so that is settled before the save instead: its control job saves only when
every queued pull request comes from this repository, by a check run from the
landed dev tip (merge_group_forks.py --save-gate). A fork could change a
helper a migration imports, outside the key, and the control's fresh migrate
runs that same code. A same-repo group that fails or leaves the queue still
saved a dump its control checked, under its own migrate inputs: the trust of
a same-repo pull request. E2E CI trusts its dev pushes and its dev merge groups
(where queue-forks proves every queued pull request comes from this repository
before shard 3 saves).

The job that saves a dump checks it first (a restore round trip, then a
compare with a fresh migrate), so its success vouches for the dump even while
the rest of its run is still going or after another job of the run failed; no
later job of the saving run checks it. The saving job is "Fresh migrate and
database dump" in Backend CI ("backend / Fresh migrate and database dump" in
a merge group) and, in E2E CI, the stack's shard 3,
`e2e (<stack>, 3/<legs>)`. Fails closed: no such job,
more than one, a jobs reply that cannot be read whole, or a job that has not
finished with success, and the dump is not used.

Artifacts belong to the run, not to an attempt, and the jobs read are the
latest attempt's. So the dump must also have been created while that job ran
(its created_at within the job's started_at and completed_at): a re-run's
green job whose control saved nothing does not vouch for a dump an earlier
attempt left behind. A time that is missing or does not parse refuses it.

Called once, by the plan job, which hands it to this run's jobs as a same-run
artifact. On a miss the plan job migrates once itself and hands out that dump
instead (database/seed.sh). Every job that restores it still checks the full
recipe, and the control job checks it against a fresh migrate.

E2E CI saves a dump of its own (.ci/e2e_db.py) and fetches it the same way:
--workflow names the workflow whose runs are trusted, --name the dump.
The dump's job is derived from the two; there is no flag for it.

A miss says which kind it is: nothing saved under the key at all, or saved
dumps that were all refused. For the second, the step summary lists each one
with its run and why it was refused, so the cause of misses can be read off
the run instead of guessed.
"""

import argparse
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

WORKFLOW = ".github/workflows/backend-ci.yml"
E2E_WORKFLOW = ".github/workflows/e2e-ci.yml"
# The one job that checks a dump and then saves it, by its name in the jobs
# API; test_fetch_migrated_db.py pins both against the workflow files. E2E
# saves one dump per stack, from that stack's shard CONTROL_SHARD
# (.ci/e2e_db.py); the stack is read off the dump's name (inputs_key there).
BACKEND_PRODUCER = "Fresh migrate and database dump"
E2E_KEY = re.compile(r"e2e-migrated-db-v\d+-([a-z]+)-[0-9a-f]{40}")
CONTROL_SHARD = 3
RECORD = frozenset({"checksums", "dump.sql.gz", "preseed", "recipe"})
MAX_BYTES = 256 << 20
# Newest first; a few runs are enough to skip a failed or cancelled one.
CANDIDATES = 10
# The events whose runs save a dump the workflow trusts, on any branch. Every
# other workflow (E2E CI) trusts dev pushes only.
ANY_BRANCH_EVENTS = {WORKFLOW: frozenset({"push", "pull_request"})}
# A merge group runs Backend CI through the queue entrypoint: the run reports
# that file as its path, and the jobs API names each called job after the
# entrypoint's calling job ("backend / <job>"). E2E CI runs on merge_group
# directly, so its run path is E2E_WORKFLOW and its job names carry no prefix.
# Only a group into dev, and only when the fork check from the landed dev tip
# proved every queued pull request comes from this repository.
QUEUE_WORKFLOW = ".github/workflows/backend-queue-ci.yml"
QUEUE_JOB = "backend / "
QUEUE_WORKFLOWS = {
    WORKFLOW: (QUEUE_WORKFLOW, QUEUE_JOB),
    E2E_WORKFLOW: (E2E_WORKFLOW, ""),
}
QUEUE_BRANCH = re.compile(r"gh-readonly-queue/dev/pr-[0-9]+-[0-9a-f]{40}")
# Pages of 100 jobs read per run: a run of either workflow has well under 100.
JOB_PAGES = 2
TOOL = Path(__file__).with_name("db_dump.py")
ROOT_DIR = Path(__file__).resolve().parents[2]

# The miss report repeats no API text: a fork controls its branch name and the
# summary and annotations are public. Known values pass, anything else is
# "other", absent is "-".
EVENTS = frozenset(
    {
        "merge_group",
        "pull_request",
        "pull_request_target",
        "push",
        "repository_dispatch",
        "schedule",
        "workflow_dispatch",
        "workflow_run",
    }
)
STATUSES = frozenset(
    {"completed", "in_progress", "pending", "queued", "requested", "waiting"}
)
CONCLUSIONS = frozenset(
    {
        "action_required",
        "cancelled",
        "failure",
        "neutral",
        "skipped",
        "stale",
        "startup_failure",
        "success",
        "timed_out",
    }
)
SHOWN = re.compile(r"[A-Za-z0-9._/-]+")


class FetchError(ValueError):
    """A diagnostic safe to include in a workflow annotation."""


class MissError(FetchError):
    """No dump to use; ``summary`` explains why, in fixed tokens and ids only."""

    def __init__(self, message, summary):
        super().__init__(message)
        self.summary = summary


def producer_job(workflow, name):
    """The name pattern of the job that saved this dump; None if none is known.

    None for another workflow, or an E2E name that is not a stack's key: then
    no run is eligible.
    """
    if workflow == WORKFLOW:
        # A queue run's name carries the prefix (_run_producer).
        return re.compile(re.escape(BACKEND_PRODUCER))
    match = E2E_KEY.fullmatch(name) if isinstance(name, str) else None
    if workflow == E2E_WORKFLOW and match:
        # A leg cancelled before its matrix expanded keeps the raw template:
        # no match. The leg total varies by run.
        return re.compile(rf"e2e \({re.escape(match[1])}, {CONTROL_SHARD}/\d+\)")
    return None


def _instant(value):
    """An API timestamp with its zone; None for anything else."""
    if not isinstance(value, str):
        return None
    # fromisoformat takes a trailing Z only from Python 3.11.
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def producer_problem(run, jobs, producer, artifact=None):
    """Why the run's dump job does not vouch for its dump, as a fixed token.

    None when exactly one job of the run is the dump job, it finished with
    success, and ``artifact`` (the listed dump) was created while it ran.
    ``jobs`` is the whole list (read_jobs); anything else is unreadable. Job
    names and times come from the API: none is repeated.
    """
    if producer is None:
        return "no producer job known"
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        return "producer jobs unreadable"
    matched = [
        job
        for job in jobs
        if isinstance(job.get("name"), str) and producer.fullmatch(job["name"])
    ]
    if not matched:
        return "producer job not found"
    if len(matched) > 1:
        return "producer job ambiguous"
    job = matched[0]
    if type(job.get("run_id")) is not int or job["run_id"] != run.get("id"):
        return "producer job of another run"
    if job.get("status") != "completed":
        return "producer job not finished"
    if job.get("conclusion") != "success":
        return "producer job not successful"
    # A re-run's job is the latest attempt's, but an earlier attempt's dump
    # stays on the run when the re-run saved none: only one made while this
    # job ran is its own. The API's times are to the second: bounds included.
    saved = artifact.get("created_at") if isinstance(artifact, dict) else None
    created = _instant(saved)
    started = _instant(job.get("started_at"))
    finished = _instant(job.get("completed_at"))
    if None in (created, started, finished) or not started <= created <= finished:
        return "producer job did not save it"
    return None


def _any_branch(workflow):
    return workflow in ANY_BRANCH_EVENTS


def _queued(run, workflow):
    """A merge group of a workflow that trusts dev queue runs."""
    return workflow in QUEUE_WORKFLOWS and run.get("event") == "merge_group"


def _queue_branch(run):
    head = run.get("head_branch")
    return isinstance(head, str) and QUEUE_BRANCH.fullmatch(head) is not None


def _run_producer(run, workflow, producer):
    """The dump job's name in this run: prefixed when its queue wrapper prefixes it."""
    if producer is not None and _queued(run, workflow):
        prefix = QUEUE_WORKFLOWS[workflow][1]
        if prefix:
            return re.compile(re.escape(prefix) + producer.pattern)
    return producer


def _trusted_event(run, workflow):
    if _queued(run, workflow):
        return _queue_branch(run)
    if _any_branch(workflow):
        return run.get("event") in ANY_BRANCH_EVENTS[workflow]
    return run.get("event") == "push" and run.get("head_branch") == "dev"


def _path(run, workflow):
    """The workflow file a trusted run of this event reports as its path."""
    return QUEUE_WORKFLOWS[workflow][0] if _queued(run, workflow) else workflow


def _who(workflow):
    """The trusted runs, as the miss report names them."""
    if _any_branch(workflow):
        return "push, pull request or dev merge group"
    if workflow in QUEUE_WORKFLOWS:
        return "dev push or dev merge group"
    return "dev push"


def trusted_run(run, repository, workflow=WORKFLOW):
    """A run of this repository by that workflow it trusts: its jobs are read."""
    return (
        _trusted_event(run, workflow)
        and run["path"] == _path(run, workflow)
        and (run.get("head_repository") or {}).get("full_name") == repository
        and (run.get("repository") or {}).get("full_name") == repository
    )


def eligible(
    run, repository, workflow=WORKFLOW, *, jobs=None, producer=None, artifact=None
):
    """A trusted run whose dump job succeeded, finished or not.

    The run's own conclusion is not read: the dump's job vouches for it, and
    without its jobs (``jobs``), its name (``producer``) and the dump it saved
    (``artifact``) nothing does.
    """
    producer = _run_producer(run, workflow, producer)
    problem = producer_problem(run, jobs, producer, artifact)
    return trusted_run(run, repository, workflow) and problem is None


def listed(artifact, workflow=WORKFLOW):
    """Before any run lookup: an artifact of a run of this repository.

    Any run, a fork's included, can upload an artifact under this name; drop
    those first so they cannot crowd the trusted dumps out of CANDIDATES. The
    repository ids are the fork check: a fork can name its branch anything.
    """
    run = artifact.get("workflow_run") or {}
    branch_ok = (
        _any_branch(workflow)
        or run.get("head_branch") == "dev"
        or (workflow in QUEUE_WORKFLOWS and _queue_branch(run))
    )
    return (
        branch_ok
        and run.get("repository_id") is not None
        and run.get("head_repository_id") == run.get("repository_id")
    )


def rejected(
    run, repository, workflow=WORKFLOW, *, jobs=None, producer=None, artifact=None
):
    """Why eligible() refuses a run, as fixed tokens; empty when it accepts.

    Diagnostics only: eligible() alone decides, and the tests pin the two to
    agree.
    """
    reasons = []
    if _queued(run, workflow):
        if not _queue_branch(run):
            reasons.append("not a dev merge group")
    elif _any_branch(workflow):
        if run.get("event") not in ANY_BRANCH_EVENTS[workflow]:
            reasons.append("not a push, pull request or merge group")
    else:
        if run.get("event") != "push":
            reasons.append(
                "not a push or merge group"
                if workflow in QUEUE_WORKFLOWS
                else "not a push"
            )
        if run.get("head_branch") != "dev":
            reasons.append("not dev")
    if run.get("path") != _path(run, workflow):
        reasons.append("other workflow")
    if (run.get("head_repository") or {}).get("full_name") != repository:
        reasons.append("fork or other repository")
    if (run.get("repository") or {}).get("full_name") != repository:
        reasons.append("other repository")
    # Only a run that passes the rest has its jobs read, or a reason from them.
    if not reasons:
        producer = _run_producer(run, workflow, producer)
        problem = producer_problem(run, jobs, producer, artifact)
        if problem is not None:
            reasons.append(problem)
    return reasons


def dropped(artifact, name, workflow=WORKFLOW):
    """Why a listed artifact's run was never looked up: listing fields only."""
    origin = artifact.get("workflow_run")
    origin = origin if isinstance(origin, dict) else {}
    reasons = []
    if artifact.get("name") != name:
        reasons.append("other name")
    if artifact.get("expired"):
        reasons.append("expired")
    branch_ok = (
        _any_branch(workflow)
        or origin.get("head_branch") == "dev"
        or (workflow in QUEUE_WORKFLOWS and _queue_branch(origin))
    )
    if not branch_ok:
        reasons.append(
            "not dev or dev merge group" if workflow in QUEUE_WORKFLOWS else "not dev"
        )
    if origin.get("repository_id") is None or origin.get(
        "head_repository_id"
    ) != origin.get("repository_id"):
        reasons.append("fork or other repository")
    # Passed every filter, so only its age kept it out of the lookups.
    return reasons or [f"not looked up: older than the newest {CANDIDATES}"]


def _token(value, known):
    if value is None:
        return "-"
    return value if isinstance(value, str) and value in known else "other"


def _ident(value):
    # bool is an int subclass; only a real id is shown.
    return str(value) if type(value) is int else "-"


def _row(artifact, run, reasons):
    origin = artifact.get("workflow_run")
    origin = origin if isinstance(origin, dict) else {}
    # A run that was not looked up has only what the listing says.
    source = run if run is not None else {}
    cells = (
        _ident(artifact.get("id")),
        _ident(origin.get("id")),
        _token(source.get("event"), EVENTS),
        _token((run if run is not None else origin).get("head_branch"), {"dev"}),
        _token(source.get("status"), STATUSES),
        _token(source.get("conclusion"), CONCLUSIONS),
        ", ".join(reasons),
    )
    return "| " + " | ".join(cells) + " |"


def miss(name, workflow, repository, listing, looked_up):
    """Tell the two misses apart: nothing saved, or every saved one refused.

    Built only once no dump was accepted, from responses already read: it
    makes no API call and cannot change which dump is used.
    """
    key = name if SHOWN.fullmatch(name) else "-"
    trusted = workflow if SHOWN.fullmatch(workflow) else "-"
    everything = listing["artifacts"]
    if not everything:
        return MissError(
            f"no dump for `{key}`: no artifact for this key",
            "\n".join(
                (
                    f"### Database dump: no artifact for `{key}`",
                    "",
                    f"No `{trusted}` {_who(workflow)} has saved a dump under these"
                    " migrate inputs, or it was deleted. Shards migrate from zero.",
                    "",
                    "",
                )
            ),
        )
    producer = producer_job(workflow, name)
    rows = [
        _row(
            a,
            run,
            rejected(
                run, repository, workflow, jobs=jobs, producer=producer, artifact=a
            ),
        )
        for a, run, jobs in looked_up
    ]
    seen = {id(row[0]) for row in looked_up}
    rows += [
        _row(a, None, dropped(a, name, workflow))
        for a in everything
        if id(a) not in seen
    ]
    count = len(everything)
    found = f"{count} candidate artifact{'' if count == 1 else 's'}"
    lines = [
        f"### Database dump: none eligible for `{key}`",
        "",
        f"{found} under these migrate inputs; none from a `{trusted}`"
        f" {_who(workflow)} of this repository whose dump job succeeded."
        " Shards migrate from zero.",
    ]
    total = listing.get("total_count")
    if type(total) is int and total > count:
        lines.append(
            f"{total - count} more under this key were not listed:"
            " only the first page is read."
        )
    lines += [
        "",
        "| artifact | run | event | branch | status | conclusion | refused because |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        *rows,
        "",
        "",
    ]
    return MissError(f"no dump for `{key}`: {found}, none eligible", "\n".join(lines))


def summarize(text):
    """Append a miss report to the step summary, when the job has one."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        # A hint only: the notice already says the dump missed.
        return


def unpack(raw, digest, name, destination):
    """Extract a verified record; returns its recipe."""
    if digest != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise FetchError("artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        if sorted(m.filename for m in members) != sorted(RECORD):
            raise FetchError("unexpected files in the saved dump")
        if sum(m.file_size for m in members) > MAX_BYTES:
            raise FetchError("saved dump too large")
        destination.mkdir(parents=True, exist_ok=False)
        for member in members:
            (destination / member.filename).write_bytes(archive.read(member))
    recipe = (destination / "recipe").read_text().strip()
    if not recipe.startswith(name + "-"):
        raise FetchError("the saved dump's recipe is for other migrate inputs")
    return recipe


def api(endpoint):
    # A hint, not a prerequisite: bound each read and do not forward API
    # bodies or gh stderr to the public log.
    return subprocess.run(
        ["gh", "api", endpoint], capture_output=True, check=True, timeout=30
    ).stdout


def read_jobs(root, run_id):
    """The jobs of a run's latest attempt; None unless every one was read.

    A job missing from the pages read is not taken as absent. An API error
    propagates, as the run lookup's does.
    """
    jobs = []
    for page in range(1, JOB_PAGES + 1):
        reply = json.loads(
            api(f"{root}/runs/{run_id}/jobs?filter=latest&per_page=100&page={page}")
        )
        if not isinstance(reply, dict):
            return None
        listed_jobs, total = reply.get("jobs"), reply.get("total_count")
        if not isinstance(listed_jobs, list) or type(total) is not int:
            return None
        jobs += listed_jobs
        if len(jobs) >= total:
            return jobs
        if not listed_jobs:
            return None
    return None


def fetch(destination, workflow=WORKFLOW, name=None):
    repository = os.environ["GITHUB_REPOSITORY"]
    root = f"repos/{repository}/actions"
    if name is None:
        name = subprocess.run(
            [sys.executable, "-I", str(TOOL), "inputs-key"],
            capture_output=True,
            check=True,
            text=True,
            timeout=60,
        ).stdout.strip()
    listing = json.loads(api(f"{root}/artifacts?name={name}&per_page=100"))
    artifacts = sorted(
        (
            a
            for a in listing["artifacts"]
            if a["name"] == name and not a["expired"] and listed(a, workflow)
        ),
        key=lambda a: (a["created_at"], a["id"]),
        reverse=True,
    )
    producer = producer_job(workflow, name)
    looked_up = []
    for artifact in artifacts[:CANDIDATES]:
        run_id = int(artifact["workflow_run"]["id"])
        run = json.loads(api(f"{root}/runs/{run_id}"))
        # One more read, and only for a trusted run its dump job could vouch for.
        jobs = (
            read_jobs(root, run_id)
            if producer is not None and trusted_run(run, repository, workflow)
            else None
        )
        if eligible(
            run, repository, workflow, jobs=jobs, producer=producer, artifact=artifact
        ):
            break
        looked_up.append((artifact, run, jobs))
    else:
        raise miss(name, workflow, repository, listing, looked_up)
    if artifact["size_in_bytes"] > MAX_BYTES:
        raise FetchError("saved dump archive too large")
    raw = api(f"{root}/artifacts/{int(artifact['id'])}/zip")
    recipe = unpack(raw, artifact["digest"], name, destination)
    return recipe, f"run `{run['id']}` (`{artifact['digest']}`)"


def main(destination, workflow=WORKFLOW, name=None):
    try:
        recipe, source = fetch(Path(destination), workflow, name)
    except Exception as exc:  # noqa: BLE001 - a missing dump must not fail the gate
        reason = str(exc) if isinstance(exc, FetchError) else type(exc).__name__
        sys.stdout.write(
            f"::notice title=Database dump::{reason}; shards migrate from zero\n"
        )
        if isinstance(exc, MissError):
            summarize(exc.summary)
        return 1
    sys.stdout.write(f"Saved database dump from {source}: {recipe}\n")
    return 0


# On a miss, the plan job may restore an ancestor's dump and migrate it
# forward (database/seed.sh) instead of migrating from zero. Only when this
# checkout's migrate inputs equal the ancestor's plus added migration files,
# and changed settings modules that build the same schema settings
# (schema_settings.py): then a forward migrate applies the same files a fresh
# one does, after the ones the dump already holds. The control job compares
# the result with a fresh migrate. First-parent commits read, and distinct
# keys fetched, at most: a queue entry's first parents start with entries
# ahead of it, whose keys no run saved, before they reach dev's.
ANCESTOR_REVS = 20
ANCESTOR_KEYS = 5
# The plan's migrate runs under pytest (database/seed.sh), so under the
# DJANGO_SETTINGS_MODULE in pytest.ini: tfc.settings.test. That module sets
# the environment and calls isolate_xdist_worker() before it star-imports
# tfc.settings.settings, and changes objects the two share; the part that
# builds the schema settings cannot show those, so it counts whole.
MIGRATE_SETTINGS = "test"
WHOLE_SETTINGS = frozenset({"test"})


def _load(name):
    spec = importlib.util.spec_from_file_location(name, TOOL.with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _key_tool():
    return _load("db_dump")


def key_entries(root, rev, tool):
    """A commit's migrate inputs: path -> its ls-tree entry, in ls-tree order.

    The same entries, in the same order, db_dump.inputs_key hashes at HEAD.
    """
    listing = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-r", "-z", "--full-tree", rev]
        + ["--", tool.BACKEND],
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout
    entries = {}
    for entry in listing.split(b"\0"):
        path = entry.partition(b"\t")[2].decode("utf-8", "surrogateescape")
        if path.startswith(tool.BACKEND) and tool.key_input(path[len(tool.BACKEND) :]):
            entries[path] = entry
    return entries


def entries_name(entries, tool):
    """The name a dump of these migrate inputs is saved under."""
    digest = hashlib.sha256(f"{tool.VERSION}\0".encode())
    for entry in entries.values():
        digest.update(entry + b"\0")
    return f"migrated-db-v{tool.VERSION}-{digest.hexdigest()[:40]}"


def ancestor_names(root, base, tool):
    """([(commit, name) of each ancestor key head migrates forward from], why no more).

    Newest first along base's first parents, at most ANCESTOR_KEYS; stops at
    the first commit whose inputs head changes in any other way
    (schema_settings.forward_only), and says why. Skips head's own name: that
    one already missed.
    """
    settings = _load("schema_settings")
    head = key_entries(root, "HEAD", tool)
    seen = {entries_name(head, tool)}
    revs = subprocess.run(
        ["git", "-C", str(root), "rev-list", "--first-parent"]
        + [f"--max-count={ANCESTOR_REVS}", base],
        capture_output=True,
        check=True,
        text=True,
        timeout=60,
    ).stdout.split()
    found = []
    why = f"{len(revs)} commits read"
    for rev in revs:
        # Older settings blobs are fetched on demand: one that cannot be read
        # ends the walk, and keeps the newer keys already found.
        try:
            entries = key_entries(root, rev, tool)
            changed = settings.forward_only(
                root, entries, head, MIGRATE_SETTINGS, WHOLE_SETTINGS
            )
        except (subprocess.SubprocessError, OSError) as exc:
            why = f"could not read commit {rev[:12]} ({type(exc).__name__})"
            break
        if changed:
            why = f"stopped at commit {rev[:12]}: {changed}"
            break
        name = entries_name(entries, tool)
        if name not in seen:
            seen.add(name)
            found.append((rev, name))
            if len(found) == ANCESTOR_KEYS:
                why = f"the newest {ANCESTOR_KEYS} only"
                break
    return found, why


def fetch_ancestor(destination, base, root=None):
    """The newest saved dump of an ancestor head migrates forward from."""
    names, why = ancestor_names(root or ROOT_DIR, base, _key_tool())
    for rev, name in names:
        try:
            recipe, source = fetch(destination, name=name)
        except FetchError:
            shutil.rmtree(destination, ignore_errors=True)
            continue
        return recipe, f"commit `{rev[:12]}`, {source}"
    raise FetchError(f"no saved dump of an ancestor among {len(names)} keys ({why})")


def main_ancestor(destination, base):
    try:
        recipe, source = fetch_ancestor(Path(destination), base)
    except Exception as exc:  # noqa: BLE001 - a miss migrates from zero
        reason = str(exc) if isinstance(exc, FetchError) else type(exc).__name__
        sys.stdout.write(f"dump-fallback: {reason}; migrating from zero\n")
        return 1
    sys.stdout.write(f"Ancestor database dump from {source}: {recipe}\n")
    return 0


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destination")
    parser.add_argument("--workflow", default=WORKFLOW)
    parser.add_argument("--name")
    parser.add_argument(
        "--ancestor-of",
        metavar="COMMIT",
        help="fetch an ancestor's dump this checkout can migrate forward",
    )
    args = parser.parse_args(argv)
    if args.ancestor_of:
        return main_ancestor(args.destination, args.ancestor_of)
    return main(args.destination, args.workflow, args.name)


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
