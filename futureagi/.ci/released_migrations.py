"""A migration a release shipped must still be in the tree.

A database updated from a release keeps every migration that release applied.
If a later tree lacks one of those files, the update refuses at its first
check: the target's migration loader finds an applied migration it does not
know. This script compares the migration file names at the newest release tag
with the checked-out tree and says which ones are gone. The cold-restore leg of
Update CI finds the same class of fault, late and at high cost.

It compares names only: not the graph, not file contents. A changed body is
check_update_safety.py's job. Do not squash released migrations either: a
squash sets `replaces`, which the updater refuses, so the failure on the step
that deletes the replaced files is on purpose.

It reads git trees only (`ls-tree`, never file contents), from a full-depth
checkout whose tags are local: no network, no write to refs/tags. It is a
single file with no import beside the standard library, because the planning
job copies it out of the base commit and runs it alone.

Usage: released_migrations.py --event NAME [--target BRANCH] [--merge-group-base SHA]
                              [--head-sha SHA] [--ref REF] [--repo DIR]

  strict mode  every name at the reference tag must be in HEAD.
  delta mode   (a pull request or a merge group into a named branch other
               than main) fail only for a name this change removes: at the tag
               AND at the base AND not in HEAD. A name the base already lacks
               is a warning. A pull request or group that names no branch, or
               main, is strict. The base is the first parent of the test merge
               commit (never the event's base sha, which can predate it) or,
               for a merge group, the commit the caller computed: the merge
               base of the group with the landed branch, never the group's own
               base sha, which can be an earlier entry's unlanded head.

The reference tag is the newest exact release tag vX.Y.Z (previews such as
v1.33.1-pr2483.11b8626a0 are not releases). When HEAD is itself a release, the
reference is the newest release strictly below it, never the release itself.
A run on a tag ref vX.Y.Z-rc.N or vX.Y.Z-beta.N (--ref refs/tags/...) is held
only to the releases strictly below vX.Y.Z: a prerelease of an older line,
cut after a newer release, never had what that release added.

Exit 0 passes, 1 fails with the names, 2 gives no verdict (tags, history or
the base cannot be read): that is never a pass.
"""

import argparse
import os
import posixpath
import re
import subprocess
import sys

ROOT = "futureagi"
# The same folders migration_leaves.py skips; test_released_migrations.py pins
# the two copies to the same answer on a fixture.
SKIP_DIRS = {"node_modules", "site-packages", "__pycache__"}
TAG = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
TAG_REF = re.compile(
    r"refs/tags/v([0-9]+)\.([0-9]+)\.([0-9]+)(?:-(?:beta|rc)\.[0-9]+)?"
)
SHA = re.compile(r"[0-9a-f]{40}")
GIT_TIMEOUT_SECONDS = 60


class NoVerdict(Exception):
    """The tags, history or base cannot be read: not a pass."""


def run_git(repo, *args):
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise NoVerdict(f"git {args[0]} could not run: {exc}") from exc
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise NoVerdict(
            f"git {args[0]} failed: {detail[0] if detail else done.returncode}"
        )
    return done.stdout


def commit_of(repo, rev):
    """The commit a revision names, or NoVerdict."""
    return (
        run_git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
        .decode()
        .strip()
    )


def migration_names(repo, rev):
    """Every migration file at a revision: the direct .py children of a
    `migrations` folder that holds __init__.py, whose name does not start with
    `_` or `~` (Django's rule, as migration_leaves.py reads it). Trees only."""
    raw = run_git(repo, "ls-tree", "-z", "-r", "--name-only", rev, "--", ROOT)
    paths = [p.decode("utf-8", "surrogateescape") for p in raw.split(b"\0") if p]
    packages = {
        posixpath.dirname(p)
        for p in paths
        if posixpath.basename(p) == "__init__.py"
        and posixpath.basename(posixpath.dirname(p)) == "migrations"
    }
    names = set()
    for path in paths:
        folder, name = posixpath.split(path)
        if folder not in packages or not name.endswith(".py"):
            continue
        if name.startswith(("_", "~")):
            continue
        parts = folder.split("/")
        if any(part.startswith(".") or part in SKIP_DIRS for part in parts):
            continue
        names.add(path)
    return names


def release_tags(repo):
    """Exact release tags as (version tuple, name, commit), oldest first: one
    git call, each tag read to the commit it names."""
    raw = run_git(
        repo,
        "for-each-ref",
        "--format=%(refname:strip=2)%00%(objecttype)%00%(objectname)"
        "%00%(*objecttype)%00%(*objectname)",
        "refs/tags",
    )
    found = []
    for line in raw.decode("utf-8", "replace").splitlines():
        tag, kind, name, peeled_kind, peeled = (line.split("\0") + [""] * 5)[:5]
        match = TAG.fullmatch(tag)
        if not match:
            continue
        if kind == "commit":
            commit = name
        elif kind == "tag" and peeled_kind == "commit":
            commit = peeled
        else:
            continue
        found.append((tuple(int(n) for n in match.groups()), tag, commit))
    return sorted(found)


