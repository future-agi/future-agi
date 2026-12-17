import json

from jsonschema import Draft202012Validator
from rest_framework.exceptions import ValidationError

from model_hub.services.dataset_schema import rejecting_schema, typed_value


def transform_cells(values, columns, schema):
    names = {column.name: key for key, column in columns.items()}
    roles = {
        **dict.fromkeys(("human", "customer", "caller"), "user"),
        **dict.fromkeys(("ai", "agent", "bot", "gpt"), "assistant"),
        "function": "tool",
    }
    for transform in schema.get("transforms", []):
        key, kind = names.get(transform.get("column")), transform.get("kind")
        raw = values.get(key)
        if raw is None or raw == "":
            continue
        value, encoded = raw, False
        if isinstance(raw, str) and raw.strip().startswith(("{", "[")):
            try:
                value, encoded = json.loads(raw), True
            except ValueError:
                pass
        original = value
        wrapper = next(
            (
                name
                for name in ("turns", "messages")
                if isinstance(value, dict) and isinstance(value.get(name), list)
            ),
            None,
        )
        messages = value.get(wrapper) if wrapper else value
        if kind == "trim_whitespace":
            if isinstance(value, str):
                value = value.strip()
            elif isinstance(messages, list):
                messages = [
                    {**m, "content": m["content"].strip()}
                    if isinstance(m, dict) and isinstance(m.get("content"), str)
                    else m
                    for m in messages
                ]
                value = {**value, wrapper: messages} if wrapper else messages
        elif kind in {"remove_system_messages", "to_openai_messages"}:
            if not isinstance(messages, list):
                continue
            converted = []
            for message in messages:
                if not isinstance(message, dict):
                    converted.append(message)
                    continue
                role = next(
                    (
                        message[k]
                        for k in (
                            "role",
                            "type",
                            "from",
                            "speaker",
                            "author",
                        )
                        if message.get(k) is not None
                    ),
                    None,
                )
                if kind == "remove_system_messages":
                    if str(role or "").lower() != "system":
                        converted.append(message)
                else:
                    content = next(
                        (
                            message[k]
                            for k in ("content", "text", "value", "message")
                            if message.get(k) is not None
                        ),
                        "",
                    )
                    converted.append(
                        {
                            **(
                                {"role": roles.get(str(role).lower(), role)}
                                if role is not None
                                else {}
                            ),
                            "content": content,
                            **{
                                k: message[k]
                                for k in (
                                    "tool_calls",
                                    "name",
                                    "tool_call_id",
                                )
                                if message.get(k)
                            },
                        }
                    )
            if converted != messages:
                value = (
                    {**value, wrapper: converted}
                    if wrapper and kind == "remove_system_messages"
                    else converted
                )
        elif kind == "to_openai_tools" and isinstance(value, list):
            value = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        **(
                            {"description": tool["description"]}
                            if tool.get("description")
                            else {}
                        ),
                        "parameters": next(
                            (
                                tool[k]
                                for k in (
                                    "parameters",
                                    "input_schema",
                                    "args",
                                )
                                if tool.get(k) is not None
                            ),
                            {"type": "object", "properties": {}},
                        ),
                    },
                }
                if isinstance(tool, dict)
                and tool.get("name")
                and tool.get("type") != "function"
                else tool
                for tool in value
            ]
        elif kind == "drop_unknown_fields" and isinstance(value, dict):
            properties = (
                schema.get("declared", {})
                .get("properties", {})
                .get(
                    columns[key].name,
                    {},
                )
                .get("properties")
            )
            if isinstance(properties, dict):
                value = {k: v for k, v in value.items() if k in properties}
        if value != original:
            values[key] = json.dumps(value, ensure_ascii=False) if encoded else value


def schema_violations(dataset, rows, columns, touched, row_id_map):
    schema = rejecting_schema(dataset)
    if not schema:
        return []
    validator, violations = Draft202012Validator(schema), []
    temporary = {value: key for key, value in row_id_map.items()}
    names = {column.name: key for key, column in columns.items()}
    for row_id, changed in touched.items():
        if row_id not in rows:
            continue
        row, values, issues = rows[row_id], {}, []
        for key, value in row["values"].items():
            column = columns[key]
            try:
                values[column.name] = typed_value(value, column.data_type)
            except ValidationError as exc:
                issues.append(((column.name,), str(exc.detail[0])))  # type: ignore[index]
        for error in validator.iter_errors(values):
            path = tuple(error.absolute_path)
            if error.validator == "required":
                issues.extend(
                    ((*path, name), "Required field is missing")
                    for name in error.validator_value
                    if name not in error.instance
                )
            elif error.validator == "additionalProperties":
                extras = set(error.instance) - error.schema.get("properties", {}).keys()
                issues.extend(((*path, name), error.message) for name in sorted(extras))
            else:
                issues.append((path, error.message))
        # required emits an error per missing property; don't duplicate issues.
        for path, message in dict.fromkeys(issues):
            name = path[0] if path else ""
            key = names.get(name)
            if changed is not None and path and key not in changed:
                continue
            identity = (
                {"temp_id": temporary.get(row_id)}
                if row_id in temporary
                else {"row_id": row_id}
            )
            violations.append(
                {
                    **identity,
                    "row_label": "New row"
                    if row_id in temporary
                    else f"Row {row['order'] + 1}",
                    "column": name,
                    "column_id": key,
                    "path": ".".join(map(str, path)),
                    "message": message,
                }
            )
    return violations
