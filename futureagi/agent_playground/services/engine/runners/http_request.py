"""
HTTP Request Runner for Graph Execution Engine.

This runner executes http_request nodes by making an HTTP call to an external
API using the node's config (method, url, headers, body, auth, timeout,
retries). Template variables in the URL, headers, auth and body are resolved
from input ports using the same {{variable}} / dot-notation resolution as the
llm_prompt runner.

Security:
    - The request goes through ``tfc.utils.ssrf_guard.safe_fetch``: the
      address that is checked is the address connected to, so a host name
      that answers a public address and then an internal one cannot reach
      the internal one. Private, loopback, link-local, reserved and cloud
      metadata addresses and internal host names are refused.
    - Redirects are not followed; a 3xx comes back as the response.
    - The response body is read as a stream and cut at 5 MiB, so a large
      response never sits in memory whole.
    - The config is checked against the template schema before the request,
      and timeout/retries are clamped to the schema bounds.

Output:
    - response: dict with keys:
        - status_code: int
        - headers: dict
        - body: parsed JSON (dict/list) when the response is JSON,
                otherwise the raw text string. Only 2xx responses carry a
                body; other statuses return an empty body.
"""

import base64
import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError

from agent_playground.services.engine.node_runner import BaseNodeRunner, register_runner
from agent_playground.services.engine.utils.json_path import resolve_variable
from agent_playground.services.http_request_config import (
    validate_http_request_config,
)
from tfc.utils.ssrf_guard import SsrfBlocked, safe_fetch
from tfc.utils.ssrf_httpx import refuse_internal_name

_PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*(?P<placeholder>.*?)\s*\}\}")

_MAX_RESPONSE_BYTES = 5 * 1024 * 1024

_ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
# Only requests that are safe to send twice are retried.
_RETRYABLE_METHODS = {"GET", "PUT", "DELETE"}

_DEFAULT_TIMEOUT_SECONDS = 30
_MIN_TIMEOUT_SECONDS = 1
_MAX_TIMEOUT_SECONDS = 300
_MAX_RETRIES = 5
_RETRY_BACKOFF_SECONDS = 0.5
_MAX_RETRY_BACKOFF_SECONDS = 4.0

# Set by the transport for the address that is connected to; a user value
# would override the pinned Host or desync the body framing.
_TRANSPORT_HEADERS = frozenset(
    {"host", "content-length", "transfer-encoding", "connection"}
)

_BLOCKED_MESSAGE = (
    "Blocked request: the URL must be an http(s) URL on a public address."
)


class SSRFError(ValueError):
    """Raised when a request targets a blocked network address."""


def interpolate_template(text: str, inputs: dict[str, Any]) -> str:
    """
    Replace {{variable}} placeholders in a string with resolved input values.

    Uses the same resolution logic as the llm_prompt runner (dot notation,
    global variable fallback).

    Raises:
        ValueError: If a placeholder cannot be resolved.
    """

    def _replace(match: re.Match) -> str:
        variable_name = match.group("placeholder")
        value = resolve_variable(variable_name, inputs)
        if isinstance(value, (dict, list)):
            return json.dumps(value)
        return str(value)

    return _PLACEHOLDER_PATTERN.sub(_replace, text)


def interpolate_structure(value: Any, inputs: dict[str, Any]) -> Any:
    """
    Recursively interpolate {{variable}} placeholders in strings nested
    inside dicts and lists.
    """
    if isinstance(value, str):
        return interpolate_template(value, inputs)
    if isinstance(value, dict):
        return {k: interpolate_structure(v, inputs) for k, v in value.items()}
    if isinstance(value, list):
        return [interpolate_structure(item, inputs) for item in value]
    return value


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(low, min(high, int(value)))


def _encode_body(body: Any, headers: dict[str, str]) -> bytes | None:
    if body is None or body == "":
        return None
    if isinstance(body, (dict, list)):
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
        return json.dumps(body).encode("utf-8")
    return str(body).encode("utf-8")


