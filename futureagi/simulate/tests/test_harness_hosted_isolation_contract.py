from __future__ import annotations

import ast
import contextlib
import re
import shlex
import sys
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from simulate.services.hosted_sandbox.base import (
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxIsolationUnavailable,
)
from simulate.services.hosted_sandbox.e2b import E2BProcess
from simulate.services.hosted_sandbox.session_commands import (
    chat_isolation_probe,
    isolated_session_command,
)

_SERVICES_DIR = Path(__file__).resolve().parents[1] / "services"
_SCANNED_FILES: tuple[tuple[str, Path], ...] = (
    ("hosted_harness_gateway.py", _SERVICES_DIR / "hosted_harness_gateway.py"),
    (
        "harness_versioning/assembly.py",
        _SERVICES_DIR / "harness_versioning" / "assembly.py",
    ),
    ("agent_reading_sandbox.py", _SERVICES_DIR / "agent_reading_sandbox.py"),
    ("rl_sessions.py", _SERVICES_DIR / "rl_sessions.py"),
)

_ENTRYPOINT_MODULES = (
    "fi.alk.harness.authoring_entrypoint",
    "fi.alk.harness.hosted_entrypoint",
    "fi.alk.harness.hosted_chat_entrypoint",
    "fi.alk.harness.hosted_authoring_entrypoint",
)
_INDIRECT_ENTRYPOINT_HELPERS = ("prove_suite_command",)

# Every non-SandboxCommandStep reference to an ALK entrypoint module across the
# scanned service files must be explicitly justified here with its exact count.
# Any new unisolated launch site fails the contract test until it either passes
# harness=True on a SandboxCommandStep or is reviewed and justified explicitly.
_EXPLICIT_NON_STEP_ENTRYPOINT_REFERENCES: dict[
    tuple[str, str, str], tuple[int, str]
] = {
    (
        "hosted_harness_gateway.py",
        "author",
        "fi.alk.harness.authoring_entrypoint",
    ): (1, "Legacy authoring() helper marked TODO-delete with no callers."),
    (
        "harness_versioning/assembly.py",
        "prove_suite_command",
        "fi.alk.harness.hosted_authoring_entrypoint",
    ): (
        1,
        "Command builder whose gateway caller wraps it in SandboxCommandStep(..., harness=True).",
    ),
    (
        "harness_versioning/assembly.py",
        "<module>",
        "fi.alk.harness.authoring_entrypoint",
    ): (1, "AGENT_DOCUMENT_PROBE constant used solely for --help flag detection."),
    (
        "agent_reading_sandbox.py",
        "<module>",
        "fi.alk.harness.hosted_authoring_entrypoint",
    ): (
        1,
        "ENTRYPOINT constant used solely for --read-agent-only / --find-agents read-only scans.",
    ),
}


def _is_sandbox_command_step_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "SandboxCommandStep"
    if isinstance(func, ast.Attribute):
        return func.attr == "SandboxCommandStep"
    return False


def _command_arg_node(call: ast.Call) -> ast.AST | None:
    if call.args:
        return call.args[0]
    for kw in call.keywords:
        if kw.arg == "command":
            return kw.value
    return None


