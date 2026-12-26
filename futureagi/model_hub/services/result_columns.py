"""Dataset-owned definitions and one evaluator shared by results and previews."""

import ast
import json
import re
from copy import deepcopy
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from model_hub.models.result_columns import DatasetResultColumns
from model_hub.services.result_column_expressions import (
    EvaluationBudget,
    EvaluationLimit,
    evaluate,
    fields,
    invalid,
    parse,
)
from model_hub.services.results_catalog import ResultsReadError, live_runs
from model_hub.utils.workspace_scope import scoped_dataset_queryset

PATH = re.compile(
    r"""(?:^|\.)([A-Za-z_][A-Za-z_0-9]*|\d+)|\[(\d+|\*|"(?:\\.|[^"\\])*"|"""
    r"'(?:\\.|[^'\\])*')\]"
)
ROOTS = {
    "input",
    "expected",
    "metadata",
    "output",
    "row",
    "id",
    "status",
    "latency_ms",
    "cost_usd",
    "tokens",
}


def path_parts(text):
    parts, end = [], 0
    for match in PATH.finditer(text):
        if match.start() != end:
            invalid(f"“{text}” is not a path.")
        token = match[1] or match[2]
        try:
            parts.append(ast.literal_eval(token) if token[0] in "\"'" else token)
        except (ValueError, SyntaxError):
            invalid(f"“{text}” is not a path.")
        end = match.end()
    if not parts or end != len(text) or len(parts) > 32:
        invalid(f"“{text}” is not a path.")
    return parts


def at(value, parts):
    if not parts:
        return value
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    key, *rest = parts
    if key == "*" and isinstance(value, list):
        return [at(v, rest) for v in value]
    if isinstance(value, dict):
        return at(value.get(key), rest)
    if isinstance(value, list) and str(key).isdigit() and int(key) < len(value):
        return at(value[int(key)], rest)
    return None


def definitions(dataset):
    if dataset is None:
        return []
    if not hasattr(dataset, "_retained_columns"):
        dataset._retained_columns = (
            DatasetResultColumns.objects.filter(dataset_id=dataset.pk)
            .values_list("columns", flat=True)
            .first()
            or []
        )
    return deepcopy(dataset._retained_columns)


def compiled(defs, names=(), wanted=None):
    by_name = {d["name"]: d for d in defs}
    trees, visiting = {}, set()

    def visit(name):
        if name in visiting:
            invalid(f"Custom column “{name}” refers to itself.")
        if len(visiting) >= 8:
            invalid("Custom column dependencies are too deeply nested.")
        if name in trees:
            return
        visiting.add(name)
        definition = by_name[name]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,63}", name):
            invalid("Name it with letters, digits and _ (starting with a letter or _).")
        tree = (
            ("field", path_parts(definition.get("path", "")))
            if (definition["kind"] == "path")
            else parse(definition.get("expr", ""))
        )
        for parts in fields(tree) if definition["kind"] == "expression" else []:
            root = parts[0]
            custom = parts[1] if root == "col" and len(parts) == 2 else root
            if root == "col" or (root in by_name and root not in ROOTS):
                if custom not in by_name:
                    invalid(f"Unknown field “{'.'.join(parts)}”.")
                visit(custom)
            elif root not in ROOTS and root not in names:
                invalid(f"Unknown field “{'.'.join(parts)}”.")
        trees[name] = tree
        visiting.remove(name)

    for name in by_name if wanted is None else wanted:
        visit(name)
    return trees


def evaluation_cells(defs, trees, chosen, runs):
    """Unique requested/dependency cells per example, at their actual scope."""
    by_name = {d["name"]: d for d in defs}
    cells = set()

    def visit(name, target):
        definition = by_name[name]
        if definition["applies_to"] == "row":
            target = "row"
        key = (name, target)
        if key in cells:
            return
        cells.add(key)
        if definition["kind"] == "expression" and name in trees:
            for parts in fields(trees[name]):
                root = parts[0]
                custom = parts[1] if root == "col" and len(parts) == 2 else root
                if custom in by_name and (root == "col" or root not in ROOTS):
                    visit(custom, target)

    for definition in chosen:
        for target in ["row"] if definition["applies_to"] == "row" else runs:
            visit(definition["name"], target)
    return len(cells)


