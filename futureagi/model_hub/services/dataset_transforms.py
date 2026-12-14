"""Closed list of schema transformations applied to rows as they are added.

Mirrors frontend/src/sections/common/Values/transforms.js so the drawer
preview and the server agree. Each transform is idempotent and a transform
never drops a row: a value it cannot interpret is left as it is, and the
schema check that follows stays the only thing that can refuse a row.
"""

import json

from rest_framework.exceptions import ValidationError

TRANSFORM_KINDS = (
    "remove_system_messages",
    "to_openai_messages",
    "to_openai_tools",
    "drop_unknown_fields",
    "trim_whitespace",
)
MAX_TRANSFORMS = 200

_ROLE_MAP = {
    "human": "user",
    "user": "user",
    "customer": "user",
    "caller": "user",
    "ai": "assistant",
    "assistant": "assistant",
    "agent": "assistant",
    "bot": "assistant",
    "gpt": "assistant",
    "system": "system",
    "tool": "tool",
    "function": "tool",
}


def validate_transforms(value):
    """Reject anything but a bounded list of unique known {column, kind} pairs."""
    if not isinstance(value, list) or len(value) > MAX_TRANSFORMS:
        raise ValidationError(
            f"Transformations must be a list of at most {MAX_TRANSFORMS}."
        )
    seen = set()
    clean = []
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"column", "kind"}
            or not isinstance(item["column"], str)
            or not item["column"]
            or len(item["column"]) > 255
        ):
            raise ValidationError("Each transformation needs a column and a kind.")
        if item["kind"] not in TRANSFORM_KINDS:
            raise ValidationError(f"Unknown transformation: {item['kind']!r}.")
        key = (item["column"], item["kind"])
        if key in seen:
            raise ValidationError("A transformation is set twice on one column.")
        seen.add(key)
        clean.append({"column": item["column"], "kind": item["kind"]})
    return clean


def stored_transforms(dataset):
    config = dataset.dataset_config
    schema = config.get("schema") if isinstance(config, dict) else None
    items = schema.get("transforms") if isinstance(schema, dict) else None
    if not isinstance(items, list):
        return []
    return [
        item
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("column"), str)
        and item.get("kind") in TRANSFORM_KINDS
    ]


def _declared_properties(dataset):
    config = dataset.dataset_config
    schema = config.get("schema") if isinstance(config, dict) else None
    declared = schema.get("declared") if isinstance(schema, dict) else None
    props = declared.get("properties") if isinstance(declared, dict) else None
    return props if isinstance(props, dict) else {}


def _unwrap(value):
    """The value as data (JSON text parsed) and how to give it back."""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(("{", "[")):
            try:
                return json.loads(text), lambda data: json.dumps(
                    data, ensure_ascii=False, separators=(",", ":")
                )
            except (ValueError, RecursionError):
                pass
    return value, lambda data: data


def _messages(data):
    """The message list and a function that puts a new list back, or None."""
    if isinstance(data, list):
        return data, lambda items: items
    if isinstance(data, dict):
        for key in ("turns", "messages"):
            if isinstance(data.get(key), list):
                return data[key], lambda items, key=key: {**data, key: items}
    return None


def _role_of(message):
    if not isinstance(message, dict):
        return ""
    for key in ("role", "type", "from", "speaker"):
        if message.get(key) not in (None, ""):
            return str(message[key]).lower()
    return ""


def _openai_message(message):
    if not isinstance(message, dict):
        return message
    raw_role = next(
        (
            message[key]
            for key in ("role", "type", "from", "speaker", "author")
            if message.get(key) is not None
        ),
        None,
    )
    role = _ROLE_MAP.get(
        str(raw_role if raw_role is not None else "").lower(), raw_role
    )
    content = next(
        (
            message[key]
            for key in ("content", "text", "value", "message")
            if message.get(key) is not None
        ),
        "",
    )
    out = {"role": role, "content": content}
    for key in ("tool_calls", "name", "tool_call_id"):
        if message.get(key):
            out[key] = message[key]
    return out