def _harness_kwarg_is_true(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "harness":
            return isinstance(kw.value, ast.Constant) and kw.value.value is True
    return False


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(
                node,
                (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
            )
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _scope_assignments(scope: ast.AST) -> dict[str, list[ast.AST]]:
    """Collect ``name = expr`` assignments inside ``scope`` (non-recursively across nested defs)."""
    assignments: dict[str, list[ast.AST]] = {}

    def visit(node: ast.AST) -> None:
        if node is not scope and isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                assignments.setdefault(node.target.id, []).append(node.value)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            assignments.setdefault(node.target.id, []).append(node.value)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(scope)
    return assignments


def _resolve_expr_strings_and_calls(
    expr: ast.AST,
    scopes: list[dict[str, list[ast.AST]]],
    *,
    _seen_vars: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    strings: list[str] = []
    calls: list[str] = []
    for child in ast.walk(expr):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            strings.append(child.value)
        elif isinstance(child, ast.Call):
            if isinstance(child.func, ast.Name):
                calls.append(child.func.id)
            elif isinstance(child.func, ast.Attribute):
                calls.append(child.func.attr)
        elif isinstance(child, ast.Name) and child.id not in _seen_vars:
            for scope_map in scopes:
                if child.id in scope_map:
                    next_seen = _seen_vars | {child.id}
                    for assigned in scope_map[child.id]:
                        s, c = _resolve_expr_strings_and_calls(
                            assigned, scopes, _seen_vars=next_seen
                        )
                        strings.extend(s)
                        calls.extend(c)
                    break
    return strings, calls


def _parent_and_scope_maps(
    tree: ast.AST,
) -> tuple[dict[int, ast.AST], dict[int, ast.AST], dict[int, str]]:
    parents: dict[int, ast.AST] = {}
    enclosing_scope: dict[int, ast.AST] = {}
    enclosing_name: dict[int, str] = {}

    def walk(node: ast.AST, scope: ast.AST, scope_name: str) -> None:
        enclosing_scope[id(node)] = scope
        enclosing_name[id(node)] = scope_name
        next_scope = scope
        next_name = scope_name
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            next_scope = node
            next_name = node.name
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
            walk(child, next_scope, next_name)

    walk(tree, tree, "<module>")
    return parents, enclosing_scope, enclosing_name


def _enclosing_step_call(node: ast.AST, parents: dict[int, ast.AST]) -> ast.Call | None:
    cur: ast.AST | None = node
    while cur is not None:
        if isinstance(cur, ast.Call) and _is_sandbox_command_step_call(cur):
            return cur
        cur = parents.get(id(cur))
    return None


def _assigned_target_name(node: ast.AST, parents: dict[int, ast.AST]) -> str | None:
    cur: ast.AST | None = node
    while cur is not None:
        if isinstance(cur, ast.Assign):
            names = [t.id for t in cur.targets if isinstance(t, ast.Name)]
            return names[0] if len(names) == 1 else None
        if isinstance(cur, ast.AnnAssign) and isinstance(cur.target, ast.Name):
            return cur.target.id
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return None
        cur = parents.get(id(cur))
    return None


def _audit_entrypoint_isolation(
    source: str,
    rel_path: str,
    *,
    allow_non_step: dict[tuple[str, str, str], tuple[int, str]] | None = None,
) -> tuple[
    list[tuple[int, tuple[str, ...]]],
    list[tuple[int, str]],
    dict[tuple[str, str, str], int],
]:
    """Audit both:
    1. Every ``SandboxCommandStep(...)`` (resolving local/module variable references)
       launching an ALK entrypoint module or indirect helper must pass ``harness=True``.
    2. Every non-docstring string literal referencing an ALK entrypoint module anywhere
       in ``source`` must either feed a ``SandboxCommandStep(..., harness=True)``
       (directly or via a local variable used exclusively by isolated steps in the
       same scope) or appear in ``allow_non_step`` with exact occurrence count.
    """
    allowed = allow_non_step or {}
    tree = ast.parse(source, filename=rel_path)
    docstrings = _docstring_node_ids(tree)
    parents, enclosing_scope, enclosing_name = _parent_and_scope_maps(tree)
    module_assignments = _scope_assignments(tree)
    scope_cache: dict[int, dict[str, list[ast.AST]]] = {id(tree): module_assignments}

    def scopes_for(node: ast.AST) -> list[dict[str, list[ast.AST]]]:
        scope = enclosing_scope[id(node)]
        if id(scope) not in scope_cache:
            scope_cache[id(scope)] = _scope_assignments(scope)
        if scope is tree:
            return [module_assignments]
        return [scope_cache[id(scope)], module_assignments]

    matched_steps: list[tuple[int, tuple[str, ...]]] = []
    violations: list[tuple[int, str]] = []
    allowlist_counts: dict[tuple[str, str, str], int] = {}
    # Track (scope_id, var_name) variables read by isolated harness=True steps vs
    # read anywhere else (so reusing a variable name for an unisolated call is never exempted).
    isolated_var_reads: set[tuple[int, str]] = set()
    unisolated_var_reads: set[tuple[int, str]] = set()

    # Pass 1: audit every SandboxCommandStep call (direct strings and variable references).
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_sandbox_command_step_call(node):
            continue
        cmd_node = _command_arg_node(node)
        if cmd_node is None:
            continue
        strings, calls = _resolve_expr_strings_and_calls(cmd_node, scopes_for(node))
        text = " ".join(strings)
        matched_targets = [mod for mod in _ENTRYPOINT_MODULES if mod in text] + [
            helper for helper in _INDIRECT_ENTRYPOINT_HELPERS if helper in calls
        ]
        if not matched_targets:
            continue
        matched_steps.append((node.lineno, tuple(matched_targets)))
        if _harness_kwarg_is_true(node):
            scope = enclosing_scope[id(node)]
            local_map = scope_cache.get(id(scope), {})
            for child in ast.walk(cmd_node):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                    if child.id in local_map:
                        isolated_var_reads.add((id(scope), child.id))
                    elif child.id in module_assignments:
                        isolated_var_reads.add((id(tree), child.id))
        else:
            violations.append(
                (
                    node.lineno,
                    f"SandboxCommandStep missing harness=True: {','.join(matched_targets)}",
                )
            )

    # Record every variable Load outside a harness=True SandboxCommandStep command arg
    # so a variable name reused in an unisolated call cannot hide behind isolated_var_reads.
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)):
            continue
        step_call = _enclosing_step_call(node, parents)
        if step_call is not None and _harness_kwarg_is_true(step_call):
            continue
        scope = enclosing_scope[id(node)]
        if id(scope) not in scope_cache:
            scope_cache[id(scope)] = _scope_assignments(scope)
        if node.id in scope_cache[id(scope)]:
            unisolated_var_reads.add((id(scope), node.id))
        elif node.id in module_assignments:
            unisolated_var_reads.add((id(tree), node.id))

    exclusively_isolated_vars = isolated_var_reads - unisolated_var_reads

    # Pass 2: audit every non-docstring string literal naming an entrypoint module.
    for node in ast.walk(tree):
        if (
            not isinstance(node, ast.Constant)
            or not isinstance(node.value, str)
            or id(node) in docstrings
        ):
            continue
        hit_modules = [mod for mod in _ENTRYPOINT_MODULES if mod in node.value]
        if not hit_modules:
            continue
        step_call = _enclosing_step_call(node, parents)
        if step_call is not None:
            # Already audited by Pass 1.
            continue
        assigned_var = _assigned_target_name(node, parents)
        scope_id = id(enclosing_scope[id(node)])
        if (
            assigned_var is not None
            and (scope_id, assigned_var) in exclusively_isolated_vars
        ):
            # Variable flows exclusively into harness=True SandboxCommandStep(s).
            continue
        func_name = enclosing_name[id(node)]
        for mod in hit_modules:
            key = (rel_path, func_name, mod)
            if key in allowed:
                allowlist_counts[key] = allowlist_counts.get(key, 0) + 1
            else:
                violations.append(
                    (
                        node.lineno,
                        f"Unisolated entrypoint reference outside SandboxCommandStep(..., harness=True): "
                        f"{rel_path}:{func_name} -> {mod}",
                    )
                )

    return matched_steps, violations, allowlist_counts


def _find_all_harness_true_steps(source: str, filename: str) -> list[tuple[int, str]]:
    tree = ast.parse(source, filename=filename)
    _parents, enclosing_scope, _enclosing_name = _parent_and_scope_maps(tree)
    module_assignments = _scope_assignments(tree)
    scope_cache: dict[int, dict[str, list[ast.AST]]] = {id(tree): module_assignments}
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and _is_sandbox_command_step_call(node)
            and _harness_kwarg_is_true(node)
        ):
            cmd_node = _command_arg_node(node)
            if cmd_node is None:
                summary = "<no-command-arg>"
            else:
                scope = enclosing_scope[id(node)]
                if id(scope) not in scope_cache:
                    scope_cache[id(scope)] = _scope_assignments(scope)
                scopes = (
                    [module_assignments]
                    if scope is tree
                    else [scope_cache[id(scope)], module_assignments]
                )
                resolved_strings, _calls = _resolve_expr_strings_and_calls(
                    cmd_node, scopes
                )
                summary = " ".join([ast.unparse(cmd_node), *resolved_strings])
            found.append((node.lineno, summary))
    return sorted(found)