def row_reader(row, target, defs, trees, budget=None, cache=None):
    by_name = {d["name"]: d for d in defs}
    cache = {} if cache is None else cache
    budget = budget or EvaluationBudget()
    expected = row["expected"].get("value")
    primary = row["expected"].get("primary")
    cell = row["results"].get(target, {})
    roots = {
        "input": row["inputs"],
        "expected": expected,
        "metadata": row["metadata"],
        "row": row["row_order"] + 1,
        "id": row["example_id"],
        **{
            k: cell.get(k)
            for k in ROOTS
            if k not in {"input", "expected", "metadata", "row", "id"}
        },
    }

    def read(parts):
        root = parts[0]
        name = parts[1] if root == "col" and len(parts) == 2 else root
        if name in by_name and (root == "col" or root not in ROOTS):
            definition = by_name[name]
            scope = "row" if definition["applies_to"] == "row" else target
            key = (name, scope)
            if key not in cache:
                if scope != target:
                    cache[key] = row_reader(
                        row,
                        scope,
                        defs,
                        trees,
                        budget,
                        cache,
                    )(["col", name])
                elif definition["kind"] == "path":
                    parts = trees[name][1]
                    cache[key] = captured(parts)
                else:
                    cache[key] = evaluate(trees[name], read, budget)
            return budget.check(cache[key])
        return captured(parts)

    def captured(parts):
        root = parts[0]
        if root == "expected" and len(parts) == 1 and isinstance(expected, dict):
            return expected.get(primary or next(iter(expected), None))
        if root == "input" and len(parts) == 1 and isinstance(row["inputs"], dict):
            return row["inputs"].get("input", row["inputs"])
        if root in roots:
            return at(roots[root], parts[1:])
        # Input aliases win by name, even when their value is null.
        inputs = row["inputs"]
        source = inputs if isinstance(inputs, dict) and root in inputs else expected
        return at(source, parts)

    return read


def field_names(selection):
    """Use the same captured names as the wire response, never live columns."""
    if not hasattr(selection, "_column_names"):
        names = set()
        for row in selection.rows:
            for value in (row["inputs"], row["expected"].get("value")):
                if isinstance(value, dict):
                    names.update(value)
            if row["expected"].get("primary"):
                names.add(row["expected"]["primary"])
        selection._column_names = names
    return selection._column_names


def column_values(selection, defs=None, wanted=None, *, rows=None):
    rows = selection.rows if rows is None else rows
    defs = definitions(selection.dataset) if defs is None else defs
    chosen = [d for d in defs if not wanted or d["id"] in wanted or d["name"] in wanted]
    result = {
        "columns": deepcopy(chosen),
        "example_ids": [],
        "row_orders": {},
        "values": {},
        "cell_errors": {},
        "errors": {},
    }
    runs = [str(run.id) for run in selection.runs]
    projected = sum(1 if d["applies_to"] == "row" else len(runs) for d in chosen)
    if len(rows) * projected > 200000:
        raise ResultsReadError("Custom column projection exceeds 200000 cells.", 503)
    try:
        trees = compiled(defs, field_names(selection), [d["name"] for d in chosen])
    except ResultsReadError as exc:
        trees = {}
        result["errors"] = {d["id"]: str(exc) for d in chosen}
    if len(rows) * evaluation_cells(defs, trees, chosen, runs) > 200000:
        raise ResultsReadError("Custom column evaluation exceeds 200000 cells.", 503)
    seen = {d["id"]: [] for d in chosen}
    for row in rows:
        eid = row["example_id"]
        result["example_ids"].append(eid)
        result["row_orders"][eid] = row["row_order"]
        cache = {}
        readers = {
            target: row_reader(row, target, defs, trees, cache=cache)
            for target in ["row", *runs]
        }
        for definition in chosen:
            cid = definition["id"]
            targets = ["row"] if definition["applies_to"] == "row" else runs
            for target in targets:
                error, value = result["errors"].get(cid), None
                if not error:
                    try:
                        value = readers[target](["col", definition["name"]])
                        json.dumps(value, allow_nan=False)
                        if value is None and definition["kind"] == "path":
                            error = f"No value at {definition['path']}."
                    except EvaluationLimit as exc:
                        value, error = None, str(exc)
                    except (ArithmeticError, TypeError, ValueError, AttributeError):
                        value, error = None, "The expression could not be computed."
                result["values"].setdefault(eid, {}).setdefault(target, {})[cid] = value
                if error:
                    result["cell_errors"].setdefault(eid, {}).setdefault(target, {})[
                        cid
                    ] = error
                if value is not None:
                    seen[cid].append(value)
    for definition in result["columns"]:
        values = seen[definition["id"]]
        definition["type"] = (
            "boolean"
            if values and all(type(v) is bool for v in values)
            else "number"
            if values and all(type(v) in (int, float) for v in values)
            else "text"
        )
    return result


