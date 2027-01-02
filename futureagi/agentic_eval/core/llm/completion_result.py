import json
import re

import httpx


class EmptyCompletionError(ValueError):
    def __init__(self, *, from_fallback: bool = False):
        super().__init__("Empty response from model")
        # True when a fallback model replied empty, not the selected judge.
        self.from_fallback = from_fallback


class ProviderRequestRefusalError(ValueError):
    """Provider refused the LLM request (typically HTTP 4xx validation/auth/rate).

    Carries a concise, credential-sanitized refusal message that can be shown
    on failed evaluation cells so users know why the provider rejected the call.
    """

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


_SECRET_PATTERNS = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+=]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(Authorization\s*[:=]\s*)[^\s,;]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "[REDACTED]"),
    (re.compile(r"\bgsk_[A-Za-z0-9_\-]{8,}"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_\-]{12,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[A-Z0-9]{12,}"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}"), "[REDACTED]"),
    (re.compile(r"\bxox[abpr]-[A-Za-z0-9\-]+"), "[REDACTED]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+)?"),
        "[REDACTED]",
    ),
    (
        re.compile(
            r"((?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?)[^\s'\"`,;\}]+"
            r"(['\"]?)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]\2",
    ),
    (re.compile(r"(https?://)[^/@\s]+@"), r"\1[REDACTED]@"),
)


# A host or an IP address. Names of models and of request fields have dots as well, so
# a host needs a port or one of the endings that hosts have.
_ADDRESS = re.compile(
    r"(?<![\w.@-])(?:"
    r"\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?"
    r"|\[(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}\](?::\d+)?"
    r"|(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}"
    r"|(?:[0-9a-f]{1,4}:)*(?:[0-9a-f]{1,4})?::(?:[0-9a-f]{1,4}:)*[0-9a-f]{1,4}"
    r"|(?=[\d.:-]*[a-z])[a-z0-9-]+(?:\.[a-z0-9-]+)*:\d{2,5}(?=/|\b)"
    r"|(?:[a-z0-9-]+\.)+(?:com|net|org|io|ai|dev|app|cloud|internal|local|svc|cluster"
    r"|lan|corp|intra|test|invalid|example)(?:\.[a-z]+)*"
    r")(?:/[^\s'\"]*)?(?![\w-])",
    re.IGNORECASE,
)
_CLASS_NAME = re.compile(r"\.?\b(?:\w+\.)*[A-Z]\w*(?:Error|Exception)\b:?\s*")
# What the AI gateway answers when no provider of it has the requested model.
_MODEL_NOT_IN_GATEWAY = re.compile(
    r'model "[^"]*" not found in any configured provider'
)
# Our own sentence. A name can hold an address, an account or a key.
MODEL_NOT_IN_GATEWAY = (
    "The AI gateway does not have this model. Trying again will not help until it is "
    "set up there."
)
# The managed gateway's codes for no connection, no answer in time and an HTTP 5xx.
_NO_ANSWER_CODES = frozenset(
    {"GATEWAY_UNREACHABLE", "GATEWAY_TIMEOUT", "SERVICE_ERROR"}
)
# A lost connection or a timeout in the clients of the providers, by class name:
# OpenAI and LiteLLM (also with a made-up status 500), then Amazon Bedrock.
_NO_ANSWER_ERRORS = frozenset(
    {
        "APIConnectionError",
        "EndpointConnectionError",
        "ConnectionClosedError",
        "ProxyConnectionError",
        "ConnectTimeoutError",
        "ReadTimeoutError",
    }
)


def _walk_exception_chain(error: BaseException):
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _extract_body_message(body) -> str | None:
    if isinstance(body, str):
        text = body.strip()
        if text.startswith("{"):
            try:
                body = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                m = re.search(r"['\"]message['\"]\s*:\s*(['\"])(.+?)\1", text)
                if m:
                    return m.group(2).strip()
                body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
        for key in ("message", "detail", "error_description"):
            val = body.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_status_code(error: BaseException) -> int | None:
    for node in _walk_exception_chain(error):
        code = getattr(node, "status_code", None)
        if code is None:
            resp = getattr(node, "response", None)
            code = getattr(resp, "status_code", None) if resp is not None else None
        if isinstance(code, int) and not isinstance(code, bool):
            return code
        if isinstance(code, str) and code.isdigit():
            return int(code)
    return None