def _remove_system_messages(data, _properties):
    found = _messages(data)
    if found is None:
        return data, 0
    items, put = found
    kept = [item for item in items if _role_of(item) != "system"]
    removed = len(items) - len(kept)
    return (put(kept) if removed else data), removed


def _to_openai_messages(data, _properties):
    found = _messages(data)
    if found is None:
        return data, 0
    items, put = found
    converted = [_openai_message(item) for item in items]
    changed = sum(1 for new, old in zip(converted, items, strict=True) if new != old)
    return (put(converted) if changed else data), changed


def _to_openai_tools(data, _properties):
    if not isinstance(data, list):
        return data, 0
    changed = 0
    out = []
    for tool in data:
        if (
            not isinstance(tool, dict)
            or tool.get("type") == "function"
            or not tool.get("name")
        ):
            out.append(tool)
            continue
        changed += 1
        function = {"name": tool["name"]}
        if tool.get("description"):
            function["description"] = tool["description"]
        parameters = None
        for key in ("parameters", "input_schema", "args"):
            if tool.get(key) is not None:
                parameters = tool[key]
                break
        function["parameters"] = (
            parameters
            if parameters is not None
            else {"type": "object", "properties": {}}
        )
        out.append({"type": "function", "function": function})
    return (out if changed else data), changed


def _drop_unknown_fields(data, column_schema):
    properties = (
        column_schema.get("properties") if isinstance(column_schema, dict) else None
    )
    if not isinstance(properties, dict) or not isinstance(data, dict):
        return data, 0
    dropped = [key for key in data if key not in properties]
    if not dropped:
        return data, 0
    return {key: data[key] for key in data if key in properties}, len(dropped)


def _trim_whitespace(data, _properties):
    if isinstance(data, str):
        trimmed = data.strip()
        return (trimmed, 1) if trimmed != data else (data, 0)
    found = _messages(data)
    if found is None:
        return data, 0
    items, put = found
    changed = 0
    out = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("content"), str):
            trimmed = item["content"].strip()
            if trimmed != item["content"]:
                changed += 1
                item = {**item, "content": trimmed}
        out.append(item)
    return (put(out) if changed else data), changed


_APPLY = {
    "remove_system_messages": _remove_system_messages,
    "to_openai_messages": _to_openai_messages,
    "to_openai_tools": _to_openai_tools,
    "drop_unknown_fields": _drop_unknown_fields,
    "trim_whitespace": _trim_whitespace,
}


def apply_transforms(cells, transforms, properties=None):
    """Return a copy of ``cells`` (column name -> value) with the transforms run.

    Empty and absent cells are skipped; stored text stays text.
    """
    out = dict(cells)
    properties = properties or {}
    for item in transforms:
        name, kind = item["column"], item["kind"]
        value = out.get(name)
        if value is None or value == "" or kind not in _APPLY:
            continue
        data, back = _unwrap(value)
        new, changed = _APPLY[kind](data, properties.get(name))
        if changed:
            out[name] = back(new)
    return out


def transform_added_rows(dataset, rows):
    """Run the dataset's transformations over add-rows payload cells in place."""
    transforms = stored_transforms(dataset)
    if not transforms:
        return
    properties = _declared_properties(dataset)
    for row in rows:
        cells = row.get("cells", [])
        by_name = {cell["column_name"]: cell.get("value") for cell in cells}
        changed = apply_transforms(by_name, transforms, properties)
        for cell in cells:
            name = cell["column_name"]
            if name in changed and changed[name] is not by_name[name]:
                cell["value"] = changed[name]


def transform_imported_frame(dataset, data):
    """Run the dataset's transformations over an imported DataFrame's text cells."""
    transforms = stored_transforms(dataset)
    if not transforms:
        return data
    properties = _declared_properties(dataset)
    wanted = {item["column"] for item in transforms} & set(data.columns)
    if not wanted:
        return data
    data = data.copy()
    for name in wanted:
        active = [item for item in transforms if item["column"] == name]
        data[name] = [
            (
                apply_transforms({name: value}, active, properties)[name]
                if isinstance(value, str)
                else value
            )
            for value in data[name]
        ]
    return data
