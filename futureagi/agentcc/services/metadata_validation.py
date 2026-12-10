"""Caller metadata validation; mirrored by the gateway with shared parity fixtures."""


def validate_metadata(properties, schemas):
    errors = []
    for schema in sorted(schemas, key=lambda s: s["name"]):
        name = schema["name"]
        value = properties.get(name)
        empty = value is None or (isinstance(value, str) and not value.strip())
        if schema["required"] and (name not in properties or empty):
            errors.append(f"Missing required property: {name}")
            continue
        if name not in properties:
            continue
        kind = schema["property_type"]
        if kind == "string" and not isinstance(value, str):
            errors.append(f"Property '{name}' must be a string")
        elif kind == "number" and (
            isinstance(value, bool) or not isinstance(value, (int, float))
        ):
            errors.append(f"Property '{name}' must be a number")
        elif kind == "boolean" and not isinstance(value, bool):
            errors.append(f"Property '{name}' must be a boolean")
        elif kind == "enum" and schema.get("allowed_values"):
            if not any(
                _same_value(value, candidate) for candidate in schema["allowed_values"]
            ):
                errors.append(f"Property '{name}' must match an allowed value")
    return errors


def _same_value(value, candidate):
    # JSON booleans must not compare equal to numeric 0/1.
    if isinstance(value, bool) or isinstance(candidate, bool):
        return type(value) is type(candidate) and value == candidate
    return value == candidate