def _is_provider_refusal_exception(
    error: BaseException, status_code: int | None
) -> bool:
    if status_code is not None and 400 <= status_code < 500:
        return True
    refusal_names = {
        "BadRequestError",
        "AuthenticationError",
        "PermissionDeniedError",
        "NotFoundError",
        "UnprocessableEntityError",
        "RateLimitError",
        "ContentPolicyViolationError",
    }
    for node in _walk_exception_chain(error):
        if type(node).__name__ in refusal_names:
            return True
    return False


def sanitize_provider_refusal_message(
    error: BaseException,
    *,
    status_code: int | None = None,
    max_len: int = 240,
) -> str:
    """Return a concise, secret-redacted provider refusal description."""
    code = status_code if status_code is not None else _extract_status_code(error)

    raw_msg: str | None = None
    for node in _walk_exception_chain(error):
        body = getattr(node, "body", None)
        if body is None:
            resp = getattr(node, "response", None)
            if resp is not None:
                try:
                    body = resp.json()
                except Exception:  # noqa: BLE001
                    # An unparsable body, or a streamed one never read
                    # (httpx.ResponseNotRead is a RuntimeError).
                    try:
                        body = getattr(resp, "text", None)
                    except Exception:  # noqa: BLE001
                        body = None
        raw_msg = _extract_body_message(body)
        if raw_msg:
            break

    if not raw_msg:
        # Walk for root non-wrapper exception message or embedded JSON error body.
        candidate = str(error)
        for node in _walk_exception_chain(error):
            if not isinstance(node, (TypeError, KeyError)) and str(node).strip():
                candidate = str(node)
        json_idx = candidate.find("{")
        if json_idx != -1:
            parsed = _extract_body_message(candidate[json_idx:])
            if parsed:
                candidate = parsed
        raw_msg = candidate

    if _MODEL_NOT_IN_GATEWAY.search(raw_msg):
        return MODEL_NOT_IN_GATEWAY

    # httpx's own status text names the request URL and a docs link.
    raw_msg = re.sub(r"\s+for url '[^']*'", "", raw_msg)
    raw_msg = re.sub(r"\s*For more information check:\s*\S+", "", raw_msg)
    # Redact any remaining URLs (such as internal gateway routes quoted in error bodies).
    raw_msg = re.sub(r"https?://[^\s'\"<>]+", "[redacted-url]", raw_msg)
    cleaned = re.sub(r"litellm\.\w+:\s*", "", raw_msg)
    cleaned = re.sub(r"litellm\.\w+\s*", "", cleaned)
    cleaned = re.sub(r"^(?:OpenAIException|APIError)\s*-\s*", "", cleaned)
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = _ADDRESS.sub("[address]", cleaned)
    cleaned = _CLASS_NAME.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if not cleaned:
        cleaned = "Provider rejected the request."

    prefix = (
        f"Provider rejected request (HTTP {code}): "
        if code is not None
        else "Provider rejected request: "
    )
    if not cleaned.lower().startswith("provider rejected request"):
        cleaned = prefix + cleaned

    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def extract_provider_refusal(error: BaseException) -> tuple[int | None, str] | None:
    """Return ``(status_code, sanitized_message)`` when ``error`` is a 4xx refusal."""
    status_code = _extract_status_code(error)
    if not _is_provider_refusal_exception(error, status_code):
        return None
    return status_code, sanitize_provider_refusal_message(
        error, status_code=status_code
    )


def is_model_unreachable(error: BaseException) -> bool:
    """Whether the model gave no answer at all: no connection, no answer in time,
    or a gateway that says so (408, 502, 503, 504). An activation that could not be
    done just now counts too: nothing was asked, and the next try may work."""
    for node in _walk_exception_chain(error):
        if (
            isinstance(node, (httpx.TransportError, TimeoutError))
            or getattr(node, "temporary", False) is True
            or getattr(node, "code", None) in _NO_ANSWER_CODES
            or not _NO_ANSWER_ERRORS.isdisjoint(
                base.__name__ for base in type(node).__mro__
            )
        ):
            return True
    return _extract_status_code(error) in (408, 502, 503, 504)


def is_blank(content) -> bool:
    """A reply that is missing, empty or whitespace only carries no verdict."""
    if isinstance(content, str):
        return not content.strip()
    return not content


def require_choice(response, *, allow_tools=False):
    choices = getattr(response, "choices", None) or []
    message = getattr(choices[0], "message", None) if choices else None
    if not is_blank(getattr(message, "content", None)) or (
        allow_tools and getattr(message, "tool_calls", None)
    ):
        return choices[0]
    raise EmptyCompletionError()