def test_every_hosted_entrypoint_launch_honors_isolation_contract():
    all_matched: dict[str, list[tuple[int, tuple[str, ...]]]] = {}
    all_violations: list[tuple[str, int, str]] = []
    allowlist_counts: dict[tuple[str, str, str], int] = {}

    for rel_path, path in _SCANNED_FILES:
        source = path.read_text(encoding="utf-8")
        matched, violations, counts = _audit_entrypoint_isolation(
            source,
            rel_path,
            allow_non_step=_EXPLICIT_NON_STEP_ENTRYPOINT_REFERENCES,
        )
        all_matched[rel_path] = matched
        for key, count in counts.items():
            allowlist_counts[key] = allowlist_counts.get(key, 0) + count
        all_violations.extend((rel_path, line, msg) for line, msg in violations)

    assert all_violations == [], f"Isolation contract violations: {all_violations}"
    # Exact match on every allowlisted non-step reference and its occurrence count.
    expected_counts = {
        key: expected_count
        for key, (
            expected_count,
            _reason,
        ) in _EXPLICIT_NON_STEP_ENTRYPOINT_REFERENCES.items()
    }
    assert allowlist_counts == expected_counts

    gateway_labels = {
        target
        for _line, targets in all_matched["hosted_harness_gateway.py"]
        for target in targets
    }
    assert "fi.alk.harness.hosted_entrypoint" in gateway_labels
    assert "fi.alk.harness.hosted_authoring_entrypoint" in gateway_labels
    assert "fi.alk.harness.hosted_chat_entrypoint" in gateway_labels
    assert "prove_suite_command" in gateway_labels

    assembly_labels = {
        target
        for _line, targets in all_matched["harness_versioning/assembly.py"]
        for target in targets
    }
    assert "fi.alk.harness.hosted_authoring_entrypoint" in assembly_labels

    # Pin the exact set and count of isolated harness=True steps in hosted_harness_gateway.py
    # (prove_suite_command, hosted_entrypoint, design.command, 4 hosted_authoring_entrypoint
    # launch/resume branches, cli solvability, 2 hosted_chat_entrypoint launches, and the
    # Environment Hub job command).
    gateway_source = (_SERVICES_DIR / "hosted_harness_gateway.py").read_text(
        encoding="utf-8"
    )
    harness_steps = _find_all_harness_true_steps(
        gateway_source, "hosted_harness_gateway.py"
    )
    summaries = "\n".join(summary for _line, summary in harness_steps)
    assert len(harness_steps) == 11
    for expected in (
        "prove_suite_command",
        "env_hub_job.command",
        "fi.alk.harness.hosted_entrypoint",
        "design.command",
        "fi.alk.harness.hosted_authoring_entrypoint",
        "fi.alk.harness.hosted_chat_entrypoint",
        "fi.alk.harness.cli solvability",
    ):
        assert expected in summaries


