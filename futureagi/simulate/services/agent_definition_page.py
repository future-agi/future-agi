"""What an agent's Definition tab shows of a stored agent.

The stored document is evidence: the harness, the evals and the simulations read
it exactly as the reading wrote it. Anything done here to make it easier to read
is for the page only, so nothing but the page's endpoint may call this module."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from simulate.models import AgentVersion
from simulate.services.agent_setup import StoredAgentAnswer, stored_agent_answer

_SKILL_LOADER_RE = re.compile(r"(?:^|_)load_skills?$", re.IGNORECASE)
_STRING_PREFIX_RE = re.compile(r"^(?:r|u|f|fr|rf)$", re.IGNORECASE)

_ENTRY_IDS = frozenset(
    {
        "main",
        "root",
        "entry",
        "entrypoint",
        "entry_point",
        "start",
        "supervisor",
        "coordinator",
        "orchestrator",
        "router",
        "dispatcher",
        "triage",
    }
)
_COORDINATOR_WORDS = frozenset(
    {"supervisor", "coordinator", "orchestrator", "router", "dispatcher"}
)
_ENTRY_FIRST_WORDS = frozenset({"main", "root"})


def agent_definition_answer(agent_version: AgentVersion) -> StoredAgentAnswer | None:
    """The stored agent as the Definition tab shows it: readable prompts for an
    agent read from its code, and the agent its flow starts at."""
    answer = stored_agent_answer(agent_version)
    if answer is None:
        return None
    behaviour = answer.agent["behaviour"]
    shown = {**answer.agent, "flow_entry": flow_entry(behaviour)}
    if answer.agent["kind"] == "source":
        shown["behaviour"] = [
            {**unit, "instructions": readable_prompt(unit["instructions"])}
            for unit in behaviour
        ]
    return replace(answer, agent=shown)


def flow_entry(behaviour: Sequence[Mapping[str, Any]]) -> str | None:
    """The id of the agent the conversation starts at, or None when the document
    does not make that clear.

    A single agent and the first step of a chain start their flow. Otherwise a
    name that says so decides, then the hand-offs: the only agent nobody hands
    off to that reaches every other, or the only one that hands off to all."""
    ids: list[str] = [unit["id"] for unit in behaviour]
    if not ids:
        return None
    handoffs = {
        unit["id"]: [
            target
            for target in dict.fromkeys(unit["transitions"])
            if target in ids and target != unit["id"]
        ]
        for unit in behaviour
    }
    if all(
        handoffs[one] == ids[index + 1 : index + 2] for index, one in enumerate(ids)
    ):
        return ids[0]

    named = [one for one in ids if _is_entry_name(one)]
    if len(named) == 1:
        return named[0]
    candidates = named or ids
    entry = _only(_sources_reaching_all(candidates, handoffs)) or _only(
        [one for one in candidates if len(handoffs[one]) == len(ids) - 1]
    )
    return entry or _only([one for one in named if one == "main"])


def _only(ids: list[str]) -> str | None:
    return ids[0] if len(ids) == 1 else None


def _is_entry_name(unit_id: str) -> bool:
    if unit_id in _ENTRY_IDS:
        return True
    words = [word for word in re.split(r"[_.:-]+", unit_id) if word]
    return bool(words) and (
        words[0] in _ENTRY_FIRST_WORDS or not _COORDINATOR_WORDS.isdisjoint(words)
    )


def _sources_reaching_all(
    candidates: list[str], handoffs: dict[str, list[str]]
) -> list[str]:
    targets = {target for ones in handoffs.values() for target in ones}
    return [
        one
        for one in candidates
        if one not in targets and len(_reachable(one, handoffs)) == len(handoffs)
    ]


def _reachable(start: str, handoffs: dict[str, list[str]]) -> set[str]:
    seen = {start}
    waiting = [start]
    while waiting:
        for target in handoffs[waiting.pop()]:
            if target not in seen:
                seen.add(target)
                waiting.append(target)
    return seen


def _could_be_python_string_expression(stripped: str) -> bool:
    if not stripped:
        return False
    first = stripped[0]
    if first in ('"', "'", "("):
        return True
    if not (first.isalpha() or first == "_"):
        return False
    i = 1
    while i < len(stripped) and (stripped[i].isalnum() or stripped[i] == "_"):
        i += 1
    prefix = stripped[:i]
    if (
        i < len(stripped)
        and stripped[i] in ('"', "'")
        and _STRING_PREFIX_RE.fullmatch(prefix)
    ):
        return True
    j = i
    while j < len(stripped) and stripped[j].isspace():
        j += 1
    return j < len(stripped) and stripped[j] in ("+", "(", ".", "[")


def _callee_path(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur: ast.AST = node
    while True:
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            parts.reverse()
            return parts
        if isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
            continue
        if isinstance(cur, ast.Subscript):
            if isinstance(cur.slice, ast.Constant) and isinstance(cur.slice.value, str):
                parts.append(cur.slice.value)
            cur = cur.value
            continue
        if isinstance(cur, ast.Call):
            cur = cur.func
            continue
        return None


def _format_call_placeholder(node: ast.Call) -> tuple[str, bool] | None:
    path = _callee_path(node.func)
    if not path:
        return None
    string_args: list[str] = []
    for arg in node.args:
        if (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and arg.value.strip()
        ):
            string_args.append(arg.value.strip())
    for kw in node.keywords:
        if (
            isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
            and kw.value.value.strip()
        ):
            string_args.append(kw.value.value.strip())
    leaf = path[-1]
    is_skill_loader = bool(_SKILL_LOADER_RE.search(leaf))
    if is_skill_loader and string_args:
        return f"[Skill: {', '.join(string_args)}]", True
    label = ".".join(path)
    if string_args:
        return f"[Dynamic: {label}({', '.join(string_args)})]", is_skill_loader
    return f"[Dynamic: {label}]", is_skill_loader


def _eval_prompt_ast(
    node: ast.AST,
) -> tuple[list[tuple[str, str]], bool, bool] | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [("literal", node.value)], True, False
    if isinstance(node, ast.JoinedStr):
        chunks: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                chunks.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                chunks.append(f"{{{ast.unparse(value.value)}}}")
            else:
                return None
        return [("literal", "".join(chunks))], True, False
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts: list[tuple[str, str]] = []
        has_literal = False
        has_skill = False
        stack: list[ast.AST] = [node]
        while stack:
            current = stack.pop()
            if isinstance(current, ast.BinOp) and isinstance(current.op, ast.Add):
                stack.append(current.right)
                stack.append(current.left)
                continue
            evaluated = _eval_prompt_ast(current)
            if evaluated is None:
                return None
            parts.extend(evaluated[0])
            has_literal = has_literal or evaluated[1]
            has_skill = has_skill or evaluated[2]
        return parts, has_literal, has_skill
    if isinstance(node, ast.Call):
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "join"
            and isinstance(node.func.value, ast.Constant)
            and isinstance(node.func.value.value, str)
            and len(node.args) == 1
            and not node.keywords
            and isinstance(node.args[0], (ast.List, ast.Tuple))
        ):
            sep = node.func.value.value
            joined: list[tuple[str, str]] = []
            has_literal = False
            has_skill = False
            for index, elt in enumerate(node.args[0].elts):
                evaluated = _eval_prompt_ast(elt)
                if evaluated is None:
                    return None
                if index > 0 and sep:
                    joined.append(("literal", sep))
                joined.extend(evaluated[0])
                has_literal = has_literal or evaluated[1]
                has_skill = has_skill or evaluated[2]
            return joined, has_literal or bool(node.args[0].elts), has_skill
        formatted = _format_call_placeholder(node)
        if formatted is None:
            return None
        return [("dynamic", formatted[0])], False, formatted[1]
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        path = _callee_path(node)
        if not path:
            return None
        return [("dynamic", f"[Dynamic: {'.'.join(path)}]")], False, False
    return None


def _join_prompt_parts(parts: list[tuple[str, str]]) -> str:
    out: list[str] = []
    prev_kind: str | None = None
    for kind, text in parts:
        if not text:
            continue
        if out:
            prev_text = out[-1]
            needs_gap = (prev_kind == "dynamic" and not text[0].isspace()) or (
                kind == "dynamic" and not prev_text[-1].isspace()
            )
            if needs_gap:
                out.append(" ")
        out.append(text)
        prev_kind = kind
    return "".join(out)


def readable_prompt(text: str | None) -> str | None:
    """Unwrap raw Python string-concatenation expressions left by static reading
    (for example `"You are...\\n" + _load_skill("refund-policy") + "\\nRules."`).
    Normal prose, markdown, JSON, or malformed snippets are returned untouched."""
    if not isinstance(text, str) or not text.strip():
        return text
    stripped = text.strip()
    if not _could_be_python_string_expression(stripped):
        return text
    try:
        parsed = ast.parse(f"(\n{stripped}\n)", mode="eval")
    except (SyntaxError, ValueError, RecursionError):
        return text

    body = parsed.body
    if isinstance(body, ast.Constant) and isinstance(body.value, str):
        try:
            string_tokens = sum(
                1
                for tok in tokenize.generate_tokens(io.StringIO(stripped).readline)
                if tok.type == tokenize.STRING
            )
        except (tokenize.TokenError, IndentationError):
            return text
        had_outer_parens = stripped.startswith("(") and stripped.endswith(")")
        if string_tokens == 1 and not had_outer_parens:
            has_prefix = stripped[0] not in ('"', "'")
            is_triple = stripped.startswith(('"""', "'''"))
            had_escape = body.value != stripped[1:-1]
            if not (has_prefix or is_triple or had_escape):
                return text
        return body.value if body.value.strip() else text

    try:
        if isinstance(body, ast.JoinedStr):
            evaluated = _eval_prompt_ast(body)
            if evaluated is None:
                return text
            cleaned = _join_prompt_parts(evaluated[0])
            return cleaned if cleaned.strip() else text

        if isinstance(body, ast.Call):
            is_join = (
                isinstance(body.func, ast.Attribute)
                and body.func.attr == "join"
                and isinstance(body.func.value, ast.Constant)
                and isinstance(body.func.value.value, str)
            )
            if is_join:
                evaluated = _eval_prompt_ast(body)
                if evaluated is None:
                    return text
                cleaned = _join_prompt_parts(evaluated[0])
                return cleaned if cleaned.strip() else text
            formatted = _format_call_placeholder(body)
            if formatted is not None and formatted[1]:
                return formatted[0]
            return text

        if isinstance(body, ast.BinOp) and isinstance(body.op, ast.Add):
            evaluated = _eval_prompt_ast(body)
            if evaluated is None:
                return text
            parts, has_literal, has_skill = evaluated
            if not (has_literal or has_skill):
                return text
            cleaned = _join_prompt_parts(parts)
            return cleaned if cleaned.strip() else text
    except RecursionError:
        return text

    return text
