#!/usr/bin/env python3
"""Approve a low-tier pull request on a passing devflow agent review.

Runs from .github/workflows/admin-pr-approval.yml (pull_request_target) and
.github/workflows/devflow-approval-sweep.yml (schedule) when APPROVAL_MODE is
`devflow` or `observe`. Both run main's copy of this file with the approver
App token, and read the pull request through the API only: no pull request
code runs here. It decides, then does one of these (tier contract v2; tiers
are ordinal, low < medium < high, and the final tier is the highest of the
reviewer's tier, the verdict's diff-only tier_check and the deterministic
scan):

- approve (low): the approver App approves the head and adds devflow:train.
- train (medium): no bot approval; it adds devflow:train, and the train holds
  the pull request until a person with write access approves the head. Tight
  mode and a review that asks for a person make a low tier medium.
- needs-human (high): the needs-human label; the pull request goes alone.
- wait: no trusted verdict on this head yet.
- skip: closed, a fork, or a batch train rollup: a pull request whose author
  is the train App (a Bot with TRAIN_LOGIN). Never the label or the branch
  name: any writer sets those on their own pull request. The train and its
  own approval job judge a rollup; this never touches it, so it never
  withdraws the approver App's rollup approval.

A release back-merge (see is_backmerge: authored by the release bot, from a
chore/backmerge-main-v* branch of this repository, into dev) has no reviewer
verdict. It is approved (low) when backmerge_problems() finds the head is dev
merged with the release tag on main, taking main's changes whole and nothing
else, and the scan is clean; any problem is needs-human, and tight mode makes
it train.

Every result but approve withdraws the approver's live approvals, except the
admin rule's on a qualifying author's pull request (see withdrawable); wait and
needs-human also remove devflow:train. Before each approval or label it adds,
it reads the pull request again. In `observe` mode it only writes the
decision to the job summary.

    python3 -I devflow_approval.py --repo owner/name (--pr 1234 | --sweep) [--mode devflow|observe]

The rules are in `decide()`, which is pure so test_devflow_approval.py feeds
it fixtures. The review format is the devflow-review/v1 contract that /land
and review-inbox use.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.parse
from typing import Optional, Sequence

REVIEW_MARKER = "<!-- devflow-review:v1 -->"
JSON_BLOCK = re.compile(r"```json\s*\n(.*?)\n\s*```", re.S)
JSON_FENCE = "```json"
WRITE = {"admin", "write"}
STOP_LABEL = "needs-human"
TRAIN_LABEL = "devflow:train"
HOLD_LABEL = "train:hold"  # a person took the pull request off the train
# The batch train's rollups (devflow_train.py). Only the author, the train
# App, identifies one: a writer can put the label or the branch prefix on
# any pull request.
ROLLUP_LABEL = "devflow:rollup"
TRAIN_BRANCH_PREFIX = "chore/devflow-train-"
TRAIN_LOGIN = "futureagi-devflow-train[bot]"  # REST user.login, with [bot]
REVIEWED_LABEL = "devflow:reviewed"
# The admin rule's approval bodies (admin-pr-approval.yml, approve job): one
# for an admin author, one for a trusted author. The same App writes them, so
# only these bodies tell the two rules apart.
ADMIN_APPROVAL_BODY = (
    "Approved automatically: the author is a repository admin. "
    "The change still lands only through its branch's required checks."
)
TRUSTED_APPROVAL_BODY = (
    "Approved automatically: the author is on the trusted-author list. "
    "The change still lands only through its branch's required checks."
)
RULE_BODIES = (ADMIN_APPROVAL_BODY, TRUSTED_APPROVAL_BODY)
# A release back-merge: the release bot merges a release tag back into dev. It
# is identified by its author, never by a label, and the branch name only
# narrows it. Its approval is the approver App's own, so it is withdrawn like
# any devflow approval and is not in RULE_BODIES.
RELEASE_BOT_LOGIN = "futureagi-release-bot[bot]"  # REST user.login, with [bot]
BACKMERGE_HEAD = re.compile(r"chore/backmerge-main-v([0-9]+)")  # fullmatch
RELEASE_TAG = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")  # fullmatch, ASCII digits only
TRAIN_JSON = "release/train.json"
CHANGELOG = "CHANGELOG.md"
BACKMERGE_APPROVAL_BODY = (
    "Approved automatically: a release back-merge (dev merged with the release tag), checked mechanically. "
    "The change still lands only through its branch's required checks."
)
BASE = "dev"
MAIN = "main"  # the branch a release tag must be on
# The five trees a back-merge is judged on: the merge base of the two parents,
# parent 1 (dev's side), parent 2 (the tag's side), the head itself and dev's
# tip as it is now.
TREE_NAMES = ("base", "parent1", "parent2", "head", "dev")
SHA = re.compile(r"[0-9a-f]{40}")  # fullmatch: a full lowercase commit sha, never a name
# A compare status that puts its first commit on the second's history.
ON_BRANCH = ("identical", "ahead")
LIST_CAP = 10  # paths named in one reason
MODES = ("devflow", "observe")
TIERS = ("low", "medium", "high")  # ordinal
# Changes to approval, reviewer assignment, CI or queue policy, their
# workflows and the ruleset config always need a person, on either side of a
# rename. The batch train imports this floor too.
FLOOR_PREFIXES = (
    ".github/",
    "scripts/",
    "futureagi/.ci/",
    "e2e/scripts/",
    ".agents/skills/",
    ".claude/",
)
FLOOR_FILES = (
    "futureagi/pytest.ini",
    "futureagi/pyproject.toml",
    "deploy/update/raw-sql-sources.json",
)
# The deterministic risk scan reads only the pull request's changed files, no
# model: the floor, destructive Django operations and TrajectDB statements in
# a migration, any change to a manifest's dependency tables, and any change to
# a lockfile or a requirements*.txt.
DJANGO_MIGRATION = re.compile(r"(^|/)migrations/(?!__init__\.py$)[^/]+\.py$")
DJANGO_RISK = re.compile(r"\b(RemoveField|DeleteModel|RenameField|RenameModel|RunSQL|RunPython)\b")
TRAJECTDB_MIGRATION = re.compile(r"^futureagi/tracer/services/trajectdb/schema/[^/]+\.sql$")
# PURGE TRACE erases a trace's spans and scores for good, in every project.
TRAJECTDB_RISK = re.compile(
    r"\b(DROP|RENAME|TRUNCATE|PURGE)\b|\bALTER\s+TABLE\b[^;]*?\b(DELETE|UPDATE)\b",
    re.IGNORECASE | re.DOTALL,
)
SQL_COMMENT = re.compile(r"--[^\n]*")
# Dependency tables per manifest, as dotted keys.
PYPROJECT_TABLES = (
    "build-system.requires",
    "project.dependencies",
    "project.optional-dependencies",
    "dependency-groups",
    "tool.uv.dev-dependencies",
    "tool.uv.constraint-dependencies",
    "tool.uv.override-dependencies",
    "tool.uv.sources",
    "tool.uv.index",
    "tool.poetry.dependencies",
    "tool.poetry.dev-dependencies",
    "tool.poetry.group",
)
PACKAGE_TABLES = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
    "overrides",
    "resolutions",
)
MANIFESTS = ("pyproject.toml", "package.json", "go.mod")
# What actually gets installed: any change to one, in any directory, is a hit.
LOCKFILES = ("uv.lock", "yarn.lock", "package-lock.json", "pnpm-lock.yaml", "go.sum")
REQUIREMENTS = re.compile(r"^requirements[^/]*\.txt$")
GO_DIRECTIVE = re.compile(r"^(require|replace)\b\s*(\()?\s*(.*)$")
# The pull request files listing stops at this many files.
FILES_CAP = 3000
EDITS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviews(first: 100) {
        nodes { databaseId userContentEdits(first: 20) { totalCount nodes { editor { login } } } }
      }
    }
  }
}
"""
SWEEP_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number baseRefName
        labels(first: 50) { nodes { name } }
        reviews(states: APPROVED, first: 50) { nodes { author { login } } }
      }
    }
  }
}
"""


def lower(value) -> str:
    return str(value or "").lower()


def login_key(login) -> str:
    """One form for REST ("app[bot]") and GraphQL ("app") logins."""
    return lower(login).removesuffix("[bot]")


def trusted_logins(value) -> frozenset:
    """The repository variable AUTO_APPROVE_LOGINS as lower-case logins.
    Commas or whitespace separate them; empty entries are dropped."""
    return frozenset(login for login in re.split(r"[\s,]+", lower(value)) if login)


def author_qualifies(pr: dict, permissions: dict, trusted: frozenset) -> bool:
    """True when the admin rule approves this author: an admin, or, into dev
    only, a listed login with write access (maintain reads as write). The
    same test as the admin job in admin-pr-approval.yml."""
    author = lower((pr.get("user") or {}).get("login"))
    permission = permissions.get(author)
    if permission == "admin":
        return True
    return (pr.get("base") or {}).get("ref") == BASE and permission in WRITE and author in trusted


def name_of(review: dict) -> str:
    return (review.get("user") or {}).get("login") or ""


class NoVerdict(ValueError):
    """The body does not hold exactly one ```json block after the marker."""


def parse_review(body: str) -> dict:
    """Return the verdict JSON of one review body. Raise NoVerdict unless the
    body holds exactly one ```json fence, after the marker (parsing v2.1: a
    finding's text could carry a fenced fake verdict), and ValueError if the
    verdict is malformed."""
    fences = body.count(JSON_FENCE)
    if fences != 1:
        raise NoVerdict(f"{fences} ```json blocks, not exactly 1")
    match = JSON_BLOCK.search(body)
    if not match or match.start() < body.find(REVIEW_MARKER):
        raise NoVerdict("the ```json block is not a closed block after the marker")
    verdict = json.loads(match.group(1))
    if not isinstance(verdict, dict) or verdict.get("schema") != "devflow-review/v1":
        raise ValueError("schema is not devflow-review/v1")
    if not isinstance(verdict.get("findings"), list):
        raise ValueError("findings is not a list")
    return verdict


def assigned_login(events: list, assigner: str):
    """The reviewer the assigner (the approver App, whose key only merged code
    reads) requested last, from the issue events. A request or removal by
    anyone else, the author or any workflow's GITHUB_TOKEN, changes nothing;
    a comment or a pull request body never assigns."""
    reviewer = None
    for event in events:
        if login_key((event.get("review_requester") or event.get("actor") or {}).get("login")) != login_key(assigner):
            continue
        requested = (event.get("requested_reviewer") or {}).get("login")
        if event.get("event") == "review_requested" and requested:
            reviewer = requested
        elif event.get("event") == "review_request_removed" and login_key(requested) == login_key(reviewer):
            reviewer = None
    return reviewer


def max_tier(*tiers) -> str:
    """The ordinal maximum of low < medium < high. Anything else (a missing,
    misspelt or unknown tier) is high."""
    if any(tier not in TIERS for tier in tiers):
        return "high"
    return max(tiers, key=TIERS.index)


def withdrawable(reviews: list, approver: str, edits: dict, qualifies: bool) -> list:
    """Ids of the approver's reviews that still approve, on any commit, except
    the admin rule's own on a qualifying author's pull request (see
    author_qualifies): that rule approves the author's next head again, so
    withdrawing it only drops the pull request from the queue. An approval is
    the admin rule's only with one of its exact bodies, never edited by
    another login. Either body counts, so an admin moved to the trusted-author
    list (or back) keeps the approval already on their pull request."""
    return [
        r.get("id")
        for r in reviews
        if login_key(name_of(r)) == login_key(approver)
        and r.get("state") == "APPROVED"
        and not (qualifies and r.get("body") in RULE_BODIES and not edited_by_others(r, edits))
    ]


def edited_by_others(review: dict, edits: dict) -> bool:
    """True unless every recorded edit of the review body is by its author.
    `edits` maps a review id to its editors' logins, or None when the list is
    incomplete; a review it does not know counts as edited."""
    if review.get("id") not in edits:
        return True
    editors = edits[review.get("id")]
    return editors is None or any(login_key(e) != login_key(name_of(review)) for e in editors)


def floor_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        path.startswith(FLOOR_PREFIXES)
        or path in FLOOR_FILES
        or name == "CODEOWNERS"
        or path.startswith("e2e/playwright.config.")
    )


def added_lines(patch: str) -> str:
    return "\n".join(
        line[1:]
        for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def dotted(data, key: str):
    for part in key.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)
    return data


def go_directives(text: str) -> set:
    """Every require and replace entry of a go.mod, one string per entry."""
    out, block = set(), None
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if block:
            if line == ")":
                block = None
            elif line:
                out.add(f"{block} {line}")
            continue
        match = GO_DIRECTIVE.match(line)
        if match and match.group(2):
            block = match.group(1)
        elif match and match.group(3):
            out.add(f"{match.group(1)} {match.group(3)}")
    return out


def manifest_changes(path: str, old: str, new: str) -> list:
    """The dependency tables that differ between two versions of a manifest
    ("" is a missing file). Raise ValueError when a version does not parse."""
    name = path.rsplit("/", 1)[-1]
    tables: tuple[str, ...]
    if name == "go.mod":
        return ["require/replace"] if go_directives(old) != go_directives(new) else []
    if name == "package.json":
        tables = PACKAGE_TABLES

        def load(text):
            return json.loads(text) if text.strip() else {}

    else:
        tables, load = PYPROJECT_TABLES, tomllib.loads
    try:
        before, after = load(old), load(new)
    except ValueError as err:  # JSONDecodeError and TOMLDecodeError are ValueErrors
        raise ValueError(f"does not parse: {err}") from err
    return [key for key in tables if dotted(before, key) != dotted(after, key)]


def is_lockfile(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in LOCKFILES or bool(REQUIREMENTS.match(name))


def is_migration(path: str) -> bool:
    return bool(TRAJECTDB_MIGRATION.match(path) or DJANGO_MIGRATION.search(path))


def risk_scan(files: list, read) -> list:
    """Hits of the deterministic scan over pulls/{n}/files items. Every rule
    reads both names of a rename or copy.

    `read(path, side)` returns a file's text on side "base" (the merge base)
    or "head", or None when the file cannot be read. A file the scan cannot
    read is a hit, and so is a deleted, renamed or moved-out migration.
    """
    hits = []
    if len(files) >= FILES_CAP:
        hits.append(f"{len(files)} files, the most the listing returns")
    for item in files:
        path, status = item.get("filename") or "", item.get("status")
        old = item.get("previous_filename") or path
        names = sorted({path, old})
        floor = [n for n in names if floor_path(n)]
        if floor:
            hits.append(f"{path} needs a person: {', '.join(floor)} is approval, review, CI or queue policy")
            continue
        if any(is_lockfile(n) for n in names):
            hits.append(f"{path} changes a lockfile")
            continue
        if any(is_migration(n) for n in names):
            if status == "removed":
                hits.append(f"{path} is deleted")
                continue
            if old != path:
                hits.append(f"{path} is renamed from {old}")
                if not is_migration(path):
                    continue
            # A changed migration may keep its RunPython line untouched, and the
            # listing leaves out the patch of a large diff: both scan the whole file.
            patch = item.get("patch") if status == "added" else None
            text = added_lines(patch) if patch else read(path, "head")
            if text is None:
                hits.append(f"{path} could not be read")
                continue
            if TRAJECTDB_MIGRATION.match(path):
                found = {
                    (m.group(1) or f"ALTER TABLE ... {m.group(2)}").upper()
                    for m in TRAJECTDB_RISK.finditer(SQL_COMMENT.sub("", text))
                }
            else:
                found = set(DJANGO_RISK.findall(text))
            if found:
                hits.append(f"{path} adds {', '.join(sorted(found))}")
        elif any(n.rsplit("/", 1)[-1] in MANIFESTS for n in names):
            if path.rsplit("/", 1)[-1] != old.rsplit("/", 1)[-1]:
                hits.append(f"{path} is renamed from {old}")
                continue
            before = "" if status == "added" else read(old, "base")
            after = "" if status == "removed" else read(path, "head")
            if before is None or after is None:
                hits.append(f"{path} could not be read")
                continue
            try:
                tables = manifest_changes(path, before, after)
            except ValueError as err:
                hits.append(f"{path} {err}")
                continue
            if tables:
                hits.append(f"{path} changes {', '.join(tables)}")
    return hits


def labels_of(pr: dict) -> set:
    return {label.get("name") for label in pr.get("labels") or []}


def is_backmerge(pr: dict) -> bool:
    """True for a release back-merge: authored by the release bot (a Bot with
    RELEASE_BOT_LOGIN), from a backmerge branch of this repository, into dev.
    Only the author identifies it: a writer can name any branch, and the
    branch name alone never selects this path."""
    user = pr.get("user") or {}
    head, base = pr.get("head") or {}, pr.get("base") or {}
    head_repo = (head.get("repo") or {}).get("full_name")
    return bool(
        user.get("login") == RELEASE_BOT_LOGIN
        and user.get("type") == "Bot"
        and BACKMERGE_HEAD.fullmatch(head.get("ref") or "")
        and head_repo
        and head_repo == (base.get("repo") or {}).get("full_name")
        and base.get("ref") == BASE
    )


def dotless(tag: str) -> Optional[str]:
    """A release tag's digits joined without the "v" ("v1.67.0" is "1670"), or
    None when the tag is not a release tag."""
    match = RELEASE_TAG.fullmatch(tag or "")
    return "".join(match.groups()) if match else None


def backmerge_tags(pr: dict, facts: Optional[dict]) -> list:
    """The release-bot tags whose dotless form is the branch's digits. The
    branch carries no dots, so v1.67.0, v16.7.0 and v1.6.70 all match 1670."""
    match = BACKMERGE_HEAD.fullmatch((pr.get("head") or {}).get("ref") or "")
    if not match or not facts:
        return []
    return [t for t in facts.get("tags") or [] if dotless(t.get("tag")) == match.group(1)]


def tree_entry(tree: dict, path: str):
    """A path's (mode, sha) in a tree map, None when the path is absent. An
    absent path is an entry like any other: two trees agree on a path they
    both lack."""
    value = tree.get(path)
    return tuple(value) if value is not None else None


def tree_diff(left: dict, right: dict) -> set:
    """The paths whose entry differs between two tree maps, in either direction
    (added, removed, changed content or changed mode)."""
    return {path for path in left.keys() | right.keys() if tree_entry(left, path) != tree_entry(right, path)}


def path_list(paths) -> str:
    """The paths sorted and joined, capped so one reason stays readable."""
    names = sorted(paths)
    text = ", ".join(names[:LIST_CAP])
    return text + (f" and {len(names) - LIST_CAP} more" if len(names) > LIST_CAP else "")


def tree_problems(trees: dict) -> list:
    """The content checks of a back-merge over its five tree maps (see
    backmerge_problems for the rule). B is the merge base, P1 and P2 the
    parents, H the head and D dev's tip now. S is what main changed (B against
    P2) and T what the merge brings into dev (P1 against H)."""
    base, parent1, parent2, head, dev = (trees[name] for name in TREE_NAMES)
    main_side, dev_side = tree_diff(base, parent2), tree_diff(parent1, head)
    problems = []
    # The decision can be made on an older dev commit than the one the merge
    # lands on. If dev has since changed one of main's paths, or the
    # changelog, the merge would combine both changes with no person looking,
    # so those entries must still be what parent 1 has. This holds at decision
    # time; a batch train rollup that also carries another approved change to
    # one of main's paths is combined by the train itself, so keeping such a
    # back-merge apart from those members is the train's job.
    moved = {p for p in main_side | {CHANGELOG} if tree_entry(dev, p) != tree_entry(parent1, p)}
    if moved:
        problems.append(f"dev moved: changed on dev after parent 1, a person merges {path_list(moved)}")
    extra = dev_side - main_side
    if extra:
        problems.append(f"paths: changed between parent 1 and the head but not on main: {path_list(extra)}")
    if CHANGELOG in dev_side:
        problems.append("CHANGELOG.md: changes between parent 1 and the head; it keeps dev's side")
    dropped = {p for p in main_side - {CHANGELOG} if tree_entry(head, p) != tree_entry(parent2, p)}
    if dropped:
        problems.append(f"main's changes: the head differs from parent 2 at {path_list(dropped)}")
    both = {p for p in main_side if tree_entry(parent1, p) != tree_entry(base, p)}
    if both:
        problems.append(f"both sides: changed on main and on dev, a person merges {path_list(both)}")
    return problems


def backmerge_problems(pr: dict, facts: Optional[dict]) -> list:
    """One reason per failed check of a release back-merge, empty when all
    pass. The merge must be dev (parent 1) plus the release tag (parent 2) and
    nothing else. The head branch can be pushed to after the release bot opens
    it, and the decision runs again on each push, so every check reads the
    head commit's own parents and whole trees, never the branch's name or the
    pull request's file list.

    The content rule, over the trees of B (the merge base of the parents), P1
    (parent 1), P2 (parent 2, the tag's commit), H (the head) and D (dev's tip
    now, which can be ahead of P1). An entry is a path's (mode, sha), and an
    absent path is an entry too. S is the set of
    paths whose entry differs between B and P2 (what main changed); T is the
    set that differs between P1 and H (what the merge brings into dev).
    - T is inside S: the merge changes nothing on dev that main did not.
    - CHANGELOG.md is not in T: it keeps dev's side.
    - For every path in S but CHANGELOG.md, H's entry is P2's: main's changes
      are taken whole and none is dropped.
    - For every path in S, P1's entry is B's: a path changed on both sides
      goes to a person.
    - For every path in S and for CHANGELOG.md, D's entry is P1's: dev has
      not changed them since parent 1, or a person merges.

    `facts` is backmerge_facts()'s dict, or None when it could not be read. A
    missing key is a problem of its own, never a pass:
    - parents: the head commit's parent shas, in order.
    - tags: [{"tag", "commit"}] for the release tags with a GitHub Release by
      the release bot whose dotless form is the branch's digits ("commit" is
      the peeled commit sha, None when the tag does not point at a commit).
    - parent1_on_dev: True when parent 1 is dev's tip or one of its ancestors.
    - tag_on_main: True when there is exactly one tag and its commit is
      main's tip or one of its ancestors.
    - train_json: {tag: text} of release/train.json at each of those tags'
      commits, None for a missing file. Its "release" must be the tag itself,
      with the "v".
    - trees: {"base", "parent1", "parent2", "head", "dev"}, each
      {path: [mode, sha]} for every entry that is not a tree (files, symlinks,
      submodules), or None when that tree could not be read. "dev" is dev's
      tip when the facts were read.
    - trees_truncated: True when any tree listing was cut short.
    """
    if facts is None:
        return ["back-merge facts could not be read"]
    match = BACKMERGE_HEAD.fullmatch((pr.get("head") or {}).get("ref") or "")
    if not match:
        return ["the head branch is not a back-merge branch"]
    problems = []
    for key in ("parents", "tags", "parent1_on_dev", "tag_on_main", "train_json", "trees", "trees_truncated"):
        if key not in facts:
            problems.append(f"facts: {key} was not read")
    parents = facts.get("parents") or []
    if len(parents) != 2:
        problems.append(f"parents: the head commit has {len(parents)} parents, not exactly 2")
    tags = backmerge_tags(pr, facts)
    tag = tags[0] if len(tags) == 1 else None
    if not tag:
        named = ", ".join(sorted(str(t.get("tag")) for t in tags))
        problems.append(
            f"tag: {len(tags)} release-bot tags match {match.group(1)}, not exactly 1"
            + (f" ({named})" if tags else "")
        )
    if tag and tag.get("commit") is None:
        problems.append(f"tag: {tag['tag']} does not point at a commit")
    elif tag and len(parents) == 2 and parents[1] != tag.get("commit"):
        problems.append(f"parent 2: {parents[1]} is not the commit of {tag['tag']} ({tag.get('commit')})")
    if "parent1_on_dev" in facts and facts["parent1_on_dev"] is not True:
        problems.append(f"parent 1: {parents[0] if parents else 'none'} is not on {BASE}")
    if tag and tag.get("commit") is not None and "tag_on_main" in facts and facts["tag_on_main"] is not True:
        problems.append(f"tag: {tag['tag']} ({tag['commit']}) is not on {MAIN}")
    if tag:
        # train.json names the release by the tag itself, with its "v". The
        # check reads the tag's own commit, not dev.
        version = tag["tag"]
        text = (facts.get("train_json") or {}).get(tag["tag"])
        try:
            data = json.loads(text) if text is not None else None
        except ValueError:
            data = None
            problems.append(f"train.json: {TRAIN_JSON} at {tag['tag']} does not parse as JSON")
        else:
            if text is None:
                problems.append(f"train.json: {TRAIN_JSON} is missing at {tag['tag']}")
            elif not isinstance(data, dict):
                problems.append(f"train.json: {TRAIN_JSON} at {tag['tag']} is not a JSON object")
            elif data.get("release") != version:
                problems.append(
                    f"train.json: release is {data.get('release')!r} at {tag['tag']}, not {version!r}"
                )
    if "trees" in facts:
        trees = facts["trees"] if isinstance(facts["trees"], dict) else {}
        if facts.get("trees_truncated"):
            problems.append("trees: a tree listing is truncated, so the changed paths may be incomplete")
        unread = [name for name in TREE_NAMES if not isinstance(trees.get(name), dict)]
        if unread:
            problems.append(f"trees: could not read the tree of {', '.join(unread)}")
        elif not facts.get("trees_truncated"):
            problems += tree_problems(trees)
    return problems


def decide(
    pr: dict,
    reviews: list,
    events: list,
    edits: dict,
    permissions: dict,
    assigner: str,
    tight: bool = False,
    scan: Sequence[str] = (),
    trusted: frozenset = frozenset(),
    backmerge: Optional[dict] = None,
) -> dict:
    """Return {"action": "skip"|"wait"|"needs-human"|"train"|"approve", "reasons": [...], "head": sha,
    "withdraw": [review ids]}. `withdraw` is what act() dismisses: empty on
    approve and skip, else withdrawable()'s ids.

    A release back-merge (is_backmerge) never reaches the reviewer gate: after
    the open, fork, rollup, draft, base and label checks it is decided by
    backmerge_problems() on `backmerge` (backmerge_facts()'s dict, None when
    unread) and the scan alone. Any problem is needs-human (high); else tight
    mode makes it train (medium), else it approves (low) with its own "body".

    `events` are the issue events (review requests); `assigner` is the bot
    login whose requests assign the reviewer. `edits` maps a review id
    to its body's editors (see edited_by_others). `permissions` maps a
    lower-case login to its repository permission (admin, write, read or
    none). `tight` (APPROVAL_MODE_TIGHT is "1") makes the lowest tier medium.
    `scan` is risk_scan()'s hits on the pull request's files. `trusted` is
    trusted_logins() of AUTO_APPROVE_LOGINS.

    The tier has three votes, and one high vote makes it high: the reviewer's
    `tier`, the verdict's `tier_check` (a separate judgement of the diff
    alone; a missing one counts as high) and the scan. A decision on a
    passing review also returns the three votes.
    """
    head = (pr.get("head") or {}).get("sha") or ""
    author = (pr.get("user") or {}).get("login") or ""
    live = withdrawable(reviews, assigner, edits, author_qualifies(pr, permissions, trusted))

    def out(action, *reasons):
        withdraw = [] if action in ("approve", "skip") else live
        return {"action": action, "reasons": list(reasons), "head": head, "withdraw": withdraw}

    if pr.get("state") != "open":
        return out("skip", "not open")
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    if head_repo != ((pr.get("base") or {}).get("repo") or {}).get("full_name"):
        return out("skip", "from a fork")
    user = pr.get("user") or {}
    if user.get("type") == "Bot" and user.get("login") == TRAIN_LOGIN:
        return out("skip", "a batch train rollup: the train judges it")
    if pr.get("draft"):
        return out("wait", "draft")
    if (pr.get("base") or {}).get("ref") != BASE:
        return out("wait", f"base is not {BASE}")
    for label in (STOP_LABEL, HOLD_LABEL):
        if label in labels_of(pr):
            return out("wait", f"has {label}: a person decides")

    if is_backmerge(pr):
        # The scan stays on: a back-merge that touches policy files still
        # needs a person, whatever the tag holds.
        problems = backmerge_problems(pr, backmerge)
        if scan:
            problems.append("scan: " + "; ".join(scan))
        if problems:
            return {**out("needs-human", *problems), "tier": "high"}
        tag = backmerge_tags(pr, backmerge)[0]["tag"]
        checked = f"release back-merge checked mechanically against {tag}"
        if tight:
            return {
                **out(
                    "train",
                    checked,
                    "APPROVAL_MODE_TIGHT is 1: the lowest tier is medium",
                    "medium: the train waits for an approval on the head by a person with write access",
                ),
                "tier": "medium",
            }
        return {**out("approve", checked), "tier": "low", "body": BACKMERGE_APPROVAL_BODY}

    reviewer = assigned_login(events, assigner)
    if not reviewer:
        return out("wait", f"no reviewer requested by {assigner}")
    if lower(reviewer) == lower(author):
        return out("wait", f"the assigned reviewer {reviewer} is the author")
    if permissions.get(lower(reviewer)) not in WRITE:
        return out("wait", f"the assigned reviewer {reviewer} has no write access")
    own = [r for r in reviews if lower(name_of(r)) == lower(reviewer) and REVIEW_MARKER in (r.get("body") or "")]
    if not own:
        return out("wait", f"no devflow review by {reviewer}")
    review = max(own, key=lambda r: r.get("submitted_at") or "")
    if review.get("state") == "DISMISSED":
        return out("wait", f"the latest devflow review by {reviewer} is dismissed")
    if edited_by_others(review, edits):
        return out("wait", f"review {review.get('id')} was edited by someone other than {reviewer}")
    if review.get("commit_id") != head:
        return out(
            "wait",
            f"the latest devflow review by {reviewer} is on {review.get('commit_id')}, not the head",
        )
    try:
        verdict = parse_review(review.get("body") or "")
    except NoVerdict as err:
        # A missing verdict is high (parsing v2.1): never approve, ask a person.
        return {
            **out("needs-human", f"review {review.get('id')} carries no verdict ({err}), so it counts as high"),
            "tier": "high",
        }
    except ValueError as err:  # json.JSONDecodeError is a ValueError
        return out("wait", f"review {review.get('id')} is malformed: {err}")
    if verdict.get("head") != head:
        return out("wait", "the verdict JSON names another head")
    if verdict.get("verdict") != "pass":
        return out("wait", f"verdict is {verdict.get('verdict')!r}")

    # A passing review on the head. From here the tier decides (tier contract v2).
    reasons = []
    check = verdict.get("tier_check")
    check = check if isinstance(check, dict) else {}
    diff_only = check.get("input") == "diff-only"
    votes = {
        "reviewer": verdict.get("tier"),
        "tier_check": check.get("tier") if diff_only else None,
        "scan": "high" if scan else "low",
    }
    if votes["reviewer"] != "low":
        reasons.append(
            f"tier is {verdict.get('tier')!r}: {verdict.get('tier_reason') or 'no reason given'}"
        )
    if not check:
        reasons.append("tier_check is missing, so it counts as high")
    elif not diff_only:
        reasons.append(f"tier_check input is {check.get('input')!r}, not 'diff-only', so it counts as high")
    elif votes["tier_check"] != "low":
        reasons.append(
            f"tier_check tier is {votes['tier_check']!r} (engine {check.get('engine') or 'unknown'})"
        )
    if scan:
        reasons.append("scan: " + "; ".join(scan))
    tier = max_tier(*votes.values())
    if permissions.get(lower(author)) not in WRITE:
        reasons.append(f"the author {author} has no write access, so it counts as high")
        tier = "high"
    # A low review that still asks for a person, and tight mode, raise low to
    # medium: a person approves, and tightness never adds needs-human.
    if verdict.get("needs_person") is not False:
        reasons.append("the review asks for a person (needs_person is not false)")
        tier = max_tier(tier, "medium")
    if tight:
        reasons.append("APPROVAL_MODE_TIGHT is 1: the lowest tier is medium")
        tier = max_tier(tier, "medium")

    def result(action, *why):
        return {**out(action, *why), "tier": tier, "votes": votes}

    if tier == "high":
        return result("needs-human", *reasons)
    if tier == "medium":
        return result("train", *reasons, "medium: the train waits for an approval on the head by a person with write access")
    return result("approve", f"passing low-tier review by {reviewer} on the head")


def write_blockers(pr: dict, head: str) -> list:
    """Why an approval or a new label must not be written now, read live."""
    labels = labels_of(pr)
    why = []
    if pr.get("state") != "open":
        why.append("not open")
    if pr.get("draft"):
        why.append("draft")
    if (pr.get("base") or {}).get("ref") != BASE:
        why.append(f"base is not {BASE}")
    if (pr.get("head") or {}).get("sha") != head:
        why.append(f"head moved to {(pr.get('head') or {}).get('sha')}")
    why += [f"has {label}" for label in (STOP_LABEL, HOLD_LABEL) if label in labels]
    return why


def gh(*args: str, stdin: Optional[str] = None) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True, input=stdin
    ).stdout


def gh_list(path: str) -> list:
    """Every item of a paginated list endpoint."""
    out = gh("api", "--paginate", path, "--jq", ".[]")
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def graphql(query: str, **variables) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is not None:
            args += ["-F" if isinstance(value, int) else "-f", f"{key}={value}"]
    return json.loads(gh(*args))["data"]


def review_edits(repo: str, number: int) -> dict:
    """{review id: [editor logins]}, None for a review with more edits than read."""
    owner, name = repo.split("/", 1)
    nodes = graphql(EDITS_QUERY, owner=owner, name=name, number=number)["repository"]["pullRequest"]["reviews"]["nodes"]
    out = {}
    for node in nodes:
        edits = node.get("userContentEdits") or {}
        logins = [(e.get("editor") or {}).get("login") or "" for e in edits.get("nodes") or []]
        out[node.get("databaseId")] = logins if edits.get("totalCount", 0) <= len(logins) else None
    return out


def permission(repo: str, login: str) -> str:
    try:
        return gh(
            "api",
            f"repos/{repo}/collaborators/{login}/permission",
            "--jq",
            ".permission",
        ).strip()
    except subprocess.CalledProcessError as err:
        # A public repo answers "read" for any real user; 404 means no such user.
        # Any other failure exits, so a transient error never adds needs-human.
        if "HTTP 404" in (err.stderr or ""):
            return "none"
        raise


def read_file(repo: str, path: str, ref: str):
    """A file's text at a commit; None when it is absent there (404)."""
    try:
        return gh(
            "api",
            "-H",
            "Accept: application/vnd.github.raw",
            f"repos/{repo}/contents/{urllib.parse.quote(path)}?ref={ref}",
        )
    except subprocess.CalledProcessError as err:
        if "HTTP 404" in (err.stderr or ""):
            return None
        raise