def test_ast_isolation_checker_rejects_direct_indirected_and_unisolated_launches():
    bad_source = """
from simulate.services.hosted_sandbox import SandboxCommandStep, SandboxCommandRequest

def bad(sandbox):
    a = SandboxCommandStep("python -m fi.alk.harness.hosted_entrypoint /work/job.json")
    b = SandboxCommandStep("python -m fi.alk.harness.hosted_authoring_entrypoint /work/job.json", harness=False)
    indirected = "python -m fi.alk.harness.hosted_entrypoint /work/job.json"
    c = SandboxCommandStep(indirected)
    sandbox.process.exec("python -m fi.alk.harness.authoring_entrypoint /work/job.json")
    sandbox.process.execute_session_command(
        "chat",
        SandboxCommandRequest(command="python -m fi.alk.harness.hosted_chat_entrypoint /work/job.json"),
    )
"""
    matched, violations, _counts = _audit_entrypoint_isolation(
        bad_source, "<synthetic>", allow_non_step={}
    )
    assert len(matched) == 3
    # 3 SandboxCommandStep violations + 1 unisolated var assignment (indirected wasn't isolated)
    # + 2 unisolated non-step launches (authoring_entrypoint, hosted_chat_entrypoint).
    assert len(violations) == 6
    joined = "\n".join(msg for _line, msg in violations)
    assert "fi.alk.harness.hosted_entrypoint" in joined
    assert "fi.alk.harness.hosted_authoring_entrypoint" in joined
    assert "fi.alk.harness.authoring_entrypoint" in joined
    assert "fi.alk.harness.hosted_chat_entrypoint" in joined

    # Reusing a variable name across an isolated step and an unisolated exec must still fail.
    reused_var_source = """
from simulate.services.hosted_sandbox import SandboxCommandStep

def leaky(sandbox, flag):
    if flag:
        cmd = "python -m fi.alk.harness.hosted_entrypoint /work/job.json"
        return SandboxCommandStep(cmd, harness=True)
    cmd = "python -m fi.alk.harness.hosted_authoring_entrypoint /work/job.json"
    sandbox.process.exec(cmd)
"""
    _reused_matched, reused_violations, _ = _audit_entrypoint_isolation(
        reused_var_source, "<synthetic-reused>", allow_non_step={}
    )
    assert len(reused_violations) == 2

    # Verify a properly isolated variable-indirected step passes cleanly.
    good_source = """
from simulate.services.hosted_sandbox import SandboxCommandStep

def good():
    cmd = "python -m fi.alk.harness.hosted_entrypoint /work/job.json"
    return SandboxCommandStep(cmd, harness=True)
"""
    good_matched, good_violations, _ = _audit_entrypoint_isolation(
        good_source, "<synthetic-good>", allow_non_step={}
    )
    assert len(good_matched) == 1
    assert good_violations == []


