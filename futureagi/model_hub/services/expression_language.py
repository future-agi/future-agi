"""Safe grid expressions shared by computed columns and table filtering."""

import json
import math
import operator
from typing import Any

from model_hub.models.choices import SourceChoices
from model_hub.services.expression_budget import EvaluationBudget
from model_hub.services.expression_syntax import (
    FUNCTIONS,
    VERDICTS,
    ExpressionError,
    Parser,
    show,
    tokenize,
)


class Word(str):
    """Bare verdict words are distinct from quoted, case-sensitive text."""


def suggestions(typed, names):
    def distance(a, b):
        if abs(len(a) - len(b)) > 2:
            return 3
        prev = list(range(len(b) + 1))
        for i, x in enumerate(a, 1):
            cur = [i]
            for j, y in enumerate(b, 1):
                cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (x != y)))
            if min(cur) > 2:
                return 3
            prev = cur
        return prev[-1]

    ranked = []
    for index, name in enumerate(names):
        full, last = name.lower(), name.lower().split(".")[-1]
        query = typed.lower()
        d, tail = distance(query, full), distance(query.split(".")[-1], last)
        rank = (
            d
            if d <= 2
            else tail + 0.5
            if tail <= 2
            else (
                3
                if len(query.split(".")[-1]) >= 3
                and last.startswith(query.split(".")[-1])
                else None
            )
        )
        if rank is not None:
            ranked.append((rank, index, name))
    return [entry[2] for entry in sorted(ranked)[:3]]