def scan_pr(repo: str, number: int, pr: dict) -> list:
    """risk_scan() on the pull request's files, read live. The base side is the
    merge base, which is what the files listing compares against."""
    files = gh_list(f"repos/{repo}/pulls/{number}/files?per_page=100")
    head, merge_base, unread = pr["head"]["sha"], {}, []

    def read(path, side):
        if side == "head":
            return read_file(repo, path, head)
        if "sha" not in merge_base:
            sha = gh(
                "api",
                f"repos/{repo}/compare/{pr['base']['sha']}...{head}",
                "--jq",
                ".merge_base_commit.sha",
            ).strip()
            # Only a full commit sha names the merge base: anything else, such
            # as "null", could name a branch, so the base side is not read.
            merge_base["sha"] = sha if SHA.fullmatch(sha) else None
            if merge_base["sha"] is None:
                unread.append("the merge base could not be read, so the scan could not compare against it")
        if merge_base["sha"] is None:
            return None
        return read_file(repo, path, merge_base["sha"])

    hits = risk_scan(files, read)
    return hits + unread


def tag_commit(repo: str, tag: str) -> Optional[str]:
    """The commit a tag points at: the ref's object, peeled through annotated
    tag objects. None when it ends at anything but a commit."""
    obj = json.loads(gh("api", f"repos/{repo}/git/ref/tags/{urllib.parse.quote(tag)}"))["object"]
    for _ in range(5):  # a tag of a tag is legal; a long chain is not a release
        if obj["type"] != "tag":
            break
        obj = json.loads(gh("api", f"repos/{repo}/git/tags/{obj['sha']}"))["object"]
    return obj["sha"] if obj["type"] == "commit" else None