class _FakeE2BCommands:
    def __init__(self, *, marker: bool, chat_isolated: bool = True) -> None:
        self.marker = marker
        self.chat_isolated = chat_isolated
        self.calls: list[tuple[str, dict]] = []

    def run(self, command: str, **kwargs):
        self.calls.append((command, kwargs))
        if "test -f /opt/alk/process-isolation" in command:
            marker_token = re.search(r"(__FUTUREAGI_EXIT_[0-9a-f]+__)", command).group(
                1
            )
            ok = self.marker and (
                self.chat_isolated or "establish_isolation" not in command
            )
            return SimpleNamespace(
                stdout=f"{marker_token}{0 if ok else 1}\n", stderr=""
            )
        if kwargs.get("background"):
            return SimpleNamespace(pid=4321)
        return SimpleNamespace(stdout="", stderr="")


def _fake_e2b_module() -> ModuleType:
    module = ModuleType("e2b")
    module.SandboxException = type("SandboxException", (Exception,), {})
    module.SandboxNotFoundException = type(
        "SandboxNotFoundException", (module.SandboxException,), {}
    )
    module.FileNotFoundException = type(
        "FileNotFoundException", (module.SandboxException,), {}
    )
    return module


def _extract_setpriv_drops(command: str) -> list[tuple[list[str], str]]:
    tokens = shlex.split(command)
    drops: list[tuple[list[str], str]] = []
    for idx, token in enumerate(tokens):
        if token == "setpriv":
            c_idx = tokens.index("-c", idx)
            drops.append((tokens[idx:c_idx], tokens[c_idx + 1]))
    return drops


