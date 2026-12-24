from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

import requests
from django.conf import settings
from rest_framework.test import APIClient

from simulate.services.canonical_json import canonical_json_bytes


@dataclass(frozen=True)
class TransportResponse:
    status_code: int
    body: dict[str, object] | None
    text: str


class GuestTransport(Protocol):
    def post_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        token: str,
        fence: str,
    ) -> TransportResponse: ...

    def put_bytes(
        self,
        path: str,
        data: bytes,
        *,
        token: str,
        fence: str,
        content_type: str,
        headers: dict[str, str],
    ) -> TransportResponse: ...


def _default_django_host() -> str:
    allowed = list(getattr(settings, "ALLOWED_HOSTS", []) or [])
    for host in allowed:
        candidate = str(host).strip()
        if candidate and candidate != "*" and not candidate.startswith("."):
            return candidate
    return "localhost"


def _parse_json_body(raw_text: str) -> dict[str, object] | None:
    if not raw_text:
        return None
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class DjangoClientTransport:
    """In-process DRF APIClient transport for pytest and local management commands."""

    def __init__(
        self, client: APIClient | None = None, host: str | None = None
    ) -> None:
        self._client = client or APIClient()
        self._host = host or _default_django_host()

    def _auth_meta(self, *, token: str, fence: str) -> dict[str, Any]:
        return {
            "HTTP_AUTHORIZATION": f"Bearer {token}",
            "HTTP_X_HARNESS_FENCE": fence,
            "HTTP_HOST": self._host,
        }

    def post_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        token: str,
        fence: str,
    ) -> TransportResponse:
        raw_bytes = canonical_json_bytes(payload)
        client: Any = self._client
        response = client.post(
            path,
            data=raw_bytes,
            content_type="application/json",
            **self._auth_meta(token=token, fence=fence),
        )
        text = response.content.decode("utf-8", errors="replace")
        return TransportResponse(
            status_code=response.status_code,
            body=_parse_json_body(text),
            text=text,
        )

    def put_bytes(
        self,
        path: str,
        data: bytes,
        *,
        token: str,
        fence: str,
        content_type: str,
        headers: dict[str, str],
    ) -> TransportResponse:
        meta = self._auth_meta(token=token, fence=fence)
        for header_name, header_value in headers.items():
            meta[f"HTTP_{header_name.upper().replace('-', '_')}"] = header_value
        client: Any = self._client
        response = client.generic(
            "PUT",
            path,
            data,
            content_type=content_type,
            **meta,
        )
        text = response.content.decode("utf-8", errors="replace")
        return TransportResponse(
            status_code=response.status_code,
            body=_parse_json_body(text),
            text=text,
        )


class HttpTransport:
    """Live HTTP transport matching ALK's outbound client for E2E against a running server."""

    def __init__(
        self,
        base_url: str,
        *,
        session: requests.Session | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        parsed = urlsplit(base_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"base_url must be a valid http(s) URL, got {base_url!r}")
        self._base_url = base_url.strip().rstrip("/")
        self._session = session or requests.Session()
        self._timeout_seconds = timeout_seconds

    @property
    def base_url(self) -> str:
        return self._base_url

    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self._base_url}/{path.lstrip('/')}"

    def _auth_headers(self, *, token: str, fence: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "X-Harness-Fence": fence,
        }

    def post_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        token: str,
        fence: str,
    ) -> TransportResponse:
        raw_bytes = canonical_json_bytes(payload)
        response = self._session.post(
            self._url(path),
            data=raw_bytes,
            headers={
                **self._auth_headers(token=token, fence=fence),
                "Content-Type": "application/json",
            },
            timeout=self._timeout_seconds,
        )
        return TransportResponse(
            status_code=response.status_code,
            body=_parse_json_body(response.text),
            text=response.text,
        )

    def put_bytes(
        self,
        path: str,
        data: bytes,
        *,
        token: str,
        fence: str,
        content_type: str,
        headers: dict[str, str],
    ) -> TransportResponse:
        response = self._session.put(
            self._url(path),
            data=data,
            headers={
                **self._auth_headers(token=token, fence=fence),
                "Content-Type": content_type,
                **headers,
            },
            timeout=self._timeout_seconds,
        )
        return TransportResponse(
            status_code=response.status_code,
            body=_parse_json_body(response.text),
            text=response.text,
        )