def branch_commit(repo: str, branch: str) -> str:
    """The commit sha a branch points at now. Every compare names shas, never
    a branch, so a branch that moves during a run cannot change what a
    compare answers."""
    obj = json.loads(gh("api", f"repos/{repo}/git/ref/heads/{urllib.parse.quote(branch)}"))["object"]
    if obj.get("type") != "commit" or not obj.get("sha"):
        raise ValueError(f"{branch} does not point at a commit")
    return obj["sha"]


def compare_status(repo: str, base: str, head: str) -> str:
    """The compare status of two commit shas: "identical" or "ahead" when
    `base` is `head` or one of its ancestors."""
    return gh("api", f"repos/{repo}/compare/{base}...{head}", "--jq", ".status").strip()


def read_tree(repo: str, sha: Optional[str]):
    """(tree map, truncated) of a commit's whole tree: {path: [mode, sha]} for
    every entry that is not a tree, so files, symlinks and submodules all
    count. The map is None when the tree is unreadable (no sha, a 404, an
    answer without a listing) or cut short, and `truncated` says which. Only a
    full lowercase hex sha is requested: a name or a short value could resolve
    to a different commit than the one meant, so it reads as unreadable."""
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        return None, False
    try:
        data = json.loads(gh("api", f"repos/{repo}/git/trees/{sha}?recursive=1"))
    except subprocess.CalledProcessError as err:
        if "HTTP 404" in (err.stderr or ""):
            return None, False
        raise
    if not isinstance(data, dict) or not isinstance(data.get("tree"), list):
        return None, False
    if data.get("truncated") is not False:  # a missing flag is not an all-clear
        return None, True
    return {e["path"]: [e["mode"], e["sha"]] for e in data["tree"] if e.get("type") != "tree"}, False