class HttpRequestRunner(BaseNodeRunner):
    """
    Runner for http_request template nodes.

    Reads method/url/headers/body/auth/timeout/retries from node config,
    interpolates input variables, performs the request through the pinned
    SSRF guard, and returns the parsed response.
    """

    def is_repeat_safe(self, config: dict) -> bool:
        # The methods the runner itself repeats on a failed request.
        method = config.get("method")
        return isinstance(method, str) and method.upper() in _RETRYABLE_METHODS

    def run(
        self,
        config: dict[str, Any],
        inputs: dict[str, Any],
        execution_context: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Execute an HTTP request.

        Args:
            config: Node config with method, url, headers, body, auth,
                    timeout, retries.
            inputs: Input port values used to fill {{variable}} placeholders.
            execution_context: Execution-level context (unused).

        Returns:
            Dict with "response" key containing status_code, headers, body.

        Raises:
            ValueError: If config is invalid or a variable cannot be resolved.
            SSRFError: If the URL targets a blocked address.
            RuntimeError: If the request fails after its retries.
        """
        try:
            validate_http_request_config(config, complete=True)
        except ValidationError as e:
            raise ValueError("; ".join(e.messages)) from None

        method = config["method"].upper()
        if method not in _ALLOWED_METHODS:
            raise ValueError(f"Unsupported HTTP method '{method}'")

        url = interpolate_template(config["url"], inputs)

        headers: dict[str, str] = {}
        for key, value in (config.get("headers") or {}).items():
            if str(key).strip().lower() in _TRANSPORT_HEADERS:
                continue
            headers[key] = interpolate_template(str(value), inputs)

        auth = config.get("auth") or {}
        auth_type = auth.get("type", "none")
        if auth_type == "bearer":
            token = interpolate_template(auth.get("token", ""), inputs)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        elif auth_type == "basic":
            username = interpolate_template(auth.get("username", ""), inputs)
            password = interpolate_template(auth.get("password", ""), inputs)
            credentials = base64.b64encode(f"{username}:{password}".encode()).decode(
                "ascii"
            )
            headers["Authorization"] = f"Basic {credentials}"

        body = config.get("body")
        request_body = None
        if body is not None:
            request_body = _encode_body(interpolate_structure(body, inputs), headers)

        timeout = _clamp_int(
            config.get("timeout"),
            _MIN_TIMEOUT_SECONDS,
            _MAX_TIMEOUT_SECONDS,
            _DEFAULT_TIMEOUT_SECONDS,
        )
        retries = _clamp_int(config.get("retries"), 0, _MAX_RETRIES, 0)
        if method not in _RETRYABLE_METHODS:
            retries = 0

        try:
            refuse_internal_name(urlsplit(url).hostname or "")
        except (SsrfBlocked, ValueError):
            raise SSRFError(_BLOCKED_MESSAGE) from None

        last_error = "request failed"
        for attempt in range(retries + 1):
            try:
                response = safe_fetch(
                    url,
                    method=method,
                    headers=headers,
                    body=request_body,
                    timeout=timeout,
                    total_timeout=timeout,
                    max_bytes=_MAX_RESPONSE_BYTES,
                    truncate_at_max_bytes=True,
                    follow_redirects=False,
                )
                return self._build_response(response)
            except SsrfBlocked:
                raise SSRFError(_BLOCKED_MESSAGE) from None
            except TimeoutError:
                last_error = f"timed out after {timeout}s"
            except ValueError as e:
                last_error = str(e) or "request failed"
            if attempt < retries:
                time.sleep(
                    min(
                        _RETRY_BACKOFF_SECONDS * (2**attempt),
                        _MAX_RETRY_BACKOFF_SECONDS,
                    )
                )

        raise RuntimeError(f"HTTP request failed: {last_error}")

    def _build_response(self, response: Any) -> dict[str, Any]:
        content = response.content[:_MAX_RESPONSE_BYTES]
        content_type = response.headers.get("Content-Type", "")

        body: Any
        if "json" in content_type.lower():
            try:
                body = json.loads(content)
            except (json.JSONDecodeError, UnicodeDecodeError):
                body = content.decode("utf-8", errors="replace")
        else:
            text = content.decode("utf-8", errors="replace")
            try:
                body = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                body = text

        return {
            "response": {
                "status_code": response.status_code,
                "headers": dict(response.headers),
                "body": body,
            }
        }


register_runner("http_request", HttpRequestRunner())