def test_e2b_wraps_harness_steps_with_alk_process_isolation_required_and_setpriv_caps(
    monkeypatch,
):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    commands = _FakeE2BCommands(marker=True)
    sandbox = SimpleNamespace(sandbox_id="sbx-iso", commands=commands)
    process = E2BProcess(sandbox, "svc-control")

    steps = (
        SandboxCommandStep(
            "python -m fi.alk.harness.hosted_authoring_entrypoint /work/job.json",
            harness=True,
        ),
        SandboxCommandStep(
            "python -m fi.alk.harness.bundle_author_v2 --job /work/job.json",
            harness=False,
        ),
        SandboxCommandStep(
            "python -m fi.alk.harness.hosted_entrypoint /work/job.json",
            harness=True,
        ),
    )
    process.execute_session_command(
        "alk-harness",
        SandboxCommandRequest(
            command=" && ".join(step.command for step in steps),
            env={"PATH": "/usr/bin"},
            run_async=True,
            steps=steps,
            require_isolation=True,
        ),
    )

    wrapped_cmd, options = commands.calls[-1]
    assert options["user"] == "root"
    drops = _extract_setpriv_drops(wrapped_cmd)
    assert len(drops) == len(steps)

    expected_caps = "+chown,+dac_override,+fowner,+kill,+setgid,+setuid"
    assert E2BProcess._ISOLATION_CAPABILITIES == expected_caps

    for (flags, shell_body), step in zip(drops, steps, strict=True):
        assert shell_body == f"umask 077; {step.command}"
        assert "--reuid=svc-control" in flags
        assert "--regid=svc-control" in flags
        assert "--init-groups" in flags
        if step.harness:
            assert f"--inh-caps={expected_caps}" in flags
            assert f"--ambient-caps={expected_caps}" in flags
            assert "ALK_PROCESS_ISOLATION=required" in flags
        else:
            assert "--inh-caps=-all" in flags
            assert "--ambient-caps=-all" in flags
            assert "ALK_PROCESS_ISOLATION=required" not in flags


