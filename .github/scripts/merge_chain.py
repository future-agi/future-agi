"""The pull requests in a chain of merge-queue merge commits, read from git.

A merge group, and a batch train rollup, is a chain of merge commits on
first parents, each "Merge pull request #N from owner/branch" with the
member's head as its second parent. The members come from these commits,
never from an editable pull request body. The batch train imports this and
writes the same subject; for a rollup it also needs each merge to be one
GitHub made and signed (committer web-flow, verified) with the train App as
its author, which a person with write access cannot forge.

`get(path)` returns the parsed JSON of a GitHub REST path.
"""

from __future__ import annotations

import re
from typing import Callable

MERGE_SUBJECT = re.compile(r"^Merge pull request #(\d+) ")
# The chain from the landed base holds every unlanded queue entry ahead, not
# just one group (max_entries_to_merge on the dev ruleset, which changes), so
# it grows with the queue; 66 has been seen. Leave room, fail past it.
MAX_MEMBERS = 100
# The committer of a merge that GitHub makes through its API or web UI.
SIGNER = "web-flow"


class NotAChain(ValueError):
    """A commit between base and head is not a member merge commit."""


def merge_subject(number: int, owner: str, branch: str) -> str:
    return f"Merge pull request #{number} from {owner}/{branch}"


def landed_base(get: Callable[[str], dict], repo: str, branch: str, head: str) -> str:
    """Where the chain leaves the target branch: the merge base of the branch
    and head. A merge_group event's base_sha is the group's parent, which
    under HEADGREEN can be the entry ahead (also unlanded)."""
    return get(f"/repos/{repo}/compare/{branch}...{head}")["merge_base_commit"]["sha"]


def signed_by(commit: dict, author: str) -> bool:
    """A REST commit that GitHub signed (verified, committer web-flow) with
    `author` (a bot login, "[bot]" optional) as its GitHub author, a Bot: a
    person who renames to the bot's plain login is not it."""

    def login(user) -> str:
        return ((user or {}).get("login") or "").removesuffix("[bot]")

    verification = (commit.get("commit") or {}).get("verification") or {}
    return (
        verification.get("verified") is True
        and login(commit.get("committer")) == SIGNER
        and bool(author)
        and (commit.get("author") or {}).get("type") == "Bot"
        and login(commit.get("author")) == author.removesuffix("[bot]")
    )


def members(
    get: Callable[[str], dict],
    repo: str,
    base: str,
    head: str,
    limit: int = MAX_MEMBERS,
    author: str | None = None,
) -> list[tuple[int, str]]:
    """[(pull request, member head)] from the merge commits base..head on
    first parents, newest first. Raise NotAChain on any other commit, and,
    with `author`, on a merge that is not signed_by(author)."""
    out, sha = [], head
    while sha != base:
        if len(out) >= limit:
            raise NotAChain(f"more than {limit} commits between base and head")
        commit = get(f"/repos/{repo}/commits/{sha}")
        parents = [p["sha"] for p in commit.get("parents") or []]
        match = MERGE_SUBJECT.match(commit["commit"]["message"])
        if len(parents) != 2 or not match:
            raise NotAChain(f"{sha[:12]} is not a merge-queue merge commit")
        if author is not None and not signed_by(commit, author):
            raise NotAChain(f"{sha[:12]} is not a merge GitHub signed for {author}")
        out.append((int(match[1]), parents[1]))
        sha = parents[0]
    return out