def backmerge_facts(repo: str, pr: dict) -> dict:
    """The facts backmerge_problems() checks (its docstring has the shape),
    read live through the API. A gh failure raises: a fact that cannot be read
    is never a pass. Only the tags whose dotless form is the branch's digits
    are resolved: no other tag can change the answer.

    A draft release has no tag yet, so it is skipped. Branches are resolved to
    commit shas first, and every compare is sha...sha. The five trees come
    from the git trees API, which lists a whole tree or says it did not
    (truncated); no file content is read except release/train.json. A branch
    tip or merge base that is not a full lowercase hex sha is unread: the
    compare it would feed reads false and its tree reads None."""
    head = pr["head"]["sha"]
    digits = BACKMERGE_HEAD.fullmatch(pr["head"]["ref"]).group(1)
    dev, main = branch_commit(repo, BASE), branch_commit(repo, MAIN)
    dev = dev if isinstance(dev, str) and SHA.fullmatch(dev) else None
    main = main if isinstance(main, str) and SHA.fullmatch(main) else None
    commit = json.loads(gh("api", f"repos/{repo}/commits/{head}"))
    parents = [p["sha"] for p in commit.get("parents") or []]
    tags = []
    for release in gh_list(f"repos/{repo}/releases?per_page=100"):
        tag = release.get("tag_name") or ""
        if (
            not release.get("draft")
            and (release.get("author") or {}).get("login") == RELEASE_BOT_LOGIN
            and dotless(tag) == digits
        ):
            tags.append({"tag": tag, "commit": tag_commit(repo, tag)})
    on_dev = bool(parents) and dev is not None and compare_status(repo, parents[0], dev) in ON_BRANCH
    # Only a single candidate is placed on main: several refuse anyway.
    on_main = (
        len(tags) == 1
        and bool(tags[0]["commit"])
        and main is not None
        and compare_status(repo, tags[0]["commit"], main) in ON_BRANCH
    )
    train_json = {t["tag"]: read_file(repo, TRAIN_JSON, t["commit"]) for t in tags if t["commit"]}
    # The merge base of the parents, then the five trees. A head without two
    # parents has no base and no parent trees: they read as None. So does a
    # merge base the compare did not name as a sha (an absent one prints as
    # "null").
    shas = {name: None for name in TREE_NAMES}
    shas["head"], shas["dev"] = head, dev
    if len(parents) == 2:
        merge_base = gh("api", f"repos/{repo}/compare/{parents[0]}...{parents[1]}", "--jq", ".merge_base_commit.sha")
        merge_base = merge_base.strip()
        shas.update(base=merge_base if SHA.fullmatch(merge_base) else None, parent1=parents[0], parent2=parents[1])
    trees, truncated = {}, False
    for name in TREE_NAMES:
        trees[name], cut = read_tree(repo, shas[name])
        truncated = truncated or cut
    return {
        "parents": parents,
        "tags": tags,
        "parent1_on_dev": on_dev,
        "tag_on_main": on_main,
        "train_json": train_json,
        "trees": trees,
        "trees_truncated": truncated,
    }


