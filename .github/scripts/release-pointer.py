#!/usr/bin/env python3
"""Name the release pointer a release-please pull request pairs its satellites with.

release-please opens its version pull request against main right after a dev to
main release lands. That release is a merge of the `release/dev-<sha9>` pointer,
and the release train creates a branch of the same name in each satellite
repository (futureagi-sdk, traceAI, ee) at the commit it shipped. The version
pull request's own head, `release-please--branches--main`, also exists in those
repositories as *their* pending release branch, so it must never be used to pair
them.

For a `release-please--*` pull request into main, the pointer is read from the
topology of the commit under test: its first parent is main's tip, and main's
tip must be the release train's merge of `release/dev-<sha9>`, with the released
dev commit as its second parent. Anything else fails, for example a tip that is
a hotfix or an earlier release-please merge: an older pointer does not describe
the tree under test, so the release-please pull request must follow a train merge.

A release line, `release/vX.Y`, names no commit, so a release-please pull request
that follows the merge of a release line is refused until pairing it is designed.
A pull request from a release line into main is refused too: the satellites have
branches of the same name, and pairing by name could test commits the release
never recorded.

Every other event or head prints an empty pointer, which leaves the existing
resolution order unchanged. Writes `pointer=<name or empty>` to GITHUB_OUTPUT.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

RELEASE_HEAD = re.compile(r"release-please--\S+")
SHA = re.compile(r"[0-9a-f]{40}")
# A release line branch, cut once per minor release and kept for its patches.
RELEASE_LINE = re.compile(r"release/v[0-9]+\.[0-9]+")
# GitHub's subject for the release train's merge of a dev pointer or a release line into main.
RELEASE_MERGE = re.compile(
    r"Merge pull request #[0-9]+ from future-agi/(release/dev-[0-9a-f]{9}|release/v[0-9]+\.[0-9]+)"
)


class PointerError(RuntimeError):
    """The commit under test does not identify a release pointer."""


def is_release_head(head: str) -> bool:
    return bool(RELEASE_HEAD.fullmatch(head or ""))


def _git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=120, check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as exc:
        raise PointerError(f"git {args[0]} timed out") from exc
    if result.returncode:
        raise PointerError(f"git {args[0]} failed with exit code {result.returncode}")
    return result.stdout


def parents(repo: Path, commit: str) -> list[str]:
    line = _git(repo, "rev-list", "--parents", "-n", "1", commit).split()
    if not line or not all(SHA.fullmatch(sha) for sha in line):
        raise PointerError(f"Could not read the parents of {commit}")
    return line[1:]


def derive(repo: Path, event: str, head: str, base: str, tested: str, *, fetch: bool = True) -> str:
    """Return the pointer branch name, or "" when the existing order applies."""
    if event == "pull_request" and base == "main" and RELEASE_LINE.fullmatch(head or ""):
        raise PointerError(
            f"{head} into main pairs its satellites only at the commits its release recorded, "
            "which is not designed yet, so it is refused rather than paired by branch name."
        )
    if event != "pull_request" or not is_release_head(head) or base != "main":
        return ""
    if not SHA.fullmatch(tested or ""):
        raise PointerError("The commit under test must be a full SHA")
    if fetch:
        # A depth-1 checkout records no parents; three levels reach main's tip's parents.
        _git(repo, "fetch", "--quiet", "--no-tags", "--depth=3", "origin", tested)
    merge = parents(repo, tested)
    if len(merge) != 2:
        raise PointerError(
            f"Expected the pull request merge commit {tested} to have two parents, found {len(merge)}"
        )
    tip = merge[0]
    released = parents(repo, tip)
    subject = _git(repo, "log", "-1", "--format=%s", tip).strip()
    named = RELEASE_MERGE.fullmatch(subject)
    if named and RELEASE_LINE.fullmatch(named.group(1)):
        raise PointerError(
            f"main's tip {tip} ({subject!r}) merges the release line {named.group(1)}, which names no "
            "commit. Pairing a release-please pull request with a release line is not designed yet, so "
            "there is no release pointer to pair with."
        )
    if len(released) != 2 or not named or named.group(1) != f"release/dev-{released[1][:9]}":
        raise PointerError(
            f"main's tip {tip} ({subject!r}, {len(released)} parent(s)) is not a release train merge of "
            "release/dev-<sha9>, so there is no release pointer to pair with. A release-please pull "
            "request into main must follow a train merge; a hotfix or release-please merge is not one."
        )
    return named.group(1)


def main() -> int:
    try:
        pointer = derive(
            Path.cwd(),
            os.environ.get("GITHUB_EVENT_NAME", ""),
            os.environ.get("HEAD", ""),
            os.environ.get("BASE", ""),
            os.environ.get("GITHUB_SHA", ""),
        )
    except PointerError as exc:
        print(f"::error::{exc}")
        return 1
    output = os.environ.get("GITHUB_OUTPUT")
    if not output:
        print("::error::GITHUB_OUTPUT is required")
        return 1
    with Path(output).open("a") as handle:
        handle.write(f"pointer={pointer}\n")
    if pointer:
        print(f"Satellites pair with the release pointer {pointer}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
