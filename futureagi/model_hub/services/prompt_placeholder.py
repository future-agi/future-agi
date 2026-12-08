"""Pure validation and conversion of prompt placeholder bindings."""


class PlaceholderValidationError(ValueError):
    """Invalid placeholder data; messages must not contain submitted values."""


_MEDIA_NAME_FIELDS = {
    "audio_url": "audio_name",
    "pdf_url": "pdf_name",
    "image_url": "image_name",
}


def _nonempty_bindings(bindings):
    if bindings is None or bindings == [] or bindings == "":
        return
    if not isinstance(bindings, dict):
        raise PlaceholderValidationError("Nonempty placeholders must be an object")
    for name, messages in bindings.items():
        if isinstance(messages, (str, list, dict)) and not messages:
            continue
        yield name, messages


def stored_binding_map(bindings):
    """Read named entries in old rows, including legacy lists of [name, value]."""
    if isinstance(bindings, dict):
        return bindings
    if isinstance(bindings, list):
        return {
            pair[0]: pair[1]
            for pair in bindings
            if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
        }
    return {}


def _same_json_value(left, right):
    # JSON has one number type; Python also considers booleans numbers.
    left_type = type(left)
    if left_type in (int, float):
        return type(right) in (int, float) and left == right
    if left_type is not type(right):
        return False
    if left_type is list:
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right, strict=True)
        )
    if left_type is dict:
        return left.keys() == right.keys() and all(
            _same_json_value(value, right[key]) for key, value in left.items()
        )
    return left is None or (left_type in (bool, str) and left == right)


def _validate_messages(messages):
    if not isinstance(messages, list):
        raise PlaceholderValidationError("Each placeholder binding must be a list")
    for message in messages:
        if not isinstance(message, dict):
            raise PlaceholderValidationError(
                "Each placeholder message must be an object"
            )
        kind = message.get("type")
        text = message.get("message")
        if kind == "text":
            if not isinstance(text, str) or not text:
                raise PlaceholderValidationError(
                    "Message content is required for text type"
                )
            continue
        if not isinstance(kind, str) or kind not in _MEDIA_NAME_FIELDS:
            raise PlaceholderValidationError("Invalid message type")
        for field in ("file_url", "file_name"):
            value = message.get(field)
            if not isinstance(value, str) or not value:
                raise PlaceholderValidationError(
                    "Media file_url and file_name must be nonempty strings"
                )
        if text is not None and not isinstance(text, str):
            raise PlaceholderValidationError("Media message must be a string or null")


def validate_placeholder_bindings(bindings, stored_maps=()):
    """Workbench autosave can echo a value from any live version, not just its target."""
    for name, messages in _nonempty_bindings(bindings):
        if any(
            name in stored and _same_json_value(messages, stored[name])
            for stored in stored_maps
        ):
            continue
        # Parse only for validation. Persist the request value, including extra keys.
        validate_and_parse_placeholder(messages)


def validate_and_parse_placeholder(messages):
    _validate_messages(messages)
    parsed = []
    for message in messages:
        kind = message["type"]
        content = []
        if kind != "text":
            name = message["file_name"]
            media = {"url": message["file_url"], _MEDIA_NAME_FIELDS[kind]: name}
            if kind == "pdf_url":
                media["file_name"] = name
            content.append({"type": kind, kind: media})
        if message.get("message"):
            content.append({"type": "text", "text": message["message"]})
        parsed.append({"role": "user", "content": content})
    return parsed


def parse_placeholder_bindings(bindings):
    return [
        message
        for _, messages in _nonempty_bindings(bindings)
        for message in validate_and_parse_placeholder(messages)
    ]
