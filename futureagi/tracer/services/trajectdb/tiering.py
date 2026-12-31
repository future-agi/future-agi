"""TrajectDB's native Hot -> Warm -> Cold -> Tape -> Expire policy API.

The policy is owned by TrajectDB.  This module only validates the operator's
day-based configuration, converts it to the seconds accepted by v1.14.2 and
posts it to the administrator endpoint.  It deliberately uses the standard
library so it is also usable by deployment and management-command processes
before the application's TrajectDB pool is initialized.
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


RETENTION_POLICY_PATH = "/api/v1/admin/retention/policy"
DEFAULT_WARM_DAYS = 7
DEFAULT_COLD_DAYS = 30
DEFAULT_TAPE_DAYS = 90
DEFAULT_EXPIRE_DAYS = 365
SECONDS_PER_DAY = 24 * 60 * 60


class TieringError(RuntimeError):
    """Base class for policy validation and transport failures."""


class TieringValidationError(TieringError, ValueError):
    """The policy cannot be represented safely by TrajectDB."""


class TieringHTTPError(TieringError):
    """TrajectDB rejected a policy request or did not return JSON."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(f"TrajectDB retention policy HTTP {status}: {message}")


class TieringTransportError(TieringError):
    """The administrator endpoint could not be reached."""


@dataclass(frozen=True)
class RetentionPolicy:
    """A validated policy in the seconds representation used on the wire."""

    warm_after_secs: int
    cold_after_secs: int
    tape_after_secs: int
    expire_after_secs: int
    keep_eval_scores_forever: bool = True

    @classmethod
    def from_days(
        cls,
        warm_days: int = DEFAULT_WARM_DAYS,
        cold_days: int = DEFAULT_COLD_DAYS,
        tape_days: int = DEFAULT_TAPE_DAYS,
        expire_days: int = DEFAULT_EXPIRE_DAYS,
        keep_eval_scores_forever: bool = True,
    ) -> "RetentionPolicy":
        values = (warm_days, cold_days, tape_days, expire_days)
        names = ("warm_days", "cold_days", "tape_days", "expire_days")
        for name, value in zip(names, values, strict=True):
            if type(value) is not int or value < 0:
                raise TieringValidationError(
                    f"{name} must be a non-negative integer"
                )
        if not isinstance(keep_eval_scores_forever, bool):
            raise TieringValidationError("keep_eval_scores_forever must be boolean")
        if not (warm_days <= cold_days <= tape_days <= expire_days):
            raise TieringValidationError(
                "retention thresholds must satisfy warm <= cold <= tape <= expire"
            )
        return cls(
            warm_after_secs=warm_days * SECONDS_PER_DAY,
            cold_after_secs=cold_days * SECONDS_PER_DAY,
            tape_after_secs=tape_days * SECONDS_PER_DAY,
            expire_after_secs=expire_days * SECONDS_PER_DAY,
            keep_eval_scores_forever=keep_eval_scores_forever,
        )

    def as_payload(self) -> dict[str, Any]:
        return {
            "warm_after_secs": self.warm_after_secs,
            "cold_after_secs": self.cold_after_secs,
            "tape_after_secs": self.tape_after_secs,
            "expire_after_secs": self.expire_after_secs,
            "keep_eval_scores_forever": self.keep_eval_scores_forever,
        }


def _configured_url(url: str | None) -> str:
    value = (url or os.environ.get("TRAJECTDB_URL") or "http://127.0.0.1:4318").strip()
    if not value.startswith(("http://", "https://")):
        raise TieringValidationError("TrajectDB URL must start with http:// or https://")
    return value.rstrip("/")


def _configured_key(api_key: str | None, api_key_file: str | None = None) -> str:
    if api_key_file:
        try:
            key = Path(api_key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise TieringValidationError(
                "TrajectDB API key file could not be read"
            ) from exc
        if not key:
            raise TieringValidationError("TrajectDB API key file is empty")
        return key
    if api_key is not None:
        return api_key
    env_file = os.environ.get("TRAJECTDB_ADMIN_API_KEY_FILE") or os.environ.get(
        "TRAJECTDB_API_KEY_FILE"
    )
    if env_file:
        return _configured_key(None, env_file)
    return (
        os.environ.get("TRAJECTDB_ADMIN_API_KEY")
        or os.environ.get("TRAJECTDB_API_KEY")
        or ""
    )


def _decode_response(body: bytes, status: int) -> Mapping[str, Any]:
    text = body.decode("utf-8", "replace")
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise TieringHTTPError(status, "response was not JSON") from exc
    if not isinstance(decoded, dict):
        raise TieringHTTPError(status, "response was not a JSON object")
    return decoded


def apply_retention_policy(
    *,
    warm_days: int = DEFAULT_WARM_DAYS,
    cold_days: int = DEFAULT_COLD_DAYS,
    tape_days: int = DEFAULT_TAPE_DAYS,
    expire_days: int = DEFAULT_EXPIRE_DAYS,
    keep_eval_scores_forever: bool = True,
    url: str | None = None,
    api_key: str | None = None,
    api_key_file: str | None = None,
    ca_cert: str | None = None,
    dry_run: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Validate and apply a policy, returning the server's JSON response.

    ``dry_run`` performs no DNS lookup or network request and returns the
    seconds payload with ``dry_run: true``. Live calls return the exact JSON
    object from ``POST /api/v1/admin/retention/policy``.
    """

    policy = RetentionPolicy.from_days(
        warm_days,
        cold_days,
        tape_days,
        expire_days,
        keep_eval_scores_forever,
    )
    payload = policy.as_payload()
    if dry_run:
        return {"dry_run": True, **payload}

    target = _configured_url(url) + RETENTION_POLICY_PATH
    configured_key = _configured_key(api_key, api_key_file)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if configured_key:
        headers.update(
            {
                "Authorization": f"Bearer {configured_key}",
                "X-API-Key": configured_key,
            }
        )
    request = urllib.request.Request(
        target,
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    cert = ca_cert if ca_cert is not None else os.environ.get("TRAJECTDB_CA_CERT", "")
    context = ssl.create_default_context(cafile=cert) if cert else None
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:  # noqa: S310
            body = response.read()
            if response.status != 200:
                raise TieringHTTPError(response.status, body[:500].decode("utf-8", "replace"))
            decoded = dict(_decode_response(body, response.status))
    except urllib.error.HTTPError as exc:
        body = exc.read()[:500].decode("utf-8", "replace")
        raise TieringHTTPError(exc.code, body) from exc
    except urllib.error.URLError as exc:
        raise TieringTransportError(f"TrajectDB unavailable at {target}") from exc
    return decoded


__all__ = [
    "DEFAULT_COLD_DAYS",
    "DEFAULT_EXPIRE_DAYS",
    "DEFAULT_TAPE_DAYS",
    "DEFAULT_WARM_DAYS",
    "RETENTION_POLICY_PATH",
    "RetentionPolicy",
    "TieringError",
    "TieringHTTPError",
    "TieringTransportError",
    "TieringValidationError",
    "apply_retention_policy",
]
