"""Merge-queue runner pool guard (standard library only).

Merge-group jobs in the queue workflows run on a separate runner pool so they do
not wait behind pull-request runs. This module checks the invariants that keep
that change safe:

* every job id and job ``name:`` in the queue workflows matches the committed
  inventory (``.github/runner-pool-jobs.json``), so required check names never
  change;
* every ``runs-on`` is either a plain GitHub-hosted label or exactly
  ``${{ github.event_name == 'merge_group' && '<pool label>' || '<GitHub label>' }}``
  with an allowed pool label, so pull-request, push and schedule runs keep their
  GitHub-hosted runner;
* ``permissions:`` and the ``secrets.*`` each job references match the inventory,
  so the pool never receives anything the GitHub-hosted jobs do not;
* no job passes ``secrets:`` to a reusable workflow (``secrets: inherit`` or a
  mapping), so the queue's Backend CI call never forwards repository secrets
  to pool runners. Adding one needs a fresh review and a change here.

Usage: python3 -I .github/scripts/runner_pool.py [--write-inventory]
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ("backend-ci.yml", "backend-queue-ci.yml", "e2e-ci.yml")
INVENTORY = ROOT / ".github" / "runner-pool-jobs.json"
GITHUB_LABELS = {"ubuntu-latest", "ubuntu-24.04"}
POOL_LABELS = {"blacksmith-2vcpu-ubuntu-2404", "blacksmith-4vcpu-ubuntu-2404", "blacksmith-8vcpu-ubuntu-2404"}
POOL_RE = re.compile(
    r"^\$\{\{ github\.event_name == 'merge_group' && '(?P<pool>[a-z0-9-]+)' \|\| '(?P<github>[a-z0-9.-]+)' \}\}$"
)
JOB_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(#.*)?$")
SECRET_RE = re.compile(r"secrets\.([A-Za-z0-9_]+)")


def parse_jobs(text: str) -> dict[str, dict]:
    """Return {job_id: {name, runs_on, permissions, secrets}} for a workflow's jobs."""
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.rstrip() == "jobs:")
    except StopIteration:
        return {}
    jobs: dict[str, dict] = {}
    current = None
    perm_open = False
    for line in lines[start + 1:]:
        if line and not line.startswith(" ") and not line.startswith("#"):
            break  # next top-level key
        match = JOB_RE.match(line)
        if match:
            current = match.group(1)
            jobs[current] = {"name": None, "runs_on": None, "permissions": [], "secrets": set(),
                             "forwards_secrets": False}
            perm_open = False
            continue
        if current is None:
            continue
        job = jobs[current]
        if line.startswith("    name:") and job["name"] is None:
            job["name"] = line.split(":", 1)[1].split(" #")[0].strip()
        elif line.startswith("    runs-on:"):
            job["runs_on"] = line.split(":", 1)[1].strip()
        elif line.startswith("    secrets:"):
            job["forwards_secrets"] = True
        if line.startswith("    permissions:"):
            perm_open = True
            job["permissions"].append(line.strip())
            continue
        if perm_open:
            if line.startswith("      ") and line.strip():
                job["permissions"].append(line.strip())
                continue
            perm_open = False
        job["secrets"].update(SECRET_RE.findall(line))
    for job in jobs.values():
        job["secrets"] = sorted(job["secrets"])
    return jobs


def github_label(runs_on: str | None) -> str | None:
    """The GitHub-hosted label a job uses outside merge_group, or None if unrecognised."""
    if runs_on is None:
        return None  # reusable-workflow call: runs-on comes from the callee
    if runs_on in GITHUB_LABELS:
        return runs_on
    match = POOL_RE.match(runs_on)
    if match and match.group("pool") in POOL_LABELS and match.group("github") in GITHUB_LABELS:
        return match.group("github")
    return "INVALID:" + runs_on


def snapshot(texts: dict[str, str]) -> dict:
    return {
        wf: {
            job_id: {"name": job["name"], "github_runs_on": github_label(job["runs_on"]),
                     "permissions": job["permissions"], "secrets": job["secrets"]}
            for job_id, job in parse_jobs(text).items()
        }
        for wf, text in texts.items()
    }


def check(texts: dict[str, str], inventory: dict) -> list[str]:
    errors = []
    current = snapshot(texts)
    for wf, text in texts.items():
        for job_id, job in parse_jobs(text).items():
            if job["forwards_secrets"]:
                errors.append(f"{wf}:{job_id}: passes secrets: to a reusable workflow; merge-group runs must not forward secrets")
    for wf in WORKFLOWS:
        have, want = current.get(wf, {}), inventory.get(wf, {})
        if set(have) != set(want):
            errors.append(f"{wf}: job ids changed: added {sorted(set(have) - set(want))}, removed {sorted(set(want) - set(have))}")
        for job_id in sorted(set(have) & set(want)):
            for field in ("name", "github_runs_on", "permissions", "secrets"):
                if have[job_id][field] != want[job_id][field]:
                    errors.append(f"{wf}:{job_id}: {field} {have[job_id][field]!r} != inventory {want[job_id][field]!r}")
            if str(have[job_id]["github_runs_on"]).startswith("INVALID:"):
                errors.append(f"{wf}:{job_id}: runs-on is neither a GitHub label nor the merge_group pool expression")
    return errors


def load_texts(root: Path = ROOT) -> dict[str, str]:
    return {wf: (root / ".github" / "workflows" / wf).read_text() for wf in WORKFLOWS}


def main(argv: list[str]) -> int:
    texts = load_texts()
    if argv[1:] == ["--write-inventory"]:
        INVENTORY.write_text(json.dumps(snapshot(texts), indent=1, sort_keys=True) + "\n")
        print(f"wrote {INVENTORY.relative_to(ROOT)}")
        return 0
    errors = check(texts, json.loads(INVENTORY.read_text()))
    for error in errors:
        print(f"::error title=Runner pool::{error}")
    if not errors:
        print("Runner pool: job ids, names, GitHub-hosted labels, permissions and secrets match the inventory.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
