"""Ready-to-run code for calling a prompt's run endpoint, one per language."""

import json
from pprint import pformat
from typing import Any

from model_hub.constants import (
    PROMPT_CURL_CODE,
    PROMPT_GO_CODE,
    PROMPT_LANGCHAIN_CODE,
    PROMPT_NODEJS_CODE,
    PROMPT_PYTHON_CODE,
    PROMPT_TYPESCRIPT_CODE,
)


def _json(value: Any, indent: int | None = 4) -> str:
    return json.dumps(value, indent=indent, ensure_ascii=False, default=str)


def render_prompt_sdk_code(
    *, api_url: str, payload: dict[str, Any], model: Any, temperature: Any
) -> dict[str, str]:
    """Return the code for each language, by language name.

    ``payload`` is the request body. Each language gets it as a literal of its
    own: a Python dict, JSON for JavaScript and curl, and a quoted JSON string
    for Go.
    """
    json_payload = _json(payload)
    python_payload = pformat(payload, sort_dicts=False, width=88)
    return {
        "python": PROMPT_PYTHON_CODE.format(api_url=api_url, payload=python_payload),
        "typescript": PROMPT_TYPESCRIPT_CODE.format(
            api_url=api_url, payload=json_payload
        ),
        # The body sits in a single-quoted shell string, where only the single
        # quote itself needs care.
        "curl": PROMPT_CURL_CODE.format(
            api_url=api_url, payload=json_payload.replace("'", "'\\''")
        ),
        "langchain": PROMPT_LANGCHAIN_CODE.format(
            model=_json(model),
            temperature=temperature,
            payload=python_payload,
        ),
        "nodejs": PROMPT_NODEJS_CODE.format(api_url=api_url, payload=json_payload),
        # A JSON string is also a valid Go string literal.
        "go": PROMPT_GO_CODE.format(
            api_url=api_url, payload=_json(_json(payload, indent=None))
        ),
    }