def sweep_numbers(repo: str, approver: str) -> list:
    """Open pull requests the sweep re-decides: into dev with devflow:reviewed
    or devflow:train, and any with a live approval by the approver (a retarget
    away from dev starts no run here)."""
    owner, name = repo.split("/", 1)
    numbers, after = [], None
    while True:
        page = graphql(SWEEP_QUERY, owner=owner, name=name, after=after)["repository"]["pullRequests"]
        for node in page["nodes"]:
            labels = {label["name"] for label in node["labels"]["nodes"]}
            approved = any(
                login_key((r.get("author") or {}).get("login")) == login_key(approver)
                for r in node["reviews"]["nodes"]
            )
            if approved or (node["baseRefName"] == BASE and labels & {REVIEWED_LABEL, TRAIN_LABEL}):
                numbers.append(node["number"])
        if not page["pageInfo"]["hasNextPage"]:
            return numbers
        after = page["pageInfo"]["endCursor"]


def add_label(repo: str, number: int, label: str) -> None:
    gh("api", "-X", "POST", f"repos/{repo}/issues/{number}/labels", "-f", f"labels[]={label}")
    print(f"labelled {label}")


def remove_label(repo: str, number: int, label: str) -> None:
    gh("api", "-X", "DELETE", f"repos/{repo}/issues/{number}/labels/{urllib.parse.quote(label)}")
    print(f"removed {label}")