def attach_columns(selection, rows):
    """Project only requested rows, in bounded batches after pagination."""
    if not definitions(selection.dataset):
        return
    for start in range(0, len(rows), 100):
        batch = rows[start : start + 100]
        values = column_values(selection, rows=batch)
        for row in batch:
            eid = row["example_id"]
            for target, custom in values["values"].get(eid, {}).items():
                into = row if target == "row" else row["results"][target]
                into["custom"] = custom
                into["custom_errors"] = (
                    values["cell_errors"]
                    .get(eid, {})
                    .get(
                        target,
                        {},
                    )
                )


def expression_predicate(selection, text):
    defs = definitions(selection.dataset)
    probe = {
        "name": "__filter__",
        "kind": "expression",
        "expr": text,
        "applies_to": "run",
    }
    name = probe["name"]
    while any(d["name"] == name for d in defs):
        name += "_"
    probe["name"] = name
    trees = compiled([*defs, probe], field_names(selection), [name])
    targets = [str(run.id) for run in selection.runs]
    if len(targets) >= 2:
        targets = [rid for rid in targets if rid != selection.baseline_run_id]

    def matches(row):
        for target in targets or ["row"]:
            try:
                budget = EvaluationBudget()
                read = row_reader(row, target, defs, trees, budget)
                if evaluate(trees[name], read, budget):
                    return True
            except (ArithmeticError, TypeError, ValueError, AttributeError):
                continue
        return False

    return matches


def custom_sorted(rows, selection, sort):
    _, cid, target, direction = sort.split(":")
    definition = next(
        (d for d in definitions(selection.dataset) if d["id"] == cid),
        None,
    )
    if not definition or direction not in ("asc", "desc"):
        invalid("Unknown custom column sort.")
    targets = (
        ["row"]
        if definition["applies_to"] == "row"
        else [str(run.id) for run in selection.runs]
    )
    if target not in targets:
        invalid("The sort target is not in this selection.")

    # Only an explicitly requested custom sort evaluates the population.
    values = column_values(selection, wanted={cid}, rows=rows)["values"]

    def value(row):
        return values.get(row["example_id"], {}).get(target, {}).get(cid)

    def rank(row):
        v = value(row)
        return (0, v) if type(v) in (int, float, bool) else (1, str(v))

    known = [row for row in rows if value(row) is not None]
    return sorted(known, key=rank, reverse=direction == "desc") + [
        row for row in rows if value(row) is None
    ]


@transaction.atomic
def replace_columns(request, dataset_id, defs):
    dataset = (
        scoped_dataset_queryset(request)
        .select_for_update(of=("self",))
        .filter(pk=dataset_id)
        .first()
    )
    if dataset is None:
        raise ResultsReadError("Dataset not found", 404)
    workspace = getattr(request, "workspace", None)
    if workspace is None or not request.user.can_write_to_workspace(workspace):
        raise ResultsReadError("Viewers can look at columns but not change them.", 403)
    before = {d["id"]: d for d in definitions(dataset)}
    now = timezone.now().isoformat()
    for definition in defs:
        previous = before.get(definition.get("id"), {})
        definition.update(
            id=previous.get("id", str(uuid4())),
            created_by=previous.get("created_by", str(request.user.pk)),
            created_at=previous.get("created_at", now),
        )
    latest = live_runs(dataset).order_by("-created_at", "-id").first()
    if latest and defs:
        from model_hub.services.results_selection import _select_population

        selection = _select_population(dataset, [str(latest.id)], None, {})
        compiled(defs, field_names(selection))
        defs = column_values(selection, defs)["columns"]
    else:
        compiled(defs)
    defs.sort(key=lambda d: d["created_at"])
    DatasetResultColumns.objects.update_or_create(
        dataset=dataset,
        defaults={"columns": defs},
    )
    return {"columns": defs}
