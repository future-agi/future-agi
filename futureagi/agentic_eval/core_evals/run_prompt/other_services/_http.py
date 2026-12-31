from collections.abc import Callable
from typing import Any

import requests
from urllib3.exceptions import ReadTimeoutError

TTS_CONNECT_TIMEOUT = 10
TTS_READ_TIMEOUT = 120
TTS_HTTP_TIMEOUT = (TTS_CONNECT_TIMEOUT, TTS_READ_TIMEOUT)


def _contains_read_timeout(error: BaseException) -> bool:
    """Return whether an exception chain contains urllib3's read timeout."""
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ReadTimeoutError):
            return True
        for nested in (
            getattr(current, "__cause__", None),
            getattr(current, "__context__", None),
        ):
            if isinstance(nested, BaseException):
                pending.append(nested)
        pending.extend(
            argument for argument in current.args if isinstance(argument, BaseException)
        )
    return False


def read_timeout_error(provider_name: str, error: BaseException) -> RuntimeError | None:
    """Build the billing-safe error for a provider read timeout."""
    if isinstance(error, requests.exceptions.ReadTimeout) or _contains_read_timeout(
        error
    ):
        return RuntimeError(
            f"{provider_name} did not answer within {TTS_READ_TIMEOUT} seconds. "
            "Run it again."
        )
    return None


def _request(
    request: Callable[..., requests.Response],
    url: str,
    provider_name: str,
    **kwargs: Any,
) -> requests.Response:
    try:
        return request(url, timeout=TTS_HTTP_TIMEOUT, **kwargs)
    except (
        requests.exceptions.ReadTimeout,
        requests.exceptions.ConnectionError,
    ) as error:
        if isinstance(error, requests.exceptions.ConnectTimeout):
            raise
        clean_error = read_timeout_error(provider_name, error)
        if clean_error is not None:
            raise clean_error from None
        raise


def tts_post(url: str, provider_name: str, **kwargs: Any) -> requests.Response:
    """POST to a TTS provider with bounded connect and read timeouts."""
    return _request(requests.post, url, provider_name, **kwargs)


def tts_get(url: str, provider_name: str, **kwargs: Any) -> requests.Response:
    """GET from a TTS provider with bounded connect and read timeouts."""
    return _request(requests.get, url, provider_name, **kwargs)
