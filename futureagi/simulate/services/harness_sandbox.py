"""Platform control-plane client for an ALK sandbox provider."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import requests
import structlog

from simulate.services.harness_refusals import (
    configuration_refusal_sentence,
    is_our_side,
    our_side_sentence,
    refusal_sentence,
)

logger = structlog.get_logger(__name__)


class HarnessSandboxUnavailable(RuntimeError):
    pass


class HarnessSandboxRejected(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


class HarnessSandboxClient:
    """Small provider-neutral HTTP client.

    Development points this at ALK's local-process provider. Hosted deployments point the same
    contract at the managed sandbox service; no platform view or UI changes are required.
    """

    def __init__(self, base_url: str | None = None, token: str | None = None) -> None:
        self.base_url = (
            base_url
            or os.getenv("ALK_HARNESS_SANDBOX_URL")
            or "http://host.docker.internal:8788"
        ).rstrip("/")
        self.token = (
            token if token is not None else os.getenv("ALK_HARNESS_SANDBOX_TOKEN")
        )

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health", authenticated=False)

    def list_jobs(self) -> list[dict[str, Any]]:
        return self._request("GET", "/v1/jobs")

    def submit(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/jobs", json=payload, connect=True)

    def preflight(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/preflight", json=payload, connect=True)

    def environment_sources(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._request(
            "POST", "/v1/environment-sources", json=payload, timeout=(5, 300)
        )
        if not isinstance(response, dict):
            raise HarnessSandboxUnavailable(
                "ALK returned an invalid environment sources response."
            )
        return response

    def upload_source(
        self, files: list[Any], paths: list[str], name: str
    ) -> dict[str, Any]:
        multipart = [
            (
                "files",
                (
                    str(path).rsplit("/", 1)[-1],
                    uploaded.file,
                    getattr(uploaded, "content_type", None)
                    or "application/octet-stream",
                ),
            )
            for uploaded, path in zip(files, paths, strict=True)
        ]
        data = [("paths", path) for path in paths]
        data.append(("name", name))
        return self._request(
            "POST",
            "/v1/sources",
            files=multipart,
            data=data,
            timeout=(5, 300),
            connect=True,
        )

    def upload_secret_file(
        self, uploaded: Any, environment_name: str
    ) -> dict[str, Any]:
        """Transfer a credential file directly to the execution provider.

        The platform does not deserialize, log or place its contents in a JSON payload. The
        provider returns an opaque reference that can be attached to one harness job.
        """
        return self._request(
            "POST",
            "/v1/secret-files",
            files={
                "file": (
                    "credential",
                    uploaded.file,
                    getattr(uploaded, "content_type", None)
                    or "application/octet-stream",
                )
            },
            data={"environment_name": environment_name},
            timeout=(5, 60),
            connect=True,
        )

    def get(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/jobs/{job_id}")

    def rerun(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/v1/jobs/{job_id}/rerun", json=payload)

    def cancel(self, job_id: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/jobs/{job_id}/cancel")

    def adjust(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/v1/jobs/{job_id}/adjust", json=payload)

    def _request(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        connect: bool = False,
        **kwargs: Any,
    ) -> Any:
        """``connect`` marks the connect path (submit, preflight, and the two uploads):
        only its refusals become platform sentences. Elsewhere, job read, cancel, rerun,
        adjust, and environment-source refusals keep the kit's text."""
        headers = dict(kwargs.pop("headers", {}))
        token = self.token if authenticated and self.token else None
        if token is not None:
            # Checked before the call: the HTTP stack quotes a bad header value in its error,
            # and a trailing newline gets past requests' own check.
            if not _valid_header_token(token):
                logger.error(
                    "harness_sandbox_token_invalid", code="sandbox_token_invalid"
                )
                raise HarnessSandboxUnavailable(
                    our_side_sentence("sandbox_token_invalid")
                ) from None
            headers["Authorization"] = f"Bearer {token}"
        try:
            response = requests.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                timeout=kwargs.pop("timeout", (5, 30)),
                **kwargs,
            )
        except requests.RequestException as exc:
            logger.warning(
                "harness_sandbox_unreachable",
                base_url=self.base_url,
                error=type(exc).__name__,
                detail=str(exc)[:500],
            )
            raise HarnessSandboxUnavailable(
                "The agent sandbox couldn't be reached right now. Try again in a few minutes."
            ) from exc
        if response.status_code == 401:
            # The frontend treats any 401 as an expired session, so a token mismatch
            # with the sandbox must reach the browser as a 503.
            if token is not None:
                code, reason = "sandbox_token_rejected", "rejected the platform's token"
            elif authenticated:
                code = "sandbox_token_missing"
                reason = "requires a token, and ALK_HARNESS_SANDBOX_TOKEN is not set"
            else:
                code = "sandbox_refused_unauthenticated"
                reason = "refused an unauthenticated request"
            logger.error("harness_sandbox_unauthorized", code=code, reason=reason)
            raise HarnessSandboxUnavailable(our_side_sentence(code))
        if response.status_code >= 400:
            detail: Any = None
            body: Any = None
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                detail = body.get("detail")
            if detail is None:
                detail = response.text[:500]
            if response.status_code < 500 and response.status_code not in {408, 429}:
                if not connect:
                    raise HarnessSandboxRejected(
                        response.status_code, _kit_text(detail)
                    )
                if _all_our_side(detail):
                    raise HarnessSandboxUnavailable(_refusal_message(detail))
                raise HarnessSandboxRejected(
                    response.status_code, _refusal_message(detail)
                )
            if response.status_code >= 500:
                if str(detail or "").strip() == "sandbox_token_not_configured":
                    raise HarnessSandboxUnavailable(
                        refusal_sentence("sandbox_token_not_configured")
                    )
                config_messages = _messages(_configuration_refusals(detail))
                if config_messages:
                    raise HarnessSandboxUnavailable(
                        _configuration_message(config_messages)
                    )
            logger.warning(
                "harness_sandbox_unavailable",
                status_code=response.status_code,
                kit_detail=str(detail)[:500],
            )
            raise HarnessSandboxUnavailable(
                f"The agent sandbox couldn't take this right now "
                f"(HTTP {response.status_code}). Try again in a few minutes."
            )
        return response.json()