def write_summary(result: dict, number: int, observe: bool) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    with open(summary, "a") as fh:
        prefix = "observe (no action taken): " if observe else ""
        fh.write(f"#{number}: {prefix}**{result['action']}** on `{result['head'][:12]}`\n\n")
        fh.writelines(f"- {reason}\n" for reason in result["reasons"])
        if "votes" in result:
            votes = ", ".join(f"{k} {v!r}" for k, v in result["votes"].items())
            fh.write(f"\nTier: {result['tier']!r} (votes: {votes})\n")
        fh.write("\n")


def act(repo: str, number: int, pr: dict, reviews: list, result: dict, approver: str) -> None:
    """Write the decision. Withdrawing is always safe; an approval or a new
    label is written only if the pull request, read again, still allows it."""
    action, head = result["action"], result["head"]
    if action == "skip":
        return

    def blocked() -> bool:
        why = write_blockers(json.loads(gh("api", f"repos/{repo}/pulls/{number}")), head)
        if why:
            print(f"No write: {'; '.join(why)}.")
        return bool(why)

    if action != "approve":
        for review_id in result["withdraw"]:
            gh(
                "api",
                "-X",
                "PUT",
                f"repos/{repo}/pulls/{number}/reviews/{review_id}/dismissals",
                "-f",
                f"message=Withdrawn: the devflow decision on {head[:12]} is {action}.",
                "-f",
                "event=DISMISS",
            )
            print(f"dismissed review {review_id}")
    labels = labels_of(pr)
    if action in ("wait", "needs-human") and TRAIN_LABEL in labels:
        remove_label(repo, number, TRAIN_LABEL)
    if action == "needs-human" and STOP_LABEL not in labels:
        add_label(repo, number, STOP_LABEL)
    if action == "approve":
        on_head = any(
            login_key(name_of(r)) == login_key(approver) and r.get("state") == "APPROVED" and r.get("commit_id") == head
            for r in reviews
        )
        if not on_head:
            if blocked():
                return
            body = result.get("body") or (
                "Approved automatically: a passing low-tier devflow agent review on this commit. "
                "The change still lands only through the dev merge queue and its required checks."
            )
            gh(
                "api",
                "-X",
                "POST",
                f"repos/{repo}/pulls/{number}/reviews",
                "-f",
                f"commit_id={head}",
                "-f",
                "event=APPROVE",
                "-f",
                f"body={body}",
            )
            print(f"approved {head}")
    if action in ("approve", "train") and TRAIN_LABEL not in labels and not blocked():
        add_label(repo, number, TRAIN_LABEL)


