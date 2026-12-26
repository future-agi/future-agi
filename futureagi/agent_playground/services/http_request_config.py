"""
Config rules for http_request nodes, shared by node writes and the runner.

Every write path (granular create, granular update, version snapshot) checks
the config against the template's ``config_schema`` here, so bounds such as
``timeout`` and ``retries`` hold for API callers as well as for the form.

A draft node may still be incomplete (a node is added before its URL is
typed), so draft writes check types, bounds and unknown keys but not the
required fields. The runner, and an active version save, check the full
schema.

Credentials are never stored on the node: the auth token and password and
the values of credential headers (Authorization, Cookie, API key headers)
may only be a single ``{{variable}}`` reference, filled from an input port
when the node runs.
"""

from __future__ import annotations

import copy
import re
from typing import Any

import jsonschema
from django.core.exceptions import ValidationError

HTTP_REQUEST_TEMPLATE_NAME = "http_request"

HTTP_VARIABLE_PATTERN = re.compile(r"\{\{\s*(?P<placeholder>.*?)\s*\}\}")
_SINGLE_REFERENCE_PATTERN = re.compile(r"^\s*\{\{\s*[^{}\s][^{}]*?\s*\}\}\s*$")

# Header names whose values are credentials. Compared case-insensitively.
CREDENTIAL_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "api-key",
        "x-auth-token",
    }
)

CREDENTIAL_REFERENCE_ONLY = (
    "Credentials are not stored on the node. Use a {{variable}} reference "
    "for {field} and pass the value in as an input."
)


def _template_schema() -> dict[str, Any]:
    from agent_playground.templates.http_request import HTTP_REQUEST_TEMPLATE

    return HTTP_REQUEST_TEMPLATE["config_schema"]


def _draft_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The template schema without required fields or the URL minimum length."""
    draft = copy.deepcopy(schema)
    draft.pop("required", None)
    draft.get("properties", {}).get("url", {}).pop("minLength", None)
    return draft


def is_credential_reference(value: Any) -> bool:
    """True when ``value`` is empty or exactly one ``{{variable}}`` reference."""
    if value is None or value == "":
        return True
    return isinstance(value, str) and bool(_SINGLE_REFERENCE_PATTERN.match(value))


def _check_credentials(config: dict[str, Any]) -> None:
    auth = config.get("auth")
    if isinstance(auth, dict):
        for key in ("token", "password"):
            if not is_credential_reference(auth.get(key)):
                raise ValidationError(
                    CREDENTIAL_REFERENCE_ONLY.format(field=f"auth.{key}")
                )

    headers = config.get("headers")
    if isinstance(headers, dict):
        for name, value in headers.items():
            if str(name).strip().lower() in CREDENTIAL_HEADER_NAMES:
                if not is_credential_reference(value):
                    raise ValidationError(
                        CREDENTIAL_REFERENCE_ONLY.format(field=f"the {name} header")
                    )


def validate_http_request_config(config: Any, *, complete: bool) -> None:
    """
    Raise ``ValidationError`` unless ``config`` is a valid http_request config.

    Args:
        config: The node config to check.
        complete: Also require the fields a runnable node needs (method, url).
    """
    if not isinstance(config, dict):
        raise ValidationError("Invalid config: config must be an object")
    schema = _template_schema()
    if not complete:
        schema = _draft_schema(schema)
    try:
        jsonschema.validate(instance=config, schema=schema)
    except jsonschema.ValidationError as e:
        location = ".".join(str(part) for part in e.absolute_path)
        prefix = f"Invalid config at '{location}'" if location else "Invalid config"
        raise ValidationError(f"{prefix}: {e.message}") from None
    _check_credentials(config)


def extract_http_variables(config: dict[str, Any]) -> list[str]:
    """Unique ``{{variable}}`` names in the url, headers, auth and body, in order."""
    text_parts: list[str] = []

    url = config.get("url")
    if isinstance(url, str):
        text_parts.append(url)

    headers = config.get("headers") or {}
    if isinstance(headers, dict):
        for value in headers.values():
            if isinstance(value, str):
                text_parts.append(value)

    auth = config.get("auth") or {}
    if isinstance(auth, dict):
        for key in ("token", "username", "password"):
            value = auth.get(key)
            if isinstance(value, str):
                text_parts.append(value)

    def _collect_body(value: Any) -> None:
        if isinstance(value, str):
            text_parts.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                _collect_body(item)
        elif isinstance(value, list):
            for item in value:
                _collect_body(item)

    _collect_body(config.get("body"))

    seen: set[str] = set()
    variables: list[str] = []
    for text in text_parts:
        for match in HTTP_VARIABLE_PATTERN.finditer(text):
            name = match.group("placeholder").strip()
            if name and name not in seen:
                seen.add(name)
                variables.append(name)
    return variables