def _messages(detail: Any) -> list[str]:
    """Each refusal message a detail holds, without pydantic's 'Value error, ' prefix."""
    items = detail if isinstance(detail, list) else [detail]
    found: list[str] = []
    for error in items:
        message = error.get("msg") if isinstance(error, dict) else error
        message = str(message or "").strip().removeprefix("Value error, ").strip()
        if message:
            found.append(message)
    return found


def _all_our_side(detail: Any) -> bool:
    messages = _messages(detail)
    return bool(messages) and all(is_our_side(message) for message in messages)


def _kit_text(detail: Any) -> str:
    """The sandbox's own refusal text for refusals off the connect path."""
    messages = _messages(detail)
    if not messages:
        return "unknown error"
    if len(messages) == 1 and not isinstance(detail, list):
        return messages[0]
    return ". ".join(message.rstrip(".") for message in messages) + "."


def _refusal_message(detail: Any) -> str:
    """The sandbox's refusal as user-facing platform sentences, deduplicating repeats."""
    messages = _messages(detail)
    if not messages:
        return refusal_sentence("")
    return _format_sentences(messages, refusal_sentence)


def _configuration_message(messages: list[str]) -> str:
    """Configuration refusal messages as deduplicated our-side sentences."""
    return _format_sentences(messages, configuration_refusal_sentence)


def _format_sentences(messages: list[str], render: Callable[[str], str]) -> str:
    sentences: list[str] = []
    for message in messages:
        sentence = render(message).rstrip(".")
        if sentence not in sentences:
            sentences.append(sentence)
    return ". ".join(sentences) + "."


def _configuration_refusals(detail: Any) -> list[dict[str, Any]]:
    """Entries of a 5xx detail body marked by the sandbox as configuration refusals."""
    if not isinstance(detail, list):
        return []
    return [
        error
        for error in detail
        if isinstance(error, dict) and error.get("type") == "sandbox_configuration"
    ]


def _valid_header_token(token: str) -> bool:
    """A non-empty Latin-1 token with no whitespace or C0/DEL control bytes."""
    return bool(token) and all(
        0x21 <= ord(ch) <= 0x7E or 0x80 <= ord(ch) <= 0xFF for ch in token
    )


__all__ = [
    "HarnessSandboxClient",
    "HarnessSandboxRejected",
    "HarnessSandboxUnavailable",
]
