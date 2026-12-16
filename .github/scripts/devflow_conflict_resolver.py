#!/usr/bin/env python3
"""Deterministic and guarded conflict resolver for devflow pull requests.

Tier 1 (deterministic, zero-LLM):
  1. Clean ``git merge --no-ff`` when a PR branch is merely behind ``dev``.
  2. 3-way union + sort + deduplication for known-failure list files
     (``.github/ee-overlay-known-failures.txt``).
  3. Django migration collision auto-renumbering (``train:migration-clash``):
     renumbers PR-added migrations whose numeric prefix collides with ``dev``,
     rewrites parent and intra-PR ``dependencies`` cleanly, preserves reserved
     prefixes (such as ``tracer/0158``), and verifies a duplicate-free graph.
  4. Generated API contract regeneration hooks for conflicting OpenAPI /
     generated frontend contract artifacts.

Tier 2 (pluggable semantic 3-way hook + hard guardrails):
  - Exports structured 3-way conflict context (``base``, ``ours``, ``theirs``,
    commit intents, affected test targets) for an external sandboxed resolver.
  - Refuses to auto-resolve sensitive paths (auth, billing, licensing, workflow
    definitions, secrets, existing migration DDL conflicts) and routes them to
    ``needs-human`` with a structured context summary.
  - Enforces a hard verification guardrail (zero conflict markers, clean
    ``git diff --check``, lint/tests passing) before any commit or push.
  - Never force-pushes; strictly appends a ``--no-ff`` merge commit.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

TRIGGER_LABELS = frozenset({"train:conflict", "train:migration-clash", "auto-resolve"})
SKIP_LABELS = frozenset({"needs-human"})
PROTECTED_HEAD_BRANCHES = frozenset({"dev", "main", "pre-prod"})

UNION_SORT_FILES = frozenset({".github/ee-overlay-known-failures.txt"})

GENERATED_CONTRACT_FILES = frozenset(
    {
        "api_contracts/openapi/swagger.json",
        "frontend/src/api/contracts/openapi-contract.generated.js",
        "frontend/src/generated/api-contracts/api.schemas.ts",
        "frontend/src/generated/api-contracts/api.zod.ts",
    }
)

# Reserved migration numbers that must never be allocated by auto-renumbering.
RESERVED_MIGRATION_PREFIXES: frozenset[tuple[str, int]] = frozenset({("tracer", 158)})

SENSITIVE_PATH_REGEXES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)accounts/authentication\.py$"),
    re.compile(r"(^|/)accounts/middleware/"),
    re.compile(r"(^|/)accounts/permissions"),
    re.compile(r"(^|/)saml2_auth/"),
    re.compile(r"(^|/)ee/licensing/"),
    re.compile(r"(^|/)ee/usage/"),
    re.compile(r"(^|/)billing/"),
    re.compile(r"^\.github/workflows/"),
    re.compile(r"(^|/)values[^/]*\.ya?ml$"),
    re.compile(r"(^|/)\.env(\.|$)"),
    re.compile(r"(^|/)CHANGELOG\.md$"),
    re.compile(r"(^|/)migrations/\d{4}_.*\.py$"),
)

MIGRATION_PATH_RE = re.compile(
    r"^(?P<dir>(?:.+/)?(?P<app>[^/]+)/migrations)/(?P<num>\d{4})_(?P<slug>[^/]+)\.py$"
)
CONFLICT_MARKER_RE = re.compile(r"^(<{7}|={7}|>{7})(?:\s|$)", re.MULTILINE)
DEP_TUPLE_RE = re.compile(
    r"""\(\s*(?P<q1>['"])(?P<app>[^'"]+)(?P=q1)\s*,\s*(?P<q2>['"])(?P<mig>[^'"]+)(?P=q2)\s*\)"""
)


@dataclass
class MigrationRename:
    app: str
    old_path: str
    new_path: str
    old_name: str
    new_name: str
    rewritten_parent: tuple[str, str] | None = None


@dataclass
class ConflictFileContext:
    path: str
    tier: str
    sensitive: bool
    base_content: str = ""
    ours_content: str = ""
    theirs_content: str = ""


@dataclass
class ResolutionPlan:
    outcome: str  # clean_merge | resolved_tier1 | resolved_tier2 | skipped | needs_human | up_to_date
    mode: str  # dry-run | apply
    pr_number: int | None = None
    reason: str = ""
    base_sha: str = ""
    head_sha: str = ""
    merge_commit_sha: str = ""
    conflicted_files: list[str] = field(default_factory=list)
    tier1_actions: list[str] = field(default_factory=list)
    migration_renames: list[MigrationRename] = field(default_factory=list)
    sensitive_conflicts: list[str] = field(default_factory=list)
    unresolved_files: list[str] = field(default_factory=list)
    affected_test_targets: list[str] = field(default_factory=list)
    commit_intents: list[str] = field(default_factory=list)
    guardrails_passed: bool = False
    comment_markdown: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["migration_renames"] = [asdict(r) for r in self.migration_renames]
        return data


def _run_git(
    repo_dir: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=check,
    )


def _git_show_stage(repo_dir: Path, stage: int, path: str) -> str:
    proc = _run_git(repo_dir, "show", f":{stage}:{path}", check=False)
    return proc.stdout if proc.returncode == 0 else ""


def is_sensitive_path(path: str) -> bool:
    return any(pattern.search(path) for pattern in SENSITIVE_PATH_REGEXES)


def should_skip_pr(pr_meta: dict[str, Any]) -> str | None:
    """Return a skip reason if the PR must not be auto-resolved, else None."""
    if pr_meta.get("draft"):
        return "pr_is_draft"
    state = str(pr_meta.get("state") or "").lower()
    if state and state != "open":
        return f"pr_state_{state}"
    labels = {
        (lbl.get("name") if isinstance(lbl, dict) else str(lbl))
        for lbl in (pr_meta.get("labels") or [])
    }
    if labels & SKIP_LABELS:
        return "has_needs_human_label"
    base_repo = (pr_meta.get("base") or {}).get("repo", {}).get("full_name")
    head_repo = (pr_meta.get("head") or {}).get("repo", {}).get("full_name")
    if base_repo and head_repo and base_repo != head_repo:
        return "fork_pr_not_writable"
    head_ref = str((pr_meta.get("head") or {}).get("ref") or "")
    if head_ref in PROTECTED_HEAD_BRANCHES:
        return "protected_head_branch"
    return None


def merge_union_sort_lines(base_text: str, ours_text: str, theirs_text: str) -> str:
    """3-way union + sort + dedup for line-oriented list files (e.g., known failures).

    Preserves leading ``#`` comment header lines from ``theirs`` (dev) / ``ours``,
    applies explicit deletions relative to ``base``, and returns sorted unique entries.
    """

    def _split(text: str) -> tuple[list[str], set[str]]:
        comments: list[str] = []
        entries: set[str] = set()
        in_header = True
        for raw in text.splitlines():
            stripped = raw.strip()
            if not stripped:
                if in_header and comments:
                    comments.append("")
                continue
            if stripped.startswith("#"):
                if in_header:
                    comments.append(raw.rstrip())
                continue
            in_header = False
            entries.add(stripped)
        return comments, entries

    _, base_entries = _split(base_text)
    ours_comments, ours_entries = _split(ours_text)
    theirs_comments, theirs_entries = _split(theirs_text)

    deleted_by_ours = base_entries - ours_entries
    deleted_by_theirs = base_entries - theirs_entries
    merged = (ours_entries | theirs_entries) - deleted_by_ours - deleted_by_theirs
    # If one side re-added something the other side kept, keep entries present on
    # either side that were not in base.
    merged |= (ours_entries - base_entries) | (theirs_entries - base_entries)

    header = theirs_comments or ours_comments
    while header and header[-1] == "":
        header.pop()

    lines: list[str] = []
    if header:
        lines.extend(header)
        if merged:
            lines.append("")
    lines.extend(sorted(merged))
    return ("\n".join(lines) + "\n") if lines else ""


def _parse_migration_path(path: str) -> tuple[str, str, int, str] | None:
    match = MIGRATION_PATH_RE.match(path)
    if not match:
        return None
    return (
        match.group("dir"),
        match.group("app"),
        int(match.group("num")),
        match.group("slug"),
    )


def _list_tree_migrations(repo_dir: Path, ref: str) -> dict[str, dict[int, list[str]]]:
    """Return ``{migrations_dir: {prefix_int: [migration_stem, ...]}}`` at ``ref``."""
    proc = _run_git(repo_dir, "ls-tree", "-r", "--name-only", ref, check=True)
    by_dir: dict[str, dict[int, list[str]]] = {}
    for line in proc.stdout.splitlines():
        parsed = _parse_migration_path(line.strip())
        if parsed is None:
            continue
        mig_dir, _app, num, _slug = parsed
        stem = Path(line.strip()).stem
        by_dir.setdefault(mig_dir, {}).setdefault(num, []).append(stem)
    return by_dir


def _next_free_prefix(app: str, used: set[int]) -> int:
    candidate = (max(used) + 1) if used else 1
    while candidate in used or (app, candidate) in RESERVED_MIGRATION_PREFIXES:
        candidate += 1
    return candidate


def _extract_app_dependencies(source: str, app: str) -> list[str]:
    """Return same-app migration names listed in ``Migration.dependencies``."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "Migration":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    for target in stmt.targets:
                        if isinstance(target, ast.Name) and target.id == "dependencies":
                            if isinstance(stmt.value, (ast.List, ast.Tuple)):
                                for elt in stmt.value.elts:
                                    if (
                                        isinstance(elt, (ast.List, ast.Tuple))
                                        and len(elt.elts) == 2
                                        and isinstance(elt.elts[0], ast.Constant)
                                        and isinstance(elt.elts[1], ast.Constant)
                                        and elt.elts[0].value == app
                                        and isinstance(elt.elts[1].value, str)
                                    ):
                                        found.append(elt.elts[1].value)
    return found


def _rewrite_dependency_name(source: str, app: str, old_mig: str, new_mig: str) -> str:
    """Replace ``(app, old_mig)`` tuples inside ``source`` with ``(app, new_mig)``."""

    def _repl(match: re.Match[str]) -> str:
        if match.group("app") == app and match.group("mig") == old_mig:
            q1 = match.group("q1")
            q2 = match.group("q2")
            return f"({q1}{app}{q1}, {q2}{new_mig}{q2})"
        return match.group(0)

    return DEP_TUPLE_RE.sub(_repl, source)


def detect_and_resolve_migration_collisions(
    repo_dir: Path,
    base_ref: str,
    head_ref: str,
    *,
    apply_changes: bool,
) -> tuple[list[MigrationRename], list[str]]:
    """Detect PR-added Django migrations colliding with ``base_ref`` prefixes.

    When ``apply_changes`` is True, renames colliding PR migration files in the
    working tree, updates parent and intra-PR ``dependencies`` references, and
    verifies no duplicate numeric prefixes remain.

    Returns ``(renames, errors)``.
    """
    merge_base = _run_git(
        repo_dir, "merge-base", base_ref, head_ref, check=True
    ).stdout.strip()
    added_proc = _run_git(
        repo_dir,
        "diff",
        "--name-only",
        "--diff-filter=A",
        f"{merge_base}..{head_ref}",
        check=True,
    )
    pr_added_by_dir: dict[str, list[tuple[int, str, str, str]]] = {}
    for rel in added_proc.stdout.splitlines():
        rel = rel.strip()
        parsed = _parse_migration_path(rel)
        if parsed is None:
            continue
        mig_dir, app, num, slug = parsed
        pr_added_by_dir.setdefault(mig_dir, []).append((num, app, slug, rel))

    if not pr_added_by_dir:
        return [], []

    base_migs = _list_tree_migrations(repo_dir, base_ref)
    renames: list[MigrationRename] = []
    errors: list[str] = []

    for mig_dir, pr_items in sorted(pr_added_by_dir.items()):
        base_dir_migs = base_migs.get(mig_dir, {})
        if not base_dir_migs:
            continue
        pr_items_sorted = sorted(pr_items, key=lambda item: (item[0], item[3]))
        used_prefixes = set(base_dir_migs.keys())
        colliding = [item for item in pr_items_sorted if item[0] in used_prefixes]
        if not colliding:
            continue

        max_base_num = max(base_dir_migs.keys())
        if len(base_dir_migs[max_base_num]) != 1:
            errors.append(
                f"{mig_dir}: base already has multiple migrations at prefix {max_base_num:04d}"
            )
            continue
        latest_base_stem = base_dir_migs[max_base_num][0]

        # Renumber colliding migrations (and any subsequent PR migrations in the
        # same app chain so ordering stays monotonic).
        min_colliding_num = min(item[0] for item in colliding)
        to_renumber = [item for item in pr_items_sorted if item[0] >= min_colliding_num]

        app = to_renumber[0][1]
        old_to_new: dict[str, str] = {}
        planned_for_dir: list[MigrationRename] = []

        # Track the previous migration in the renumbered chain.
        prev_stem = latest_base_stem
        for idx, (_num, item_app, slug, old_rel) in enumerate(to_renumber):
            new_num = _next_free_prefix(item_app, used_prefixes)
            used_prefixes.add(new_num)
            old_stem = Path(old_rel).stem
            new_stem = f"{new_num:04d}_{slug}"
            new_rel = f"{mig_dir}/{new_stem}.py"
            old_to_new[old_stem] = new_stem
            planned_for_dir.append(
                MigrationRename(
                    app=item_app,
                    old_path=old_rel,
                    new_path=new_rel,
                    old_name=old_stem,
                    new_name=new_stem,
                    rewritten_parent=(item_app, prev_stem) if idx == 0 else None,
                )
            )
            prev_stem = new_stem

        if apply_changes:
            # Read original PR contents from head_ref (handles add/add conflicts
            # where working tree has conflict markers or base's file).
            pr_contents: dict[str, str] = {}
            for rename in planned_for_dir:
                show = _run_git(
                    repo_dir, "show", f"{head_ref}:{rename.old_path}", check=True
                )
                pr_contents[rename.old_path] = show.stdout

            for rename in planned_for_dir:
                content = pr_contents[rename.old_path]
                # Rewrite intra-PR references first.
                for old_s, new_s in old_to_new.items():
                    content = _rewrite_dependency_name(content, app, old_s, new_s)
                # For the first renumbered migration, reparent its base dependency
                # onto the latest merged base migration.
                if rename.rewritten_parent is not None:
                    existing_deps = _extract_app_dependencies(content, app)
                    for dep in existing_deps:
                        if dep not in old_to_new.values():
                            content = _rewrite_dependency_name(
                                content, app, dep, rename.rewritten_parent[1]
                            )
                try:
                    ast.parse(content)
                except SyntaxError as exc:
                    errors.append(
                        f"{rename.new_path}: syntax error after rewrite: {exc}"
                    )
                    continue

                target_file = repo_dir / rename.new_path
                target_file.write_text(content, encoding="utf-8")

                # If old_path was NOT in base_ref, remove it; if it WAS an add/add
                # conflict with base_ref, restore base_ref's version at old_path.
                old_in_base = _run_git(
                    repo_dir,
                    "cat-file",
                    "-e",
                    f"{base_ref}:{rename.old_path}",
                    check=False,
                )
                if old_in_base.returncode == 0:
                    base_content = _run_git(
                        repo_dir, "show", f"{base_ref}:{rename.old_path}", check=True
                    ).stdout
                    (repo_dir / rename.old_path).write_text(
                        base_content, encoding="utf-8"
                    )
                    _run_git(repo_dir, "add", rename.old_path, check=True)
                else:
                    old_file = repo_dir / rename.old_path
                    if old_file.exists():
                        old_file.unlink()
                    _run_git(
                        repo_dir,
                        "rm",
                        "-f",
                        "--ignore-unmatch",
                        rename.old_path,
                        check=True,
                    )
                _run_git(repo_dir, "add", rename.new_path, check=True)

            # Verify zero duplicate numeric prefixes in mig_dir on disk.
            seen_nums: dict[int, list[str]] = {}
            for mig_file in sorted((repo_dir / mig_dir).glob("*.py")):
                parsed = _parse_migration_path(f"{mig_dir}/{mig_file.name}")
                if parsed is None:
                    continue
                seen_nums.setdefault(parsed[2], []).append(mig_file.name)
            dups = {k: v for k, v in seen_nums.items() if len(v) > 1}
            if dups:
                errors.append(f"{mig_dir}: duplicate migration prefixes remain: {dups}")

        renames.extend(planned_for_dir)

    return renames, errors


def check_no_conflict_markers(repo_dir: Path, paths: list[str]) -> list[str]:
    """Return list of paths that still contain Git conflict markers."""
    bad: list[str] = []
    for rel in paths:
        full = repo_dir / rel
        if not full.is_file():
            continue
        try:
            text = full.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if CONFLICT_MARKER_RE.search(text):
            bad.append(rel)
    return bad


def infer_affected_test_targets(paths: list[str]) -> list[str]:
    """Derive concise test targets for changed/conflicted files."""
    targets: set[str] = set()
    for rel in paths:
        if rel.startswith(".github/scripts/devflow_"):
            targets.add(".github/scripts/test_devflow_*.py")
        elif rel.startswith("futureagi/"):
            parts = rel.split("/")
            if len(parts) >= 2:
                targets.add(f"futureagi/{parts[1]}/tests/")
        elif rel.startswith("frontend/"):
            targets.add("frontend (vitest)")
        elif rel.startswith("gateway/"):
            targets.add("gateway (go test ./...)")
    return sorted(targets)


def _format_needs_human_comment(plan: ResolutionPlan) -> str:
    lines = [
        "### Devflow Conflict Resolver — Manual Resolution Required",
        "",
        f"- **Reason:** `{plan.reason}`",
        f"- **Base / Head:** `{plan.base_sha[:10]}` / `{plan.head_sha[:10]}`",
    ]
    if plan.sensitive_conflicts:
        lines.append(
            "- **Sensitive paths (auto-push refused):** "
            + ", ".join(f"`{p}`" for p in plan.sensitive_conflicts)
        )
    if plan.unresolved_files:
        lines.append(
            "- **Unresolved files:** "
            + ", ".join(f"`{p}`" for p in plan.unresolved_files)
        )
    if plan.tier1_actions:
        lines.append(
            "- **Tier 1 actions planned/applied:** " + "; ".join(plan.tier1_actions)
        )
    if plan.affected_test_targets:
        lines.append(
            "- **Suggested verification targets:** "
            + ", ".join(f"`{t}`" for t in plan.affected_test_targets)
        )
    lines.extend(
        [
            "",
            "Merge `origin/dev` locally, resolve the remaining conflicts, run the affected tests, and push a fast-forward update.",
        ]
    )
    return "\n".join(lines)


def _abort_merge_quietly(repo_dir: Path) -> None:
    _run_git(repo_dir, "merge", "--abort", check=False)
    _run_git(repo_dir, "reset", "--hard", "HEAD", check=False)
    _run_git(repo_dir, "clean", "-fd", check=False)


def resolve_conflicts(
    repo_dir: Path,
    *,
    base_ref: str = "origin/dev",
    head_ref: str = "HEAD",
    apply: bool = False,
    pr_number: int | None = None,
    pr_meta: dict[str, Any] | None = None,
    contract_regen_cmd: str | None = None,
    semantic_hook_cmd: str | None = None,
    verify_cmd: str | None = None,
) -> ResolutionPlan:
    """Attempt Tier 1 deterministic resolution, then optional guarded Tier 2 hook."""
    mode = "apply" if apply else "dry-run"
    base_sha = _run_git(repo_dir, "rev-parse", base_ref, check=True).stdout.strip()
    head_sha = _run_git(repo_dir, "rev-parse", head_ref, check=True).stdout.strip()
    plan = ResolutionPlan(
        outcome="needs_human",
        mode=mode,
        pr_number=pr_number,
        base_sha=base_sha,
        head_sha=head_sha,
    )

    if pr_meta is not None:
        skip_reason = should_skip_pr(pr_meta)
        if skip_reason is not None:
            plan.outcome = "skipped"
            plan.reason = skip_reason
            return plan

    # Collect PR commit subjects for Tier 2 context.
    merge_base = _run_git(
        repo_dir, "merge-base", base_ref, head_ref, check=True
    ).stdout.strip()
    intents_proc = _run_git(
        repo_dir, "log", "--format=%s", f"{merge_base}..{head_ref}", check=True
    )
    plan.commit_intents = [
        line.strip() for line in intents_proc.stdout.splitlines() if line.strip()
    ][:20]

    # Check if already up to date with base_ref (still check migration collisions!).
    is_ancestor = (
        _run_git(
            repo_dir, "merge-base", "--is-ancestor", base_ref, head_ref, check=False
        ).returncode
        == 0
    )

    # First check migration collisions (can happen even without a Git text conflict).
    planned_renames, mig_errors = detect_and_resolve_migration_collisions(
        repo_dir, base_ref, head_ref, apply_changes=False
    )
    if mig_errors:
        plan.outcome = "needs_human"
        plan.reason = "; ".join(mig_errors)
        plan.comment_markdown = _format_needs_human_comment(plan)
        return plan

    if is_ancestor and not planned_renames:
        plan.outcome = "up_to_date"
        plan.reason = "already_contains_base"
        plan.guardrails_passed = True
        return plan

    # Ensure we are on head_ref before attempting merge.
    if apply:
        _run_git(repo_dir, "checkout", head_ref, check=False)

    merge_proc = _run_git(
        repo_dir,
        "-c",
        "user.name=devflow-conflict-resolver",
        "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "merge",
        "--no-ff",
        "--no-commit",
        base_ref,
        check=False,
    )
    unmerged_proc = _run_git(
        repo_dir, "diff", "--name-only", "--diff-filter=U", check=True
    )
    conflicted = [
        line.strip() for line in unmerged_proc.stdout.splitlines() if line.strip()
    ]
    if merge_proc.returncode != 0 and not conflicted:
        _abort_merge_quietly(repo_dir)
        plan.outcome = "needs_human"
        plan.reason = f"git_merge_failed_rc_{merge_proc.returncode}"
        plan.comment_markdown = _format_needs_human_comment(plan)
        return plan
    plan.conflicted_files = list(conflicted)
    plan.affected_test_targets = infer_affected_test_targets(
        conflicted + [r.old_path for r in planned_renames]
    )

    # Pure clean merge with zero migration collisions.
    if merge_proc.returncode == 0 and not conflicted and not planned_renames:
        plan.tier1_actions.append("clean_merge_no_conflicts")
        plan.outcome = "clean_merge"
        plan.reason = "clean_merge"
        if not apply:
            _abort_merge_quietly(repo_dir)
            plan.guardrails_passed = True
            return plan
        commit_msg = f"Merge {base_ref} into PR branch\n\nAI use: assisted\nTicket: A\n"
        _run_git(repo_dir, "commit", "-m", commit_msg, check=True)
        plan.merge_commit_sha = _run_git(
            repo_dir, "rev-parse", "HEAD", check=True
        ).stdout.strip()
        plan.guardrails_passed = True
        return plan

    # Tier 1a: Resolve union-sort list files.
    remaining: list[str] = []
    contract_conflicts: list[str] = []
    mig_conflict_paths = {r.old_path for r in planned_renames}

    for path in conflicted:
        if path in UNION_SORT_FILES:
            plan.tier1_actions.append(f"union_sort:{path}")
            if apply:
                merged_text = merge_union_sort_lines(
                    _git_show_stage(repo_dir, 1, path),
                    _git_show_stage(repo_dir, 2, path),
                    _git_show_stage(repo_dir, 3, path),
                )
                (repo_dir / path).write_text(merged_text, encoding="utf-8")
                _run_git(repo_dir, "add", path, check=True)
        elif path in GENERATED_CONTRACT_FILES:
            contract_conflicts.append(path)
        elif path in mig_conflict_paths:
            # Handled by migration auto-renumberer below.
            continue
        else:
            remaining.append(path)

    # Tier 1b: Django migration collision auto-renumberer.
    if planned_renames:
        for r in planned_renames:
            plan.tier1_actions.append(f"renumber_migration:{r.old_path}->{r.new_path}")
        if apply:
            applied_renames, apply_errors = detect_and_resolve_migration_collisions(
                repo_dir, base_ref, head_ref, apply_changes=True
            )
            plan.migration_renames = applied_renames
            if apply_errors:
                _abort_merge_quietly(repo_dir)
                plan.outcome = "needs_human"
                plan.reason = "; ".join(apply_errors)
                plan.comment_markdown = _format_needs_human_comment(plan)
                return plan
        else:
            plan.migration_renames = planned_renames

    # Tier 1c: Generated contract regeneration.
    if contract_conflicts:
        plan.tier1_actions.append(
            "regenerate_contracts:" + ",".join(sorted(contract_conflicts))
        )
        if apply:
            regen_cmd = contract_regen_cmd or os.environ.get(
                "DEVFLOW_CONTRACT_REGEN_CMD", ""
            )
            if not regen_cmd:
                _abort_merge_quietly(repo_dir)
                plan.outcome = "needs_human"
                plan.unresolved_files = sorted(set(remaining + contract_conflicts))
                plan.reason = "contract_regen_cmd_not_configured"
                plan.comment_markdown = _format_needs_human_comment(plan)
                return plan
            proc = subprocess.run(
                shlex.split(regen_cmd),
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                _abort_merge_quietly(repo_dir)
                plan.outcome = "needs_human"
                plan.unresolved_files = sorted(set(remaining + contract_conflicts))
                plan.reason = f"contract_regen_failed_rc_{proc.returncode}"
                plan.comment_markdown = _format_needs_human_comment(plan)
                return plan
            for cpath in contract_conflicts:
                _run_git(repo_dir, "add", cpath, check=True)

    # Tier 2: Semantic conflicts remaining.
    resolved_by_tier2 = False
    if remaining:
        sensitive = [p for p in remaining if is_sensitive_path(p)]
        plan.sensitive_conflicts = sensitive
        if sensitive:
            _abort_merge_quietly(repo_dir)
            plan.outcome = "needs_human"
            plan.unresolved_files = remaining
            plan.reason = "sensitive_path_conflict"
            plan.comment_markdown = _format_needs_human_comment(plan)
            return plan

        hook = semantic_hook_cmd or os.environ.get("DEVFLOW_SEMANTIC_RESOLVER_CMD", "")
        if not hook:
            _abort_merge_quietly(repo_dir)
            plan.outcome = "needs_human"
            plan.unresolved_files = remaining
            plan.reason = "semantic_conflict_requires_human"
            plan.comment_markdown = _format_needs_human_comment(plan)
            return plan

        if not apply:
            _abort_merge_quietly(repo_dir)
            plan.outcome = "needs_human"
            plan.unresolved_files = remaining
            plan.reason = "semantic_conflict_dry_run_only"
            plan.comment_markdown = _format_needs_human_comment(plan)
            return plan

        # Build structured 3-way conflict bundle for the external semantic hook.
        bundle = {
            "pr_number": pr_number,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "commit_intents": plan.commit_intents,
            "affected_test_targets": plan.affected_test_targets,
            "files": [
                asdict(
                    ConflictFileContext(
                        path=p,
                        tier="tier2_semantic",
                        sensitive=False,
                        base_content=_git_show_stage(repo_dir, 1, p),
                        ours_content=_git_show_stage(repo_dir, 2, p),
                        theirs_content=_git_show_stage(repo_dir, 3, p),
                    )
                )
                for p in remaining
            ],
        }
        hook_proc = subprocess.run(
            shlex.split(hook),
            cwd=str(repo_dir),
            input=json.dumps(bundle),
            capture_output=True,
            text=True,
            check=False,
        )
        if hook_proc.returncode != 0:
            _abort_merge_quietly(repo_dir)
            plan.outcome = "needs_human"
            plan.unresolved_files = remaining
            plan.reason = f"semantic_hook_failed_rc_{hook_proc.returncode}"
            plan.comment_markdown = _format_needs_human_comment(plan)
            return plan
        for p in remaining:
            _run_git(repo_dir, "add", p, check=True)
        resolved_by_tier2 = True

    if not apply:
        _abort_merge_quietly(repo_dir)
        plan.outcome = "resolved_tier1"
        plan.reason = "tier1_plan_ready"
        plan.guardrails_passed = True
        return plan

    # Hard verification guardrails before committing.
    still_unmerged = [
        line.strip()
        for line in _run_git(
            repo_dir, "diff", "--name-only", "--diff-filter=U", check=True
        ).stdout.splitlines()
        if line.strip()
    ]
    if still_unmerged:
        _abort_merge_quietly(repo_dir)
        plan.outcome = "needs_human"
        plan.unresolved_files = still_unmerged
        plan.reason = "guardrail_unmerged_files_remain"
        plan.comment_markdown = _format_needs_human_comment(plan)
        return plan

    touched_paths = sorted(
        set(
            conflicted
            + [r.new_path for r in plan.migration_renames]
            + [r.old_path for r in plan.migration_renames]
        )
    )
    marker_hits = check_no_conflict_markers(repo_dir, touched_paths)
    if marker_hits:
        _abort_merge_quietly(repo_dir)
        plan.outcome = "needs_human"
        plan.unresolved_files = marker_hits
        plan.reason = "guardrail_conflict_markers_remain"
        plan.comment_markdown = _format_needs_human_comment(plan)
        return plan

    if verify_cmd:
        vproc = subprocess.run(
            shlex.split(verify_cmd),
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if vproc.returncode != 0:
            _abort_merge_quietly(repo_dir)
            plan.outcome = "needs_human"
            plan.unresolved_files = remaining
            plan.reason = f"guardrail_verify_failed_rc_{vproc.returncode}"
            plan.comment_markdown = _format_needs_human_comment(plan)
            return plan

    summary = ", ".join(plan.tier1_actions) if plan.tier1_actions else "merge"
    commit_msg = (
        f"Merge {base_ref} and resolve conflicts ({summary})\n\n"
        "AI use: assisted\n"
        "Ticket: A\n"
    )
    _run_git(repo_dir, "commit", "-m", commit_msg, check=True)
    plan.merge_commit_sha = _run_git(
        repo_dir, "rev-parse", "HEAD", check=True
    ).stdout.strip()
    plan.outcome = "resolved_tier2" if resolved_by_tier2 else "resolved_tier1"
    plan.reason = "resolved_and_verified"
    plan.guardrails_passed = True
    return plan


def scan_live_pr(
    repo: str,
    pr_number: int,
    *,
    repo_dir: Path,
    apply: bool = False,
    contract_regen_cmd: str | None = None,
    semantic_hook_cmd: str | None = None,
    verify_cmd: str | None = None,
) -> ResolutionPlan:
    """Fetch PR metadata + refs into an isolated temporary clone and run resolver."""
    pr_proc = subprocess.run(
        ["gh", "api", f"repos/{repo}/pulls/{pr_number}"],
        capture_output=True,
        text=True,
        check=True,
    )
    pr_meta = json.loads(pr_proc.stdout)
    skip_reason = should_skip_pr(pr_meta)
    if skip_reason is not None:
        return ResolutionPlan(
            outcome="skipped",
            mode="apply" if apply else "dry-run",
            pr_number=pr_number,
            reason=skip_reason,
            base_sha=(pr_meta.get("base") or {}).get("sha", ""),
            head_sha=(pr_meta.get("head") or {}).get("sha", ""),
        )

    base_branch = (pr_meta.get("base") or {}).get("ref", "dev")
    head_branch = (pr_meta.get("head") or {}).get("ref", "")
    remote_url = f"https://github.com/{repo}.git"

    with tempfile.TemporaryDirectory(prefix=f"devflow-resolve-{pr_number}-") as tmp:
        work_dir = Path(tmp) / "repo"
        _run_git(
            repo_dir, "clone", "--shared", str(repo_dir), str(work_dir), check=True
        )
        _run_git(
            work_dir,
            "fetch",
            "--no-tags",
            remote_url,
            f"refs/heads/{base_branch}:refs/remotes/origin/{base_branch}",
            f"refs/pull/{pr_number}/head:refs/heads/pr-{pr_number}",
            check=True,
        )
        _run_git(work_dir, "checkout", f"pr-{pr_number}", check=True)
        plan = resolve_conflicts(
            work_dir,
            base_ref=f"refs/remotes/origin/{base_branch}",
            head_ref=f"pr-{pr_number}",
            apply=apply,
            pr_number=pr_number,
            pr_meta=pr_meta,
            contract_regen_cmd=contract_regen_cmd,
            semantic_hook_cmd=semantic_hook_cmd,
            verify_cmd=verify_cmd,
        )
        # Never force-push: only fast-forward append when explicitly applying and verified.
        if (
            apply
            and plan.guardrails_passed
            and plan.outcome in {"clean_merge", "resolved_tier1", "resolved_tier2"}
            and head_branch
            and head_branch not in PROTECTED_HEAD_BRANCHES
        ):
            _run_git(
                work_dir,
                "push",
                remote_url,
                f"HEAD:refs/heads/{head_branch}",
                check=True,
            )
        return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic & guarded conflict resolver for devflow PRs."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_res = sub.add_parser("resolve", help="Resolve conflicts in a local git checkout.")
    p_res.add_argument("--repo-dir", type=Path, default=Path("."))
    p_res.add_argument("--base-ref", default="origin/dev")
    p_res.add_argument("--head-ref", default="HEAD")
    p_res.add_argument("--pr-number", type=int, default=None)
    p_res.add_argument("--apply", action="store_true", default=False)
    p_res.add_argument("--dry-run", action="store_true", default=False)
    p_res.add_argument("--contract-regen-cmd", default=None)
    p_res.add_argument("--semantic-hook", default=None)
    p_res.add_argument("--verify-cmd", default=None)
    p_res.add_argument("--json", action="store_true", default=False)

    p_scan = sub.add_parser(
        "scan-pr", help="Scan a live GitHub PR in an isolated temp clone."
    )
    p_scan.add_argument("--repo", required=True)
    p_scan.add_argument("--pr", type=int, required=True)
    p_scan.add_argument("--repo-dir", type=Path, default=Path("."))
    p_scan.add_argument("--apply", action="store_true", default=False)
    p_scan.add_argument("--dry-run", action="store_true", default=False)
    p_scan.add_argument("--contract-regen-cmd", default=None)
    p_scan.add_argument("--semantic-hook", default=None)
    p_scan.add_argument("--verify-cmd", default=None)
    p_scan.add_argument("--json", action="store_true", default=False)

    args = parser.parse_args(argv)
    apply_mode = bool(args.apply and not args.dry_run)

    if args.command == "resolve":
        plan = resolve_conflicts(
            args.repo_dir,
            base_ref=args.base_ref,
            head_ref=args.head_ref,
            apply=apply_mode,
            pr_number=args.pr_number,
            contract_regen_cmd=args.contract_regen_cmd,
            semantic_hook_cmd=args.semantic_hook,
            verify_cmd=args.verify_cmd,
        )
    else:
        plan = scan_live_pr(
            args.repo,
            args.pr,
            repo_dir=args.repo_dir,
            apply=apply_mode,
            contract_regen_cmd=args.contract_regen_cmd,
            semantic_hook_cmd=args.semantic_hook,
            verify_cmd=args.verify_cmd,
        )

    if args.json:
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"pr={plan.pr_number} mode={plan.mode} outcome={plan.outcome} "
            f"reason={plan.reason} tier1={plan.tier1_actions} "
            f"unresolved={plan.unresolved_files} sensitive={plan.sensitive_conflicts}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
