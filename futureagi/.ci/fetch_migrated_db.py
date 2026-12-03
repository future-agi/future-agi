"""Find the newest saved dump for this checkout's migrate inputs.

Only a dump that a successful Backend CI dev push of this repository saved:
never one from a fork, a pull request, another branch or another workflow.
Called once, by the plan job, which hands it to this run's jobs as a same-run
artifact. Every job that restores it still checks the full recipe, and the
control job checks it against a fresh migrate.

E2E CI saves a dump of its own (.ci/e2e_db.py) and fetches it the same way:
--workflow names the workflow whose dev pushes are trusted, --name the dump.

A miss says which kind it is: nothing saved under the key at all, or saved
dumps that were all refused. For the second, the step summary lists each one
with its run and why it was refused, so the cause of misses can be read off
the run instead of guessed.
"""

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

WORKFLOW = ".github/workflows/backend-ci.yml"
RECORD = frozenset({"checksums", "dump.sql.gz", "preseed", "recipe"})
MAX_BYTES = 256 << 20
# Newest first; a few runs are enough to skip a failed or cancelled push.
CANDIDATES = 10
TOOL = Path(__file__).with_name("db_dump.py")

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


def eligible(run, repository, workflow=WORKFLOW):
    return (
        run["event"] == "push"
        and run["head_branch"] == "dev"
        and run["conclusion"] == "success"
        and run["path"] == workflow
        and (run.get("head_repository") or {}).get("full_name") == repository
        and (run.get("repository") or {}).get("full_name") == repository
    )


def listed(artifact):
    """Before any run lookup: an artifact of a dev run of this repository.

    Any run, a fork's included, can upload an artifact under this name; drop
    those first so they cannot crowd the dev dumps out of CANDIDATES.
    """
    run = artifact.get("workflow_run") or {}
    return (
        run.get("head_branch") == "dev"
        and run.get("repository_id") is not None
        and run.get("head_repository_id") == run.get("repository_id")
    )


def rejected(run, repository, workflow=WORKFLOW):
    """Why eligible() refuses a run, as fixed tokens; empty when it accepts.

    Diagnostics only: eligible() alone decides, and the tests pin the two to
    agree.
    """
    reasons = []
    if run.get("event") != "push":
        reasons.append("not a push")
    if run.get("head_branch") != "dev":
        reasons.append("not dev")
    if run.get("conclusion") != "success":
        reasons.append("run not successful")
    if run.get("path") != workflow:
        reasons.append("other workflow")
    if (run.get("head_repository") or {}).get("full_name") != repository:
        reasons.append("fork or other repository")
    if (run.get("repository") or {}).get("full_name") != repository:
        reasons.append("other repository")
    return reasons


def dropped(artifact, name):
    """Why a listed artifact's run was never looked up: listing fields only."""
    origin = artifact.get("workflow_run")
    origin = origin if isinstance(origin, dict) else {}
    reasons = []
    if artifact.get("name") != name:
        reasons.append("other name")
    if artifact.get("expired"):
        reasons.append("expired")
    if origin.get("head_branch") != "dev":
        reasons.append("not dev")
    if (
        origin.get("repository_id") is None
        or origin.get("head_repository_id") != origin.get("repository_id")
    ):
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
                    f"No `{trusted}` dev push has saved a dump under these"
                    " migrate inputs, or it was deleted. Shards migrate from zero.",
                    "",
                    "",
                )
            ),
        )
    rows = [_row(a, run, rejected(run, repository, workflow)) for a, run in looked_up]
    seen = {id(a) for a, _ in looked_up}
    rows += [_row(a, None, dropped(a, name)) for a in everything if id(a) not in seen]
    count = len(everything)
    found = f"{count} candidate artifact{'' if count == 1 else 's'}"
    lines = [
        f"### Database dump: none eligible for `{key}`",
        "",
        f"{found} under these migrate inputs; none accepted as a successful"
        f" `{trusted}` dev push of this repository. Shards migrate from zero.",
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
            if a["name"] == name and not a["expired"] and listed(a)
        ),
        key=lambda a: (a["created_at"], a["id"]),
        reverse=True,
    )
    looked_up = []
    for artifact in artifacts[:CANDIDATES]:
        run = json.loads(api(f"{root}/runs/{int(artifact['workflow_run']['id'])}"))
        if eligible(run, repository, workflow):
            break
        looked_up.append((artifact, run))
    else:
        raise miss(name, workflow, repository, listing, looked_up)
    if artifact["size_in_bytes"] > MAX_BYTES:
        raise FetchError("saved dump archive too large")
    raw = api(f"{root}/artifacts/{int(artifact['id'])}/zip")
    recipe = unpack(raw, artifact["digest"], name, destination)
    return recipe, f"dev run `{run['id']}` (`{artifact['digest']}`)"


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


def cli(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destination")
    parser.add_argument("--workflow", default=WORKFLOW)
    parser.add_argument("--name")
    args = parser.parse_args(argv)
    return main(args.destination, args.workflow, args.name)


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