def reference_tag(repo, head, ref=""):
    """The tag to compare with, as (name, commit). Not a tag at HEAD; if HEAD
    is a release, or the run is for a release or prerelease tag, strictly below
    it."""
    tags = release_tags(repo)
    if not tags:
        raise NoVerdict(
            "no release tag (vX.Y.Z) in this checkout: fetch the tags and full history"
        )
    at_head = [t for t in tags if t[2] == head]
    others = [t for t in tags if t[2] != head]
    ceilings = [max(t[0] for t in at_head)] if at_head else []
    on_tag = TAG_REF.fullmatch(ref or "")
    if on_tag:
        ceilings.append(tuple(int(n) for n in on_tag.groups()))
    if ceilings:
        others = [t for t in others if t[0] < min(ceilings)]
    if not others:
        raise NoVerdict(
            "no earlier release tag to compare this release with"
            if ceilings
            else "no release tag (vX.Y.Z) in this checkout: fetch the tags and full history"
        )
    return others[-1][1], others[-1][2]


def first_parent_base(repo, head, head_sha):
    """The base of a pull request: the first parent of its test merge commit,
    which must have exactly two parents, the second the pull request's head."""
    # rev-list prints the commit, then its parents.
    parents = (
        run_git(repo, "rev-list", "--parents", "-n", "1", head).decode().split()[1:]
    )
    if len(parents) != 2:
        raise NoVerdict(
            f"HEAD has {len(parents)} parent(s), not the two of a pull request's "
            "test merge: the base cannot be read"
        )
    if head_sha and parents[1] != head_sha:
        raise NoVerdict(
            "HEAD's second parent is not the pull request's head: not its test merge"
        )
    return commit_of(repo, parents[0])


def group_base(repo, head, base):
    """The base of a merge group: its base sha, an ancestor of HEAD."""
    if not base or not SHA.fullmatch(base) or set(base) == {"0"}:
        raise NoVerdict("the merge group's base sha is missing or not a commit id")
    commit = commit_of(repo, base)
    try:
        ancestor = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, head],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise NoVerdict(f"git merge-base could not run: {exc}") from exc
    if ancestor.returncode != 0:
        raise NoVerdict("the merge group's base is not an ancestor of its head")
    return commit


def explain(missing, tag, event, delta):
    lines = [
        f"{len(missing)} released migration file(s) from {tag} "
        + ("are removed by this change:" if delta else "are not in this tree:")
    ]
    lines += [f"  {name}" for name in sorted(missing)]
    lines += [
        "A database updated from that release has already applied them, and the update "
        "refuses a tree that no longer has them.",
        "Put the file back under its own name. Never rename, delete or squash a released "
        "migration: a squash sets `replaces`, which the updater refuses "
        "(scripts/update_rehearsal_shipping.py, scripts/check_update_safety.py).",
    ]
    if not delta:
        lines.append(
            "If a release shipped a migration that never reached this branch, merge the "
            "release back into it."
        )
    if event == "push":
        lines.append(
            "This failure stops the whole run: every job that needs the planning job is "
            "skipped, so tests on this push are skipped until the release is merged back. "
            "Skipped shards are not a healthy run."
        )
    return lines


def check(repo, event, target, merge_group_base, head_sha, ref=""):
    """(exit code, lines, headline): the headline is the one line that names a
    failure, for the error annotation."""
    head = commit_of(repo, "HEAD")
    tag, tag_commit = reference_tag(repo, head, ref)
    delta = (
        event in ("pull_request", "merge_group") and bool(target) and target != "main"
    )
    # In delta mode the base is read first, even when nothing is missing: a
    # checkout whose base cannot be read is not a pass, whatever it holds.
    base = None
    if delta:
        if event == "merge_group":
            base = group_base(repo, head, merge_group_base)
        else:
            base = first_parent_base(repo, head, head_sha)
    at_tag = migration_names(repo, tag_commit)
    if not at_tag:
        raise NoVerdict(f"{tag} holds no migration file: the tag tree cannot be read")
    now = migration_names(repo, head)
    gone = at_tag - now
    out = [
        f"Compared with {tag} ({'delta' if delta else 'strict'} mode, event {event})."
    ]
    if not gone:
        out.append(f"All {len(at_tag)} migration names at {tag} are in this tree.")
        return 0, out, ""
    if not delta:
        lines = explain(gone, tag, event, False)
        return 1, out + lines, lines[0]
    at_base = migration_names(repo, base)
    removed = gone & at_base
    already = gone - at_base
    if already:
        out.append(
            f"warning: {len(already)} released name(s) from {tag} were already missing "
            "at the base, so this change does not remove them:"
        )
        out += [f"  {name}" for name in sorted(already)]
    if removed:
        lines = explain(removed, tag, event, True)
        return 1, out + lines, lines[0]
    out.append("This change removes no released migration.")
    return 0, out, ""


def say(text):
    sys.stdout.write(text + "\n")


def main(argv):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--event")
    parser.add_argument("--target", default="")
    parser.add_argument("--merge-group-base", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--ref", default="")
    parser.add_argument("--repo", default=".")
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        # Workflows pass the options of the checked-out copy to the base
        # commit's copy of this file: ignore what an older copy does not know.
        say(f"warning: ignoring unknown option(s): {' '.join(unknown)}")
    if not args.event:
        say("error: --event is required; no verdict")
        return 2
    try:
        code, lines, headline = check(
            args.repo,
            args.event,
            args.target,
            args.merge_group_base,
            args.head_sha,
            args.ref,
        )
    except NoVerdict as exc:
        say(f"error: released migrations: no verdict: {exc}")
        return 2
    say("\n".join(lines))
    if code and os.environ.get("GITHUB_ACTIONS") == "true":
        say(f"::error title=Released migrations::{headline or lines[0]}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
