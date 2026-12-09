"""Scalar row predicates; nested-leaf semantics are deliberately separate."""

import json
import operator
from datetime import UTC, datetime
from types import SimpleNamespace

from rest_framework.exceptions import ValidationError

from model_hub.services.dataset_failed_filters import (
    _nested_decimal,
    _nested_matches,
    _nested_values,
    nested_filter_path,
)
from model_hub.services.dataset_splits import validate_split_filter


def scalar_value(value, kind):
    if value is None or value == "":
        return None
    if kind == "number":
        return _nested_decimal(value)
    if kind == "datetime":
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    if kind == "boolean":
        return {"true": True, "false": False}.get(str(value).lower())
    if kind == "array":
        try:
            value = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            return None
        return value if isinstance(value, list) else None
    return str(value).casefold()


def scalar_matches(value, config):
    kind, op = config["filter_type"], config["filter_op"]
    value = scalar_value(value, kind)
    if op in {"is_null", "is_not_null"}:
        return (value is None) == (op == "is_null")
    if value is None:
        return False
    negative = op.startswith("not_")
    op = op.removeprefix("not_")
    expected = config.get("filter_value")
    if kind == "array":
        needles = expected if isinstance(expected, list) else [expected]
        hit = any(type(v) is type(n) and v == n for v in value for n in needles)
    elif op == "between":
        low, high = [scalar_value(v, kind) for v in expected]
        hit = (low is None or low <= value) and (high is None or value <= high)
    elif op == "in":
        hit = value in [scalar_value(v, kind) for v in expected]
    else:
        expected = scalar_value(expected, kind)
        compare = {
            "equals": operator.eq,
            "greater_than": operator.gt,
            "greater_than_or_equal": operator.ge,
            "less_than": operator.lt,
            "less_than_or_equal": operator.le,
            "contains": lambda v, n: n in v,
            "starts_with": str.startswith,
            "ends_with": str.endswith,
        }[op]
        hit = expected is not None and compare(value, expected)
    return not hit if negative else hit


def filter_snapshot_rows(records, filters, columns, deadline):
    column_map = {str(c["id"]): SimpleNamespace(**c) for c in columns}
    include_archived = any(f["column_id"] == "system:status" for f in filters)
    for _row in records:
        deadline.checkpoint()
    records = [r for r in records if include_archived or r["status"] != "archived"]
    for item in filters:
        key, config = item["column_id"], item["filter_config"]
        parsed = nested_filter_path(item, column_map)
        if key == "system:splits":
            validate_split_filter(config)
        elif (
            key not in column_map
            and not parsed
            and key
            not in {
                "system:status",
                "system:row_ids",
                "system:source_kind",
                "system:source_project",
            }
        ):
            raise ValidationError({"filters": "Unknown snapshot column."})
        matched = []
        for row in records:
            deadline.checkpoint()
            try:
                if key == "system:splits":
                    selected = config["filter_value"]
                    hit = bool(set(row["splits"]) & set(selected)) or (
                        not row["splits"] and "__none__" in selected
                    )
                elif parsed:
                    raw = row["values"].get(parsed[0])
                    raw = raw if isinstance(raw, str) else json.dumps(raw)
                    hit = _nested_matches(_nested_values(raw, parsed[1]), config)
                    hit = hit != (config["filter_op"] == "is_null")
                else:
                    source = row["metadata"].get("source") or {}
                    source = source if isinstance(source, dict) else {}
                    kind = source.get("kind") or {
                        "trace": "trace",
                        "session": "session",
                        "upload": "file",
                        "file": "file",
                        "experiment": "experiment",
                        "queue": "queue",
                        "simulation": "simulation",
                    }.get(source.get("type"))
                    value = {
                        "system:row_ids": row["row_id"],
                        "system:status": row["status"],
                        "system:source_kind": kind,
                        "system:source_project": source.get("project_id"),
                    }.get(key, row["values"].get(key))
                    hit = scalar_matches(value, config)
            except (KeyError, TypeError, ValueError) as err:
                raise ValidationError(
                    {"filters": "Unsupported snapshot filter."}
                ) from err
            if hit:
                matched.append(row)
        records = matched
    return records