def test_e2b_require_isolation_fails_closed_without_marker(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    commands = _FakeE2BCommands(marker=False)
    sandbox = SimpleNamespace(sandbox_id="sbx-no-marker", commands=commands)
    process = E2BProcess(sandbox, "svc-control")

    with pytest.raises(SandboxIsolationUnavailable, match="isolation marker missing"):
        process.execute_session_command(
            "alk-harness",
            SandboxCommandRequest(
                command="python -m fi.alk.harness.hosted_authoring_entrypoint /work/job.json",
                env={"PATH": "/usr/bin"},
                run_async=True,
                steps=(
                    SandboxCommandStep(
                        "python -m fi.alk.harness.hosted_authoring_entrypoint /work/job.json",
                        harness=True,
                    ),
                ),
                require_isolation=True,
            ),
        )


def test_e2b_join_mode_skips_work_lockdown_while_keeping_chat_isolation(monkeypatch):
    """Joining a live build sandbox must not re-run recursive `chmod -R go-rwx /work`."""
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    commands = _FakeE2BCommands(marker=True, chat_isolated=True)
    sandbox = SimpleNamespace(sandbox_id="sbx-chat-join", commands=commands)
    process = E2BProcess(sandbox, "svc-control")

    chat_step = SandboxCommandStep(
        "python -m fi.alk.harness.hosted_chat_entrypoint --job /work/job.json",
        harness=True,
    )
    process.execute_session_command(
        "alk-chat",
        SandboxCommandRequest(
            command=chat_step.command,
            env={"PATH": "/opt/alk-venv/bin:/usr/bin"},
            run_async=True,
            steps=(chat_step,),
            require_isolation=True,
            lock_work=False,
            isolation_probe=chat_isolation_probe("/opt/alk-venv/bin:/usr/bin"),
        ),
    )

    probe_cmd, _ = commands.calls[0]
    assert "test -f /opt/alk/process-isolation" in probe_cmd
    assert "establish_isolation" in probe_cmd

    wrapped_cmd, options = commands.calls[-1]
    assert options["user"] == "root"
    assert "chmod -R go-rwx /work" not in wrapped_cmd
    drops = _extract_setpriv_drops(wrapped_cmd)
    assert len(drops) == 1
    flags, shell_body = drops[0]
    assert shell_body == f"umask 077; {chat_step.command}"
    assert "ALK_PROCESS_ISOLATION=required" in flags


def test_e2b_chat_isolation_probe_prevents_cap_leak_on_older_runtime(monkeypatch):
    """An image with /opt/alk/process-isolation whose chat entrypoint lacks
    establish_isolation() must never inherit ambient isolation capabilities."""
    monkeypatch.setitem(sys.modules, "e2b", _fake_e2b_module())
    commands = _FakeE2BCommands(marker=True, chat_isolated=False)
    sandbox = SimpleNamespace(sandbox_id="sbx-older-chat", commands=commands)
    process = E2BProcess(sandbox, "svc-control")

    chat_step = SandboxCommandStep(
        "python -m fi.alk.harness.hosted_chat_entrypoint --job /work/job.json",
        harness=True,
    )
    probe = chat_isolation_probe("/opt/alk-venv/bin:/usr/bin")

    # Best-effort mode falls back to plain unprivileged command (no setpriv / no caps).
    process.execute_session_command(
        "alk-chat",
        SandboxCommandRequest(
            command=chat_step.command,
            env={"PATH": "/opt/alk-venv/bin:/usr/bin"},
            run_async=True,
            steps=(chat_step,),
            require_isolation=False,
            lock_work=False,
            isolation_probe=probe,
        ),
    )
    wrapped_cmd, options = commands.calls[-1]
    assert options["user"] == "svc-control"
    assert "setpriv" not in wrapped_cmd
    assert "dac_override" not in wrapped_cmd
    assert "setuid" not in wrapped_cmd

    # Strict mode fails closed instead of granting capabilities to an older entrypoint.
    with pytest.raises(SandboxIsolationUnavailable, match="isolation marker missing"):
        process.execute_session_command(
            "alk-chat",
            SandboxCommandRequest(
                command=chat_step.command,
                env={"PATH": "/opt/alk-venv/bin:/usr/bin"},
                run_async=True,
                steps=(chat_step,),
                require_isolation=True,
                lock_work=False,
                isolation_probe=probe,
            ),
        )


def test_start_chat_in_sandbox_twice_never_relocks_work(monkeypatch):
    """Starting in-sandbox chat twice on the same build sandbox must not re-lock /work."""
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.tests.test_hosted_harness_gateway import (
        _Daytona,
        _Filesystem,
        _unbound_job,
    )

    gateway_mod = "simulate.services.hosted_harness_gateway"
    job = _unbound_job()
    client = _Daytona()
    client.sandbox.fs = _Filesystem()
    requests: list[SandboxCommandRequest] = []
    orig_exec_session = client.sandbox.process.execute_session_command

    def _record_session(session_id, request):
        requests.append(request)
        return orig_exec_session(session_id, request)

    client.sandbox.process.execute_session_command = _record_session

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    attempt = SimpleNamespace(id=uuid.uuid4(), provider_ref=client.sandbox.id)
    conversation = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=job.id,
        organization_id=None,
        workspace_id=None,
    )

    monkeypatch.setattr(
        f"{gateway_mod}._platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash"},
    )
    monkeypatch.setattr(
        f"{gateway_mod}._require_scoped_model_sandbox_env",
        lambda env, **_k: (dict(env), None, None),
    )
    monkeypatch.setattr(
        f"{gateway_mod}.issue_conversation_capability",
        lambda *_a, **_k: SimpleNamespace(
            document={"conversation": "x"},
            lease=SimpleNamespace(id=uuid.uuid4()),
        ),
    )
    monkeypatch.setattr(
        "simulate.services.harness_authoring_meter.bind_authoring_key",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr("simulate.services.harness_designs.design_of", lambda _j: None)
    monkeypatch.setattr(
        f"{gateway_mod}.cache_attempt_redaction_values", lambda *_a, **_k: None
    )
    monkeypatch.setattr(f"{gateway_mod}._alk_source_overlay", lambda: None)
    monkeypatch.setattr(f"{gateway_mod}.record_runtime_started", lambda _c: None)
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.controller_args",
        lambda _j: "/work/job.json",
    )

    for idx in range(2):
        lease = gateway._start_chat_in_sandbox(
            job=job,
            conversation=conversation,
            attempt=attempt,
            sandbox=client.sandbox,
            endpoint_base_url="https://platform.example.com",
            claim_ref=f"claim-{idx}",
            start_fence=f"fence-{idx}",
        )
        assert lease is not None

    assert len(requests) == 2
    for idx, req in enumerate(requests):
        assert req.lock_work is False
        assert req.isolation_probe and "establish_isolation" in req.isolation_probe
        assert any(
            step.harness and "fi.alk.harness.hosted_chat_entrypoint" in step.command
            for step in req.steps
        )
        wrapped = isolated_session_command(
            req.steps,
            "svc-control",
            f"/run/futureagi/provider-commands/chat-{idx}.log",
            f"/run/futureagi/provider-commands/chat-{idx}.exit",
            lock_work=req.lock_work,
        )
        assert "chmod -R go-rwx /work" not in wrapped
        assert "ALK_PROCESS_ISOLATION=required" in wrapped


