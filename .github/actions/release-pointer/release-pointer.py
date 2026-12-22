#!/usr/bin/env python3
"""Name or refuse the release pointer a workflow run pairs its satellites with.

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

A `release/vX.Y` release line names commits in a separate release record rather
than same-named satellite branches, which is not wired into the CI sites yet
(#8713). Until then, any run involving a `release/vX.Y` release line is refused
instead of pairing satellites by branch name: a release line opened into any
base, a manual/push run on a release line or release-named tag, or any other
branch pointing at a release line's current commit. When a pull request's base
is a release line, the pairing helpers omit that base branch name and walk the
remaining chain.

The one exception is the release certification run: release-images.yml calls
Backend CI with scope full at each vX.Y.Z tag it publishes, and every build and
publish job needs that run to pass. Backend CI marks that run with
RELEASE_GATE=true (set only when the caller is release-images on a tag ref), and
a release-named tag run carrying it keeps the pre-existing pairing: an empty
pointer, no tag or commit-alias refusal. A release line branch stays refused
even with the mark, and any other run on a release-named tag is still refused.

Writes `pointer=<name or empty>` to GITHUB_OUTPUT.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

RELEASE_HEAD = re.compile(r"release-please--\S+")
SHA = re.compile(r"[0-9a-f]{40}")
# A release line branch, cut once per minor release and kept for its patches.
RELEASE_LINE = re.compile(r"release/v[0-9]+\.[0-9]+")
# Release-named tags (for example v1.67.0, v1.67.0-rc.1, v1.67, release/v1.67).
RELEASE_TAG = re.compile(
    r"(?:release/)?v[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?"
)
# The tags release-images.yml publishes (its push trigger): vX.Y.Z, vX.Y.Z-beta.N, vX.Y.Z-rc.N.
RELEASE_GATE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-(?:beta|rc)\.[0-9]+)?")
# GitHub's subject for the release train's merge of a dev pointer or a release line into main.
RELEASE_MERGE = re.compile(
    r"Merge pull request #[0-9]+ from future-agi/(release/dev-[0-9a-f]{9}|release/v[0-9]+\.[0-9]+)"
)
TRUNK_BRANCHES = frozenset({"dev", "main"})
RETRY_DELAYS = (2, 5, 15)


class PointerError(RuntimeError):
    """The commit under test does not identify a safe release pairing."""


def is_release_head(head: str) -> bool:
    return bool(RELEASE_HEAD.fullmatch(head or ""))


def _git(repo: Path, *args: str, clear_github_auth: bool = False) -> str:
    cmd = ["git", "-C", str(repo)]
    if clear_github_auth:
        cmd.extend(["-c", "http.https://github.com/.extraheader="])
    cmd.extend(args)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as exc:
        raise PointerError(f"git {args[0]} timed out") from exc
    if result.returncode:
        raise PointerError(f"git {args[0]} failed with exit code {result.returncode}")
    return result.stdout


def _git_with_retry(
    repo: Path, *args: str, clear_github_auth: bool = False
) -> str:
    last_exc: PointerError | None = None
    for delay in (*RETRY_DELAYS, None):
        try:
            return _git(repo, *args, clear_github_auth=clear_github_auth)
        except PointerError as exc:
            last_exc = exc
            if delay is None:
                raise
            time.sleep(delay)
    raise last_exc  # pragma: no cover


def parents(repo: Path, commit: str) -> list[str]:
    line = _git(repo, "rev-list", "--parents", "-n", "1", commit).split()
    if not line or not all(SHA.fullmatch(sha) for sha in line):
        raise PointerError(f"Could not read the parents of {commit}")
    return line[1:]


def _tag_from_inputs(event: str, head: str, ref: str, ref_name: str) -> str:
    if ref.startswith("refs/tags/"):
        return ref.removeprefix("refs/tags/")
    if event == "workflow_dispatch" and not ref and RELEASE_TAG.fullmatch(head or ref_name or ""):
        return head or ref_name
    return ""


def _branch_from_inputs(head: str, ref: str, ref_name: str) -> str:
    if head:
        return head
    if ref.startswith("refs/heads/"):
        return ref.removeprefix("refs/heads/")
    if not ref.startswith("refs/") and ref_name:
        return ref_name
    return ""


def release_line_heads(repo: Path, *, fetch: bool = True, probe=None) -> dict[str, str]:
    """Return {branch: sha} for all release/vX.Y release lines."""
    if probe is not None:
        return probe()
    _git(repo, "rev-parse", "--git-dir")
    remotes = _git(repo, "remote").split()
    lines: dict[str, str] = {}
    if "origin" in remotes and fetch:
        listing = _git_with_retry(
            repo,
            "ls-remote",
            "--heads",
            "origin",
            "refs/heads/release/v*",
            clear_github_auth=True,
        )
        prefix = "refs/heads/"
    else:
        # Local test fixtures or fetch=False read already-present refs.
        listing = _git(repo, "show-ref")
        prefix = ""
    for row in listing.splitlines():
        parts = row.split()
        if len(parts) != 2:
            continue
        sha, full_ref = parts
        if not SHA.fullmatch(sha):
            continue
        for candidate_prefix in (prefix, "refs/heads/", "refs/remotes/origin/"):
            if candidate_prefix and full_ref.startswith(candidate_prefix):
                name = full_ref.removeprefix(candidate_prefix)
                if RELEASE_LINE.fullmatch(name):
                    lines[name] = sha
                break
    return lines


def _candidate_head_commit(
    repo: Path,
    event: str,
    tested: str,
    head_sha: str,
    *,
    fetch: bool,
) -> str:
    if event == "pull_request":
        if SHA.fullmatch(head_sha or ""):
            return head_sha
        if SHA.fullmatch(tested or ""):
            if fetch:
                _git(
                    repo,
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--depth=2",
                    "origin",
                    tested,
                    clear_github_auth=True,
                )
            merge = parents(repo, tested)
            return merge[1] if len(merge) == 2 else tested
        return ""
    if event in ("workflow_dispatch", "push"):
        return tested if SHA.fullmatch(tested or "") else ""
    return ""


def is_release_gate_tag(event: str, ref: str) -> bool:
    """A push or dispatch run of the release certification on a release-named tag."""
    if event not in ("push", "workflow_dispatch") or not ref.startswith("refs/tags/"):
        return False
    return bool(RELEASE_GATE_TAG.fullmatch(ref.removeprefix("refs/tags/")))


def _safe_ref(value: str, max_len: int = 128) -> str:
    cleaned = value.replace("\r", " ").replace("\n", " ")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "..."
    return repr(cleaned)


def _escape_workflow_command(message: str) -> str:
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _refuse_release_line_if_named(
    event: str, head: str, base: str, ref: str, ref_name: str
) -> None:
    if event == "pull_request" and RELEASE_LINE.fullmatch(head or ""):
        if base == "main":
            raise PointerError(
                f"{head} into main pairs its satellites only at the commits its release "
                "recorded, which is not designed yet, so it is refused rather than "
                "paired by branch name."
            )
        target_base = _safe_ref(base) if base else "'unset'"
        raise PointerError(
            f"{head} is a release line; pairing its satellites by branch name is "
            f"refused (target base {target_base})."
        )
    tag = _tag_from_inputs(event, head, ref, ref_name)
    if tag and RELEASE_TAG.fullmatch(tag):
        raise PointerError(
            f"Release-named tag {tag} cannot pair its satellites by ref name."
        )
    branch = _branch_from_inputs(head, ref, ref_name)
    if event != "pull_request" and RELEASE_LINE.fullmatch(branch):
        raise PointerError(
            f"Release line {branch} cannot pair its satellites by branch name."
        )


def derive(
    repo: Path,
    event: str,
    head: str,
    base: str,
    tested: str,
    *,
    ref: str = "",
    ref_name: str = "",
    head_sha: str = "",
    fetch: bool = True,
    release_lines=None,
    release_gate: bool = False,
) -> str:
    """Return the pointer branch name, or "" when the existing order applies."""
    if release_gate and not head and is_release_gate_tag(event, ref):
        # The release certification run keeps the order it had before release
        # lines were refused; see the module docstring.
        return ""
    _refuse_release_line_if_named(event, head, base, ref, ref_name)
    release_into_main = event == "pull_request" and is_release_head(head) and base == "main"
    branch = _branch_from_inputs(head, ref, ref_name)
    if not release_into_main and (event == "pull_request" or (event in ("workflow_dispatch", "push") and branch not in TRUNK_BRANCHES)):
        commit_sha = _candidate_head_commit(repo, event, tested, head_sha, fetch=fetch)
        if commit_sha:
            lines = release_line_heads(repo, fetch=fetch, probe=release_lines)
            for line_name, line_sha in lines.items():
                if commit_sha == line_sha:
                    label = branch or commit_sha[:12]
                    raise PointerError(
                        f"{label} points at release line {line_name}'s commit {line_sha[:12]}; "
                        "pairing its satellites by branch name is refused."
                    )
    if not release_into_main:
        return ""
    if not SHA.fullmatch(tested or ""):
        raise PointerError("The commit under test must be a full SHA")
    if fetch:
        # A depth-1 checkout records no parents; three levels reach main's tip's parents.
        _git(
            repo,
            "fetch",
            "--quiet",
            "--no-tags",
            "--depth=3",
            "origin",
            tested,
            clear_github_auth=True,
        )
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
            ref=os.environ.get("GITHUB_REF", ""),
            ref_name=os.environ.get("GITHUB_REF_NAME", ""),
            head_sha=os.environ.get("PR_HEAD_SHA", ""),
            release_gate=os.environ.get("RELEASE_GATE", "") == "true",
        )
    except PointerError as exc:
        print(f"::error::{_escape_workflow_command(str(exc))}")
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
