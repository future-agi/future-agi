"""HTTP relay pieces shared by every Platform route that forwards into a managed sandbox.

A relay resolves the sandbox through the provider on every request, mints a preview URL
for one port, and forwards with the provider's own headers, which never reach the caller.
"""

from __future__ import annotations

import json
from urllib.parse import quote

from django.http.request import RawPostDataException

from simulate.services import hosted_sandbox
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import SandboxPreview

MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
RESPONSE_HEADERS_TO_SKIP = HOP_BY_HOP_HEADERS | {
    "content-length",
    "content-encoding",
    "set-cookie",
}


def target_url(base_url: str, target_path: str, query_string: str) -> str:
    if "\x00" in target_path or target_path.startswith("//"):
        raise HostedHarnessError(
            "ingress_path_invalid",
            "the hosted callback path is invalid",
            status_code=400,
        )
    encoded_path = quote(target_path.lstrip("/"), safe="/%:@-._~!$&'()*+,;=")
    url = f"{base_url.rstrip('/')}/{encoded_path}"
    return f"{url}?{query_string}" if query_string else url


def request_body(request) -> bytes:
    try:
        body: bytes = request.body
        return body
    except RawPostDataException:
        return json.dumps(
            request.data,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")


def sandbox_preview(
    provider_ref: str, port: int, *, expires_in_seconds: int
) -> SandboxPreview:
    """The provider's preview URL for one port of a live sandbox, always HTTPS."""
    provider = hosted_sandbox.get_sandbox_provider()
    sandbox = provider.get(provider_ref, request_timeout=30)
    preview = provider.create_preview_url(
        sandbox, port, expires_in_seconds=expires_in_seconds
    )
    if not preview.url.startswith("https://"):
        raise ValueError("sandbox callback target is not HTTPS")
    return preview