def test_start_chat_sandbox_locks_fresh_work_and_probes_chat_isolation(monkeypatch):
    """A standalone chat sandbox is fresh, so it keeps lock_work=True and probes chat isolation."""
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.tests.test_hosted_harness_gateway import (
        _Daytona,
        _Filesystem,
        _unbound_job,
    )

    gateway_mod = "simulate.services.hosted_harness_gateway"
    job = _unbound_job()
    client = _Daytona()
    client.sandbox.fs = _Filesystem()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client

    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources",
        lambda _job: False,
    )
    monkeypatch.setattr(f"{gateway_mod}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{gateway_mod}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{gateway_mod}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{gateway_mod}.issue_conversation_capability",
        lambda *_a, **_k: SimpleNamespace(
            document={"conversation": "x"}, lease="lease"
        ),
    )
    monkeypatch.setattr(
        f"{gateway_mod}._platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash"},
    )
    monkeypatch.setattr(f"{gateway_mod}._alk_source_overlay", lambda: None)
    monkeypatch.setattr(
        f"{gateway_mod}.get_waiting_slot_enqueued_at", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        f"{gateway_mod}.acquire_platform_slot",
        lambda *_a, **_k: SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(
        f"{gateway_mod}.slot_lease_heartbeat",
        lambda *_a, **_k: contextlib.nullcontext(),
    )
    monkeypatch.setattr(f"{gateway_mod}.activate_slot", lambda *_a, **_k: None)
    monkeypatch.setattr(f"{gateway_mod}.release_slot", lambda *_a, **_k: None)
    monkeypatch.setattr(
        f"{gateway_mod}._mint_ephemeral_sandbox_key", lambda env, **_k: (env, None)
    )
    monkeypatch.setattr(f"{gateway_mod}.record_runtime_started", lambda _c: None)
    monkeypatch.setattr(
        f"{gateway_mod}.HostedHarnessGateway._start_still_holds_lease",
        staticmethod(lambda *_a, **_k: True),
    )
    monkeypatch.setattr(
        "simulate.services.evidence_drafts.sandbox_evidence", lambda _c: None
    )

    lease = gateway._start_chat_sandbox(
        job,
        conversation=SimpleNamespace(id=uuid.uuid4(), job_id=job.id),
        endpoint_base_url="https://platform.example.com",
    )

    assert lease == "lease"
    req = client.sandbox.process.session_request
    assert req.lock_work is True
    assert req.isolation_probe and "establish_isolation" in req.isolation_probe
    wrapped = isolated_session_command(
        req.steps,
        "svc-control",
        "/run/futureagi/provider-commands/standalone-chat.log",
        "/run/futureagi/provider-commands/standalone-chat.exit",
        lock_work=req.lock_work,
    )
    assert "chmod -R go-rwx /work && chmod 0711 /work && " in wrapped
    assert "ALK_PROCESS_ISOLATION=required" in wrapped