class Expression(Parser):
    def __init__(self, text, columns, roles=None, *, column_errors=True, order=()):
        self.tokens = tokenize(text)
        self.position = 0
        self.reads: set[str] = set()
        self.builtins: set[str] = set()
        self.tree = self.parse()
        if self.tokens[self.position][0] != "end":
            token = show(self.tokens[self.position])
            suffix = "" if token == ")" else " Join conditions with and / or."
            raise ExpressionError(f"Unexpected “{token}”.{suffix}")
        names: dict[str, Any] = {}
        rank = {str(key): index for index, key in enumerate(order or [])}
        columns = sorted(columns, key=lambda c: rank.get(str(c.id), len(rank)))

        def add(name, key, kind, threshold=None, verdict=False):
            names.setdefault(name, (key, [], name, kind, threshold, verdict))

        def role(column):
            return ((roles or {}).get(str(column.id)) or {}).get("role")

        for column in columns:
            if role(column) in ("input", "expected"):
                add(column.name, str(column.id), column.data_type)
        for column in columns:
            r = role(column)
            if r in ("input", "expected", "metadata"):
                add(
                    f"{r}.{column.name}",
                    str(column.id),
                    "text" if r == "metadata" else column.data_type,
                )
                if r == "expected":
                    add("expected", str(column.id), column.data_type)
        for name, kind in (
            ("split", "array"),
            ("tags", "array"),
            ("row", "integer"),
            ("id", "text"),
        ):
            add(name, "system:" + name, kind)
        for column in columns:
            is_eval = role(column) == "eval" or column.source in (
                SourceChoices.EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.OPTIMISATION_EVALUATION.value,
            )
            threshold = 0.5 if is_eval and column.data_type == "boolean" else None
            kind = "eval" if is_eval else column.data_type
            add(column.name, str(column.id), kind, threshold)
            if is_eval:
                add(column.name + ".verdict", str(column.id), kind, threshold, True)
        folded = {name.lower(): desc for name, desc in reversed(list(names.items()))}
        pending = [(self.tree, False)]
        while pending:
            node, value_pos = pending.pop()
            kind = node[0]
            if kind == "word" and not value_pos and node[1].lower() in folded:
                node[:] = ["field", [node[1]], False]
                kind = "field"
            if kind == "field":
                path, run = node[1:]
                name = ".".join(path)
                desc = names.get(name, folded.get(name.lower()))
                # Preserve existing JSON cell paths; no Python attribute access.
                if desc is None:
                    for size in range(len(path) - 1, 0, -1):
                        parent = ".".join(path[:size])
                        base = names.get(parent, folded.get(parent.lower()))
                        if base and base[3] in ("json", "array"):
                            desc = (base[0], path[size:], name, "any", None, False)
                            break
                if desc is None:
                    hints = suggestions(name, names)
                    hint = (
                        " Did you mean "
                        + (
                            hints[0]
                            if len(hints) == 1
                            else ", ".join(hints[:-1]) + " or " + hints[-1]
                        )
                        + "?"
                        if hints
                        else ""
                    )
                    quote = (
                        f' Text goes in quotes: "{name}".'
                        if value_pos and len(path) == 1 and not hint
                        else ""
                    )
                    label = "column" if column_errors and not quote else "field"
                    period = "." if hint or label == "field" else ""
                    raise ExpressionError(
                        f"Unknown {label} “{name}”{period}{hint}{quote}"
                    )
                if run:
                    raise ExpressionError(
                        f"“{desc[2]}” is a row field; remove the run before it."
                    )
                node[:] = ["field", desc]
                (self.builtins if desc[0].startswith("system:") else self.reads).add(
                    desc[0]
                )
            elif kind == "word":
                if node[1] not in VERDICTS:
                    raise ExpressionError(f'Text goes in quotes: "{node[1]}".')
            elif kind not in ("literal",):
                if kind == "call":
                    low, high = FUNCTIONS[node[1]]
                    if not low <= len(node[2]) <= high:
                        want = (
                            "at least 1 value"
                            if high == 2000
                            else "1 or 2 values"
                            if high == 2
                            else "1 value"
                        )
                        raise ExpressionError(f"{node[1]}() takes {want}.")
                value_op = node[1] in (
                    "=",
                    "!=",
                    "<",
                    "<=",
                    ">",
                    ">=",
                    "contains",
                    "startswith",
                    "not_contains",
                    "not_startswith",
                )
                pending.extend(
                    (child, node[1] == "list" or value_op and i == 1)
                    for i, child in reversed(list(enumerate(node[2])))
                )
        check_nodes: list[Any] = [self.tree]
        while check_nodes:
            check_node = check_nodes.pop()
            if check_node[0] in ("field", "literal", "word"):
                continue
            if check_node[1] in ("<", "<=", ">", ">="):
                for side, other in (check_node[2], check_node[2][::-1]):
                    if other[0] == "word":
                        field_name = side[1][2] if side[0] == "field" else None
                        detail = (
                            f"{field_name} is pass / fail. Try {field_name} = {other[1]}."
                            if field_name and side[1][3] == "eval"
                            else f"“{other[1]}” is a word."
                        )
                        raise ExpressionError(
                            f"“{check_node[1]}” needs a number; {detail}"
                        )
                    if (
                        side[0] == "field"
                        and side[1][3] == "text"
                        and other[0] == "literal"
                        and type(other[1]) in (int, float)
                    ):
                        raise ExpressionError(
                            f"“{check_node[1]}” needs a number; {side[1][2]} is text."
                        )
            check_nodes.extend(check_node[2])

    def evaluate(self, values, *, predicate=False, checkpoint=None):
        budget = EvaluationBudget(checkpoint)
        live = 0
        computed, pending = {}, [(self.tree, False, False)]
        while pending:
            budget.spend()
            node, ready, verdict = pending.pop()
            kind, arg = node[:2]
            if kind in ("literal", "word", "field"):
                value = Word(arg) if kind == "word" else arg
                if kind == "field":
                    value = values.get(arg[0])
                    budget.measure(value)
                    for segment in arg[1]:
                        value = (
                            value.get(segment)
                            if isinstance(value, dict)
                            else value[int(segment)]
                            if isinstance(value, list)
                            and segment.isascii()
                            and segment.isdigit()
                            and len(segment) <= 9
                            and int(segment) < len(value)
                            else None
                        )
                    if arg[3] == "eval":
                        if value is True or value in ("Passed", "passed", "pass"):
                            value = 1
                        elif value is False or value in ("Failed", "failed", "fail"):
                            value = 0
                        value = number(value, budget)
                        if verdict or arg[5]:
                            value = (
                                None
                                if value is None or arg[4] is None
                                else "pass"
                                if value >= arg[4]
                                else "fail"
                            )
                value = finite(value)
                size = budget.measure(value)
                live += size
                budget.live(live)
                computed[id(node)] = (value, size)
                continue
            if not ready:
                pending.append((node, True, False))
                for index in reversed(range(len(node[2]))):
                    child = node[2][index]
                    other = node[2][1 - index] if len(node[2]) == 2 else None
                    if (
                        arg in ("in", "not_in")
                        and index == 0
                        and other is not None
                        and other[0] == "op"
                    ):
                        other = other[2][0] if other[1] == "list" else other
                    verdict = arg in ("=", "!=", "in", "not_in") and (
                        other is not None and other[0] == "word"
                    )
                    pending.append((child, False, verdict))
                continue
            consumed = [computed.pop(id(child)) for child in node[2]]
            args = [item[0] for item in consumed]
            live -= sum(item[1] for item in consumed)
            budget.prepare(kind, arg, args)
            value = finite(
                function(arg, args, budget)
                if kind == "call"
                else operation(arg, args, budget)
            )
            size = budget.measure(value)
            live += size
            budget.live(live)
            computed[id(node)] = (value, size)
            # Do not retain the previous concatenation in loop-local references.
            del args, consumed, value
        value = computed.pop(id(self.tree))[0]
        if predicate:
            return truthy(value)
        return str(value) if isinstance(value, Word) else value


def finite(value):
    if isinstance(value, float):
        return (
            (int(value) if value.is_integer() else value)
            if math.isfinite(value)
            else None
        )
    return value


def truthy(value):
    return not isinstance(value, Word) and not empty(value) and bool(value)