def process(
    repo: str, number: int, approver: str, observe: bool, dry_run: bool, tight: bool, trusted: frozenset
) -> dict:
    pr = json.loads(gh("api", f"repos/{repo}/pulls/{number}"))
    reviews = gh_list(f"repos/{repo}/pulls/{number}/reviews?per_page=100")
    events = gh_list(f"repos/{repo}/issues/{number}/events?per_page=100")
    edits = review_edits(repo, number)
    logins = {(pr.get("user") or {}).get("login"), assigned_login(events, approver)} - {None}
    permissions = {lower(login): permission(repo, login) for login in logins}
    backmerge = backmerge_facts(repo, pr) if is_backmerge(pr) else None
    result = decide(
        pr, reviews, events, edits, permissions, approver, tight, scan_pr(repo, number, pr), trusted, backmerge=backmerge
    )
    print(json.dumps({"pr": number, **result}, indent=2))
    write_summary(result, number, observe)
    if not (observe or dry_run):
        act(repo, number, pr, reviews, result, approver)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--repo", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--pr", type=int)
    target.add_argument("--sweep", action="store_true")
    parser.add_argument("--mode", choices=MODES, default="devflow")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    # The approver App's bot login (repository variable DEVFLOW_APPROVER_BOT):
    # it approves, and its review requests are the only trusted assignment.
    approver = os.environ.get("DEVFLOW_APPROVER_BOT") or ""
    if not approver.endswith("[bot]") or approver == "[bot]":
        print("::error::DEVFLOW_APPROVER_BOT is not the approver App's bot login; nothing was decided.", file=sys.stderr)
        return 2
    observe, tight = args.mode == "observe", os.environ.get("APPROVAL_MODE_TIGHT") == "1"
    trusted = trusted_logins(os.environ.get("AUTO_APPROVE_LOGINS"))
    failed = 0
    try:
        numbers = sweep_numbers(args.repo, approver) if args.sweep else [args.pr]
    except subprocess.CalledProcessError as err:
        print(f"gh failed: {' '.join(err.cmd)}\n{err.stderr}", file=sys.stderr)
        return 2
    for number in numbers:
        try:
            process(args.repo, number, approver, observe, args.dry_run, tight, trusted)
        except subprocess.CalledProcessError as err:
            # One pull request's failure never stops the sweep; the run still fails.
            print(f"#{number}: gh failed: {' '.join(err.cmd)}\n{err.stderr}", file=sys.stderr)
            failed += 1
        except Exception as err:  # noqa: BLE001 - any failure on one pull request is that one's failure
            # A fact that could not be read or parsed is never a pass, and it
            # does not stop the pull requests after it.
            print(f"#{number}: failed: {type(err).__name__}: {err}", file=sys.stderr)
            failed += 1
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
