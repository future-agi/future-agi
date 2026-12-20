"""Choose branch tips for the Skills producer. Never resolve a tag or PR merge ref."""

import argparse
import json
import re
import subprocess
import sys
import time


REPOSITORIES = {"sdk": "futureagi-sdk", "traceai": "traceAI"}
# release-please opens version pull requests from this head in every repository,
# so the satellites have their own, unrelated branches of the same name.
RELEASE_HEAD = re.compile(r"release-please--\S+")
RELEASE_LINE = re.compile(r"release/v[0-9]+\.[0-9]+")
RELEASE_TAG = re.compile(
    r"(?:release/)?v[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?"
)
POINTER = re.compile(r"release/dev-[0-9a-f]{9}")
RETRY_DELAYS = (5, 15, 45)  # seconds between attempts at listing one repository


def choose(repository, candidates, listing):
    heads = {ref: sha for sha, ref in (line.split("\t") for line in listing.splitlines())}
    for branch in candidates:
        ref = f"refs/heads/{branch}"
        if ref in heads:
            sha = heads[ref]
            if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40:
                raise ValueError(f"Invalid branch tip for {repository} {ref}")
            return {"branch": branch, "commit": sha}
    raise ValueError(f"No matching branch in {repository}: {', '.join(candidates)}")


def advertised_heads(repository):
    """`git ls-remote --heads`, retried with backoff. A transport error or timeout is never read
    as an absent branch: after the last attempt it fails the job, naming the cause."""
    url = f"https://github.com/future-agi/{repository}.git"
    for attempt, delay in enumerate((*RETRY_DELAYS, None), 1):
        try:
            return subprocess.check_output(["git", "ls-remote", "--heads", url], text=True, timeout=60)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            if delay is None:
                raise RuntimeError(f"Could not list {repository} branches after {attempt} attempts "
                                   f"(transport error, not an absent branch): {error}") from error
            print(f"git ls-remote {repository} failed (attempt {attempt}); retrying in {delay}s", file=sys.stderr)
            time.sleep(delay)


def candidates_for(head, base, pointer=""):
    """Branch names to try, in order: head, base, dev, main. A release-please
    branch name is never a candidate, as head or base, because each satellite has
    its own branch of that name. A release/vX.Y release line is refused as head
    and left out of the chain when used as base. A release-please pull request
    into main pairs only with the release pointer of main's tip, and fails if
    there is none."""
    if pointer and not POINTER.fullmatch(pointer):
        raise ValueError(f"Invalid release pointer: {pointer!r}")
    if RELEASE_LINE.fullmatch(head or ""):
        raise ValueError(f"Release line {head} cannot pair Skills satellites by branch name")
    if RELEASE_HEAD.fullmatch(head or "") and base == "main":
        if not pointer:
            raise ValueError(f"{head} into main needs the release pointer of main's tip; none was derived")
        return [pointer]
    if pointer:
        raise ValueError("A release pointer applies only to a release-please pull request into main")
    return list(dict.fromkeys(
        branch
        for branch in (head, base, "dev", "main")
        if branch and not RELEASE_HEAD.fullmatch(branch) and not RELEASE_LINE.fullmatch(branch)
    ))


def resolve(head, base, pointer=""):
    candidates = candidates_for(head, base, pointer)
    result = {}
    for component, repository in REPOSITORIES.items():
        # One advertisement per repository. A transport error is not an absent branch.
        result[component] = choose(repository, candidates, advertised_heads(repository))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("head", help="PR head branch, pushed branch or merge-group target branch")
    parser.add_argument("base", nargs="?", default="", help="PR base branch")
    parser.add_argument("--release-pointer", default="", help="release/dev-<sha9> for a release-please PR into main")
    args = parser.parse_args()
    print(json.dumps(resolve(args.head, args.base, args.release_pointer)))
