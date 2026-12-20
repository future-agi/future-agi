"""Guard PR approvals against post-approval code changes using git patch-id.

Compares the stable git patch-id of the effective diff at the latest active
APPROVED review commit against the PR's current head commit:
- No active approval yet -> PASS (initial review still required by ruleset).
- Active approval already on current head SHA -> PASS.
- Approved commit differs from head SHA, but effective diff vs base has the
  exact same stable git patch-id (clean dev merge/rebase) -> PASS.
- Effective diff changed after approval (or commit cannot be verified) -> FAIL.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

DECISIVE_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


def latest_active_approvals(reviews: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return active APPROVED review records (one per reviewer, ordered newest first).

    A reviewer's latest decisive review state (APPROVED, CHANGES_REQUESTED,
    DISMISSED) wins over earlier reviews; COMMENTED/PENDING reviews do not
    override an earlier approval.
    """
    latest_by_user: dict[str, tuple[int, dict[str, Any]]] = {}
    for idx, review in enumerate(reviews):
        state = (review.get("state") or "").upper()
        if state not in DECISIVE_STATES:
            continue
        user = review.get("user") or {}
        login = user.get("login")
        if not login:
            continue
        latest_by_user[login] = (idx, review)

    approvals = [
        (idx, rev)
        for idx, rev in latest_by_user.values()
        if (rev.get("state") or "").upper() == "APPROVED"
    ]
    approvals.sort(key=lambda item: item[0], reverse=True)
    return [rev for _, rev in approvals]


def fetch_pr_reviews(
    repo: str,
    pr_number: int,
    token: str,
    api_url: str = "https://api.github.com",
) -> list[dict[str, Any]]:
    """Fetch all reviews for ``repo`` PR ``pr_number`` via GitHub REST API."""
    reviews: list[dict[str, Any]] = []
    page = 1
    while True:
        url = (
            f"{api_url.rstrip('/')}/repos/{repo}/pulls/{pr_number}/reviews"
            f"?per_page=100&page={page}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "review-patch-id-guard",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            chunk = json.loads(resp.read().decode("utf-8"))
        if not isinstance(chunk, list):
            raise TypeError(f"Unexpected reviews payload: {type(chunk).__name__}")
        reviews.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    return reviews


def _git(repo_dir: str, *args: str, input_bytes: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["git", "-C", repo_dir, *args],
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {err}")
    return proc.stdout


def _ensure_commit(repo_dir: str, commit_sha: str) -> None:
    """Best-effort fetch ``commit_sha`` from ``origin`` if not already present locally."""
    check = subprocess.run(
        ["git", "-C", repo_dir, "cat-file", "-e", f"{commit_sha}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if check.returncode == 0:
        return
    remotes = subprocess.run(
        ["git", "-C", repo_dir, "remote"],
        capture_output=True,
        text=True,
        check=False,
    )
    if remotes.returncode == 0 and "origin" in remotes.stdout.split():
        subprocess.run(
            ["git", "-C", repo_dir, "fetch", "--no-tags", "origin", commit_sha],
            capture_output=True,
            check=False,
        )


def effective_patch_id(repo_dir: str, base_ref: str, commit_sha: str) -> str:
    """Return the stable git patch-id of ``merge-base(base_ref, commit_sha)..commit_sha``.

    Returns an empty string if the effective diff is empty.
    """
    _ensure_commit(repo_dir, commit_sha)
    merge_base = (
        _git(repo_dir, "merge-base", base_ref, commit_sha).decode("utf-8").strip()
    )
    if not merge_base:
        raise RuntimeError(
            f"Could not resolve merge-base for {base_ref} and {commit_sha}"
        )
    diff_bytes = _git(repo_dir, "diff", "--binary", merge_base, commit_sha)
    if not diff_bytes:
        return ""
    out = (
        _git(repo_dir, "patch-id", "--stable", input_bytes=diff_bytes)
        .decode("utf-8")
        .strip()
    )
    if not out:
        return ""
    return out.split()[0]


def evaluate_guard(
    *,
    repo_dir: str,
    base_ref: str,
    head_sha: str,
    reviews: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Evaluate whether ``head_sha`` preserves an active approval's effective diff."""
    active = latest_active_approvals(reviews)
    if not active:
        return True, "No active approval yet; waiting for initial review."

    for rev in active:
        if rev.get("commit_id") == head_sha:
            login = (rev.get("user") or {}).get("login", "reviewer")
            return (
                True,
                f"Active approval by @{login} matches current head {head_sha[:12]}.",
            )

    latest = active[0]
    approved_sha = latest.get("commit_id") or ""
    login = (latest.get("user") or {}).get("login", "reviewer")
    if not approved_sha:
        return (
            False,
            f"Latest approval by @{login} has no commit_id; re-review required.",
        )

    try:
        approved_pid = effective_patch_id(repo_dir, base_ref, approved_sha)
        head_pid = effective_patch_id(repo_dir, base_ref, head_sha)
    except RuntimeError as exc:
        return (
            False,
            (
                f"Could not verify patch-id between approved {approved_sha[:12]} and "
                f"head {head_sha[:12]}: {exc}. Re-review required."
            ),
        )

    if approved_pid and approved_pid == head_pid:
        return (
            True,
            (
                f"Patch-ID {head_pid[:12]} unchanged since approval by @{login} at "
                f"{approved_sha[:12]} (clean base sync)."
            ),
        )

    return (
        False,
        (
            f"Code changed after approval by @{login} at {approved_sha[:12]} "
            f"(approved patch-id={approved_pid[:12] or 'empty'}, "
            f"head patch-id={head_pid[:12] or 'empty'}); re-review required."
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument("--pr", type=int, required=True, help="Pull request number")
    parser.add_argument(
        "--base-ref", required=True, help="Git base ref (e.g. origin/dev)"
    )
    parser.add_argument("--head-sha", required=True, help="PR head commit SHA")
    parser.add_argument("--repo-dir", default=".", help="Path to git repository")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("::error::GITHUB_TOKEN is required to read PR reviews.", file=sys.stderr)
        return 1

    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    try:
        reviews = fetch_pr_reviews(args.repo, args.pr, token, api_url=api_url)
    except (
        urllib.error.URLError,
        OSError,
        RuntimeError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        print(f"::error::Failed to fetch PR reviews: {exc}", file=sys.stderr)
        return 1

    passed, message = evaluate_guard(
        repo_dir=args.repo_dir,
        base_ref=args.base_ref,
        head_sha=args.head_sha,
        reviews=reviews,
    )
    if passed:
        print(f"Review Patch-ID Guard PASS: {message}")
        return 0
    print(f"::error::{message}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
