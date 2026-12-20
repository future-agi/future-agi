"""Choose the merge-queue runner pool for one merge group, failing closed.

Paid queue runners (BACKEND_QUEUE_RUNNER=blacksmith) may run a candidate only
when every pull request in it comes from this repository. A candidate is
cumulative: under HEADGREEN the event's base_sha is the group's parent, which
can be an entry ahead that has not landed yet (see merge_chain.py). So this
walks from head_sha back to where the candidate leaves the target branch (the
merge base of base_ref and head_sha), not back to base_sha.

Every first-parent commit on that walk must be "Merge pull request #N from
..." with exactly two parents, and pull request #N must be associated with
its second parent (the member's head) and have that head. Each member's
head.repo.full_name must equal GITHUB_REPOSITORY.

It writes pool=blacksmith to GITHUB_OUTPUT only when all of that is proved.
Anything else writes pool=hosted: another event, a fork member, a deleted
head repository, a commit that is not a member merge, more members or
commits than the caps, an API error, a rate limit or a timeout. It never
raises past main and always exits 0, so a hosted answer never fails the job.

It reads only: one paginated compare and one pull request lookup per member,
newest first, stopping at the first member that rules the paid pool out; at
most MAX_CALLS requests in all, inside DEADLINE seconds. The token goes
only to the API, never into a log line.

With --save-gate it answers a second question on the same proof: may this
merge group save its database dump for later runs (the control job in
backend-ci.yml)? It writes save=true only when the paid pool would be chosen,
and save=false on anything else. A fork member could change a helper a
migration imports, which the migrate-inputs key does not cover, and the
control compares its dump with a migrate of the same code; so a group with a
fork, or one this cannot read, never saves.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
PAID = "blacksmith"
HOSTED = "hosted"
PER_PAGE = 100
# Pull request branch commits are listed too, so a candidate can span pages.
MAX_COMPARE_PAGES = 5
# max_entries_to_merge is 5 and up to 10 builds are speculative; leave room.
MAX_ENTRIES = 20
MAX_CALLS = MAX_COMPARE_PAGES + MAX_ENTRIES
REQUEST_SECONDS = 15
# Below the pool step's 2-minute timeout, with room for one last request.
DEADLINE = 90
SHA = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SUBJECT = re.compile(r"Merge pull request #([1-9][0-9]*) from \S+")
# gh-readonly-queue/<base>/pr-<number>-<sha>, as devflow_tick.py reads it.
QUEUE_REF = re.compile(r"refs/heads/gh-readonly-queue/.+/pr-([1-9][0-9]*)-[0-9a-f]+")
READ_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError, ValueError)


class Hosted(Exception):
    """A fact the paid pool needs could not be established."""


class GitHub:
    """Read-only REST access with a call and time budget."""

    def __init__(
        self,
        token,
        opener=urllib.request.urlopen,
        clock=time.monotonic,
        max_calls=MAX_CALLS,
        deadline=DEADLINE,
    ):
        self.token = token
        self.opener = opener
        self.clock = clock
        self.max_calls = max_calls
        self.deadline = deadline
        self.started = clock()
        self.calls = 0

    def get(self, path):
        """(parsed JSON, Link header) for an API path or an API URL."""
        url = path if path.startswith("https://") else API + path
        # Paths only: never a query (pagination cursors) in a log line.
        where = url.split("?", 1)[0]
        if not url.startswith(API + "/"):
            raise Hosted(f"refusing to send the token outside {API}: {where}")
        if self.calls >= self.max_calls:
            raise Hosted(f"API call budget of {self.max_calls} spent before {where}")
        if self.clock() - self.started > self.deadline:
            raise Hosted(f"time budget of {self.deadline} s spent before {where}")
        self.calls += 1
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        # Unredirected: urllib never copies it onto a redirected request.
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with self.opener(request, timeout=REQUEST_SECONDS) as response:
                return json.load(response), response.headers.get("Link", "") or ""
        except urllib.error.HTTPError as exc:
            headers = exc.headers or {}
            if exc.code == 429 or (exc.code == 403 and headers.get("X-RateLimit-Remaining") == "0"):
                raise Hosted(f"rate limited (HTTP {exc.code}) at {where}") from None
            raise Hosted(f"HTTP {exc.code} at {where}") from None
        except READ_ERRORS as exc:
            raise Hosted(f"{type(exc).__name__} reading {where}") from None


def first_parents(gh, repo, branch, head):
    """The first-parent commits from head back to the merge base of branch
    and head, newest first, and that merge base."""
    target = urllib.parse.quote(branch, safe="/")
    path = f"/repos/{repo}/compare/{target}...{head}?per_page={PER_PAGE}"
    commits, total, landed = {}, None, None
    for _ in range(MAX_COMPARE_PAGES):
        page, link = gh.get(path)
        if total is None:
            total = page["total_commits"]
            landed = page["merge_base_commit"]["sha"]
            if not isinstance(total, int) or total < 1:
                raise Hosted(f"the comparison lists {total!r} commits")
            if total > MAX_COMPARE_PAGES * PER_PAGE:
                raise Hosted(f"{total} commits exceed the {MAX_COMPARE_PAGES * PER_PAGE}-commit cap")
        for commit in page["commits"]:
            commits[commit["sha"]] = commit
        found = re.search(r'<([^>]+)>;\s*rel="next"', link)
        if not found:
            break
        path = found.group(1)
    else:
        raise Hosted(f"the comparison has more than {MAX_COMPARE_PAGES} pages")
    if len(commits) != total:
        raise Hosted(f"the comparison listed {len(commits)} of {total} commits")
    chain, sha = [], head
    while sha != landed:
        if len(chain) >= MAX_ENTRIES:
            raise Hosted(f"more than {MAX_ENTRIES} first-parent commits above the target branch")
        commit = commits.get(sha)
        if commit is None:
            raise Hosted(f"first-parent commit {sha[:12]} is not in the comparison")
        chain.append(commit)
        parents = commit.get("parents") or []
        if not parents:
            raise Hosted(f"{sha[:12]} has no parent")
        sha = parents[0]["sha"]
    if not chain:
        raise Hosted("the candidate adds no commit to the target branch")
    return chain, landed


def member(gh, repo, commit):
    """(pull request number, head repository) for one member merge commit."""
    sha = commit["sha"]
    parents = [parent["sha"] for parent in commit.get("parents") or []]
    if len(parents) != 2:
        raise Hosted(f"{sha[:12]} is not a two-parent merge commit")
    subject = commit["commit"]["message"].split("\n", 1)[0].strip()
    match = SUBJECT.fullmatch(subject)
    if not match:
        raise Hosted(f"the subject of {sha[:12]} names no pull request")
    number, head = int(match.group(1)), parents[1]
    pulls, _ = gh.get(f"/repos/{repo}/commits/{head}/pulls?per_page=100")
    matches = [pull for pull in pulls if pull.get("number") == number]
    if len(matches) != 1:
        raise Hosted(f"pull request #{number} is not associated with its head {head[:12]}")
    pull = matches[0]
    if pull["head"]["sha"] != head:
        raise Hosted(f"pull request #{number} no longer has head {head[:12]}")
    if ((pull.get("base") or {}).get("repo") or {}).get("full_name") != repo:
        raise Hosted(f"pull request #{number} does not target {repo}")
    source = (pull["head"].get("repo") or {}).get("full_name")
    if not source:
        raise Hosted(f"pull request #{number} has no head repository")
    return number, source


def decide(env, github=GitHub):
    """(pool, reason). Raises Hosted (or anything else) for a hosted answer."""
    event_name = env.get("GITHUB_EVENT_NAME", "")
    if event_name != "merge_group":
        return HOSTED, f"not a merge group (event {event_name or 'unset'})"
    repo = env.get("GITHUB_REPOSITORY", "")
    if not REPO.fullmatch(repo):
        raise Hosted("GITHUB_REPOSITORY is not owner/name")
    with open(env["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
        group = json.load(handle)["merge_group"]
    base, head, base_ref = group["base_sha"], group["head_sha"], group["base_ref"]
    head_ref = group.get("head_ref") or ""
    if not (isinstance(base, str) and SHA.fullmatch(base) and isinstance(head, str) and SHA.fullmatch(head)):
        raise Hosted("the event's base_sha or head_sha is not a full commit SHA")
    if not (isinstance(base_ref, str) and base_ref.startswith("refs/heads/") and len(base_ref) > 11):
        raise Hosted("the event's base_ref is not a branch")
    queue = QUEUE_REF.fullmatch(head_ref)
    if not queue:
        raise Hosted("the event's head_ref is not a merge-queue ref")
    token = env.get("GH_TOKEN", "")
    if not token:
        raise Hosted("no API token")
    gh = github(token)
    chain, landed = first_parents(gh, repo, base_ref[len("refs/heads/"):], head)
    if base != landed and base not in {commit["sha"] for commit in chain}:
        # base_sha is an older target tip only when an entry ahead landed
        # meanwhile; the walk then covers less, never more. Still log it.
        print(f"base_sha {base[:12]} is below the landed base {landed[:12]}")
    # Newest first, and stop at the first member that rules the pool out, so a
    # fork near the top costs one lookup rather than one per member.
    numbers = []
    for commit in chain:
        number, source = member(gh, repo, commit)
        if not numbers and number != int(queue.group(1)):
            raise Hosted(f"head_ref names pull request #{queue.group(1)}, the head merges #{number}")
        if number in numbers:
            raise Hosted("a pull request appears twice in the candidate")
        if source != repo:
            raise Hosted(f"pull request #{number} comes from {source}, not {repo}")
        numbers.append(number)
    listed = ", ".join(f"#{number}" for number in numbers)
    return PAID, f"{len(numbers)} pull request(s) from {repo}: {listed}"


SAVE_GATE = "--save-gate"


def main(env=None, github=GitHub, argv=()):
    env = os.environ if env is None else env
    try:
        pool, reason = decide(env, github)
    except Hosted as exc:
        pool, reason = HOSTED, str(exc)
    except Exception as exc:  # noqa: BLE001 - every failure answers hosted
        pool, reason = HOSTED, f"unexpected {type(exc).__name__}"
    if list(argv) == [SAVE_GATE]:
        save = "true" if pool == PAID else "false"
        title, line = "Database dump", f"save={save}"
        print(f"::notice title={title}::{'saving' if pool == PAID else 'not saving'} this merge group's dump: {reason}")
    else:
        title, line = "Queue runner pool", f"pool={pool}"
        print(f"::notice title={title}::{pool}: {reason}")
        summary = env.get("GITHUB_STEP_SUMMARY")
        if summary and pool == HOSTED:
            try:
                with open(summary, "a", encoding="utf-8") as handle:
                    handle.write(f"- **{title}:** `{pool}` — {reason}\n")
            except OSError as exc:
                print(f"::warning title={title}::could not write the summary ({type(exc).__name__})")
    output = env.get("GITHUB_OUTPUT")
    if output:
        try:
            with open(output, "a", encoding="utf-8") as handle:
                handle.write(f"{line}\n")
        except OSError as exc:
            # No output reads as hosted (no save) in every consumer.
            print(f"::warning title={title}::could not write the output ({type(exc).__name__})")
    return 0


if __name__ == "__main__":
    sys.exit(main(argv=sys.argv[1:]))