def text(value, budget=None):
    if isinstance(value, Word):
        return "{}"
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    budget = budget or EvaluationBudget()
    budget.allocation(budget.measure(value))
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    )


def number(value, budget=None):
    if budget is not None:
        budget.spend(len(value) if isinstance(value, str) else 1)
    if value is None or isinstance(value, (bool, dict, list, Word)) or value == "":
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def empty(value):
    return (
        isinstance(value, Word)
        or value is None
        or value == ""
        or value == []
        or value == {}
    )


def equal(left, right, budget):
    budget.spend(
        1
        + (len(left) if isinstance(left, str) else 0)
        + (len(right) if isinstance(right, str) else 0)
    )
    if isinstance(right, Word):
        return isinstance(left, str) and budget.case(left) == str(right)
    if isinstance(left, Word):
        return equal(right, left, budget)
    if isinstance(left, list) and not isinstance(right, list):
        return any(equal(item, right, budget) for item in left if item is not None)
    if isinstance(right, list) and not isinstance(left, list):
        return equal(right, left, budget)
    if isinstance(left, bool) or isinstance(right, bool):
        return budget.case(text(left, budget)) == budget.case(text(right, budget))
    if isinstance(left, (int, float)) or isinstance(right, (int, float)):
        a, b = number(left, budget), number(right, budget)
        return a is not None and b is not None and a == b
    if isinstance(left, (dict, list)) or isinstance(right, (dict, list)):
        return text(left, budget) == text(right, budget)
    return type(left) is type(right) and left == right


def function(name, args, budget):
    budget.spend(len(args))
    value = args[0]
    if name == "coalesce":
        return next((item for item in args if not empty(item)), None)
    if name in ("min", "max"):
        values = [
            number(item, budget) for item in args if number(item, budget) is not None
        ]
        return (min(values) if name == "min" else max(values)) if values else None
    if value is None:
        return None
    if name == "len":
        if isinstance(value, Word):
            return 0
        if isinstance(value, (list, dict)):
            return len(value)
        value = text(value, budget)
        length = len(value)
        for start in range(0, len(value), 4096):
            part = value[start : start + 4096]
            budget.spend(len(part))
            if not part.isascii():
                length += sum(ord(char) > 0xFFFF for char in part)
        return length
    if name in ("lower", "upper"):
        return budget.case(text(value, budget), upper=name == "upper")
    value = number(value, budget)
    if value is None:
        return None
    if name == "abs":
        return abs(value)
    places = number(args[1], budget) if len(args) == 2 else 0
    factor = 10 ** max(0, min(12, int(places or 0)))
    return (
        math.floor(value * factor + 0.5) / factor
        if math.isfinite(value * factor)
        else None
    )


def operation(op, args, budget):
    budget.spend()
    left = args[0]
    if op == "list":
        return args
    if op == "empty":
        return empty(left)
    if op == "not":
        return not truthy(left)
    if op == "neg":
        value = number(left, budget)
        return -value if value is not None else None
    right = args[1]
    if op.startswith("not_"):
        if (
            left is None
            or right is None
            or (op == "not_in" and empty(left) and not isinstance(left, list))
        ):
            return False
        if op == "not_startswith" and isinstance(left, (dict, list, Word)):
            return False
        return not operation(op[4:], args, budget)
    if op in ("and", "or"):
        return (
            truthy(left) and truthy(right)
            if op == "and"
            else truthy(left) or truthy(right)
        )
    if op == "+" and type(left) is str and type(right) is str:
        return left + right
    if op in ("+", "-", "*", "/"):
        a, b = number(left, budget), number(right, budget)
        if a is None or b is None or (op == "/" and b == 0):
            return None
        return {
            "+": operator.add,
            "-": operator.sub,
            "*": operator.mul,
            "/": operator.truediv,
        }[op](a, b)
    if left is None or right is None:
        return False
    if op in ("=", "!="):
        matched = equal(left, right, budget)
        return matched if op == "=" else not matched
    if op == "in":
        if empty(left) and not isinstance(left, list):
            return False
        if isinstance(right, list):
            return any(item is not None and equal(left, item, budget) for item in right)
        return operation("contains", [right, left], budget)
    if op == "contains":
        needle = (
            str(right) if isinstance(right, Word) else budget.case(text(right, budget))
        )
        if isinstance(left, list):
            return any(
                item is not None and budget.case(text(item, budget)) == needle
                for item in left
            )
        return needle in budget.case(text(left, budget))
    if op == "startswith":
        if isinstance(left, (dict, list, Word)):
            return False
        needle = (
            str(right) if isinstance(right, Word) else budget.case(text(right, budget))
        )
        return budget.case(text(left, budget)).startswith(needle)
    if isinstance(left, Word) or isinstance(right, Word):
        return False
    a, b = number(left, budget), number(right, budget)
    if a is None or b is None:
        if not isinstance(left, str) or not isinstance(right, str):
            return False
        a, b = left, right
    return {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}[
        op
    ](a, b)
