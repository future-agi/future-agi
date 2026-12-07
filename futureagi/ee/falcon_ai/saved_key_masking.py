"""Read-time masking of API key values in saved Falcon messages.

Messages saved before ``create_api_key`` stopped returning the full key pair can
still hold the API key and secret key in their ``tool_calls`` entries and in
the assistant text of the same message. These helpers replace those values with
a short prefix whenever saved history is shown to a client or sent to the
model. Stored rows are not changed.
"""

import re

KEY_TOOL_NAMES = frozenset({"create_api_key"})

# Fields of a saved tool call that identify it rather than carry its output.
_KEEP_FIELDS = frozenset({"call_id", "tool_name"})

# Dict keys whose string values are always reduced to a prefix.
_KEY_FIELDS = frozenset({"api_key", "secret_key"})

# OrgApiKey.generate_api_key and generate_secret_key return uuid4().hex.
_GENERATED_KEY = re.compile(r"(?<![0-9A-Fa-f])[0-9a-f]{32}(?![0-9A-Fa-f])")

# A labelled value such as "**API Key:** `...`" or '"secret_key": "..."'.
_LABELLED_KEY = re.compile(
    r"((?:api|secret)[ _-]?key[\s*:|`'\"=]{1,12})([A-Za-z0-9_\-]{16,})",
    re.IGNORECASE,
)

_PREFIX_CHARS = 8


def _prefix(value):
    return f"{value[:_PREFIX_CHARS]}..."


def _mask_generated_keys(text):
    if not isinstance(text, str) or not text:
        return text
    return _GENERATED_KEY.sub(lambda m: _prefix(m.group(0)), text)


def mask_key_text(text):
    """Replace API key and secret key values in ``text`` with a prefix."""
    if not isinstance(text, str) or not text:
        return text
    text = _LABELLED_KEY.sub(lambda m: m.group(1) + _prefix(m.group(2)), text)
    return _mask_generated_keys(text)


def _mask_value(value):
    if isinstance(value, str):
        return mask_key_text(value)
    if isinstance(value, dict):
        masked = {}
        for key, item in value.items():
            if key in _KEY_FIELDS and isinstance(item, str) and item:
                masked[key] = _prefix(item)
            else:
                masked[key] = _mask_value(item)
        return masked
    if isinstance(value, (list, tuple)):
        return [_mask_value(item) for item in value]
    return value


def is_key_tool_call(tool_call):
    return isinstance(tool_call, dict) and tool_call.get("tool_name") in KEY_TOOL_NAMES


def _mask_tool_call(tool_call):
    return {
        key: item if key in _KEEP_FIELDS else _mask_value(item)
        for key, item in tool_call.items()
    }


def mask_message(message):
    """Return ``message`` with saved key values masked.

    Only messages that hold a ``create_api_key`` call are changed; the result
    is a new dict and the input is left as it was.
    """
    if not isinstance(message, dict):
        return message
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list) or not any(
        is_key_tool_call(tc) for tc in tool_calls
    ):
        return message
    masked = dict(message)
    masked["tool_calls"] = [
        _mask_tool_call(tc) if is_key_tool_call(tc) else tc for tc in tool_calls
    ]
    if "content" in masked:
        # Free text from the model: match only the generated key format, so
        # key names and IDs mentioned in the reply stay readable.
        masked["content"] = _mask_generated_keys(masked["content"])
    return masked


def mask_history(messages):
    """Apply :func:`mask_message` to each message of a history list."""
    return [mask_message(message) for message in messages or []]
