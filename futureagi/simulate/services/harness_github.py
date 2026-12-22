"""GitHub reads use installation tokens when available. Interactive public
repository reads can also use GitHub's shared anonymous rate limit.
"""

from __future__ import annotations

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import requests
import structlog
from django.conf import settings
from django.core.cache import cache

from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import HostedSourceAcquirer

logger = structlog.get_logger(__name__)

# The names a GitHub source is built from; the checks below add to them.
_REPOSITORY = HostedSourceAcquirer._REPOSITORY
_REF = HostedSourceAcquirer._REF
_TIMEOUT = (5, 15)
_HOUR = 3600
_SECONDARY_LIMIT_WAIT = 60
_HEADROOM_SHARE = 0.2
_HEADROOM_WARNED_FOR = 600
# Background reads leave this share of the shared anonymous limit to interactive ones.
_ANONYMOUS_RESERVE_SHARE = 0.2
# GitHub's documented hourly limit for reads without a token, when none was reported.
_ANONYMOUS_HOURLY_LIMIT = 60
# GitHub's documented hourly limit for installation tokens, when none was reported.
_FALLBACK_HOURLY_LIMIT = 5000
# Per-organization hourly caps on shared (non-workspace-owned) credentials so one
# organization cannot exhaust the shared anonymous or fallback installation quota.
# Sized so 600s background polling leaves interactive headroom for repository connects.
_SHARED_ANONYMOUS_ORG_HOURLY_LIMIT = 24
_SHARED_BACKGROUND_ORG_HOURLY_LIMIT = 12
_SHARED_FALLBACK_ORG_HOURLY_LIMIT = 500
_ORG_HOURLY_LIMIT = 500

ReadStatus = Literal[
    "ok",
    "not_modified",
    "not_found",
    "rate_limited",
    "org_rate_limited",
    "not_connected",
    "revoked",
    "error",
]


@dataclass(frozen=True)
class GitHubResponse:
    status: ReadStatus
    body: Any = None
    etag: str | None = None
    reset_at: float | None = None


@dataclass(frozen=True)
class ReadCredential:
    token: str | None = field(default=None, repr=False)
    installation_id: str | None = None
    workspace_owned: bool = False
    anonymous_public: bool = False
    organization_id: str | None = field(default=None, compare=False)


NO_CREDENTIAL = ReadCredential()


def safe_repository(repository: str) -> bool:
    """``owner/name`` with no ``.`` or ``..`` segment."""
    text = str(repository or "")
    return bool(_REPOSITORY.fullmatch(text)) and not any(
        part in (".", "..") for part in text.split("/")
    )


def safe_ref(ref: str) -> bool:
    """A branch or tag name that can't climb out of the path it is put in."""
    text = str(ref or "")
    return (
        bool(_REF.fullmatch(text))
        and ".." not in text
        and not text.startswith(("/", "-"))
        and "." not in text.split("/")
    )


def short_ref(ref: str | None) -> str | None:
    """A branch or tag by its short name; ``None`` for the default branch."""
    text = str(ref or "").strip()
    for prefix in ("refs/heads/", "refs/tags/"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break
    return text if text and text != "HEAD" else None


def _workspace_installation(
    organization_id: Any, workspace_id: Any = None
) -> str | None:
    """Return an active GitHub App installation id for ``organization_id``.

    GitHub connections are scoped to the organization (shared across all
    workspaces); ``workspace_id`` is accepted for caller compatibility.
    """
    del workspace_id
    if not organization_id:
        return None
    from integrations.models import (
        ConnectionStatus,
        IntegrationConnection,
        IntegrationPlatform,
    )

    installation_id = (
        IntegrationConnection.no_workspace_objects.filter(
            organization_id=organization_id,
            platform=IntegrationPlatform.GITHUB,
            status=ConnectionStatus.ACTIVE,
        )
        .order_by("-created_at", "id")
        .values_list("external_project_name", flat=True)
        .first()
    )
    return str(installation_id) if installation_id else None


@contextmanager
def read_credential(
    organization_id: Any = None, workspace_id: Any = None, *, allow_public: bool = False
) -> Iterator[ReadCredential]:
    from integrations.services.github_app import (
        GitHubAppError,
        fallback_read_token,
        installation_token,
        revoke_installation_token,
    )

    installation_id = _workspace_installation(organization_id, workspace_id)
    token = None
    if installation_id:
        try:
            token = installation_token(installation_id)
        except GitHubAppError as exc:
            logger.warning(
                "harness_github_workspace_token_unavailable",
                installation_id=installation_id,
                code=exc.code,
            )
    org_key = str(organization_id) if organization_id else None
    if token:
        try:
            yield ReadCredential(
                token,
                installation_id,
                workspace_owned=True,
                organization_id=org_key,
            )
        finally:
            revoke_installation_token(token)
        return
    fallback_token = fallback_read_token()
    if fallback_token:
        yield ReadCredential(
            fallback_token,
            str(getattr(settings, "GITHUB_APP_FALLBACK_INSTALLATION_ID", "")),
            organization_id=org_key,
        )
        return
    yield (
        ReadCredential(anonymous_public=True, organization_id=org_key)
        if allow_public
        else NO_CREDENTIAL
    )


def _reset_key(installation_id: str | None) -> str:
    return f"harness:gh-rate-reset:{installation_id}"


def _remaining_key(installation_id: str | None) -> str:
    return f"harness:gh-remaining:{installation_id}"


def _limit_key(installation_id: str | None) -> str:
    return f"harness:gh-limit:{installation_id}"


def waiting_until(credential: ReadCredential) -> float | None:
    if not credential.token and not credential.anonymous_public:
        return None
    reset = cache.get(_reset_key(credential.installation_id))
    return float(reset) if reset is not None and float(reset) > time.time() else None


def _read_installation_id(
    organization_id: Any = None, workspace_id: Any = None
) -> str | None:
    installation_id = _workspace_installation(organization_id, workspace_id)
    if installation_id:
        return installation_id
    fallback_id = str(
        getattr(settings, "GITHUB_APP_FALLBACK_INSTALLATION_ID", "") or ""
    ).strip()
    return fallback_id or None


def waiting_until_for_read(
    organization_id: Any = None,
    workspace_id: Any = None,
    *,
    allow_public: bool = False,
) -> float | None:
    """Return the active cooldown reset timestamp for the installation a read
    would use, without minting a GitHub App installation token."""
    installation_id = _read_installation_id(organization_id, workspace_id)
    if installation_id is None and not allow_public:
        return None
    reset = cache.get(_reset_key(installation_id))
    return float(reset) if reset is not None and float(reset) > time.time() else None


def remaining(credential: ReadCredential) -> int | None:
    """GitHub's last reported calls left this hour for the credential's installation."""
    value = cache.get(_remaining_key(credential.installation_id))
    return int(value) if value is not None else None


def _is_shared_fallback_credential(credential: ReadCredential) -> bool:
    return (
        bool(credential.token)
        and not credential.workspace_owned
        and not credential.anonymous_public
    )


def _shared_org_hourly_limit(credential: ReadCredential) -> int:
    """Per-organization hourly budget for a shared (non-workspace-owned) credential."""
    if credential.workspace_owned or not credential.organization_id:
        return 0
    if credential.anonymous_public:
        return int(
            getattr(
                settings,
                "HARNESS_GITHUB_SHARED_ANONYMOUS_ORG_HOURLY_LIMIT",
                _SHARED_ANONYMOUS_ORG_HOURLY_LIMIT,
            )
        )
    if _is_shared_fallback_credential(credential):
        return int(
            getattr(
                settings,
                "HARNESS_GITHUB_SHARED_FALLBACK_ORG_HOURLY_LIMIT",
                _SHARED_FALLBACK_ORG_HOURLY_LIMIT,
            )
        )
    return 0


def _shared_org_background_cap(credential: ReadCredential, org_limit: int) -> int:
    """Max background reads an organization may spend before yielding to interactive reads."""
    reserve_cap = (
        max(1, int(org_limit * (1 - _ANONYMOUS_RESERVE_SHARE)))
        if org_limit > 1
        else org_limit
    )
    if credential.anonymous_public:
        configured = int(
            getattr(
                settings,
                "HARNESS_GITHUB_SHARED_BACKGROUND_ORG_HOURLY_LIMIT",
                _SHARED_BACKGROUND_ORG_HOURLY_LIMIT,
            )
        )
        if configured > 0:
            return min(configured, reserve_cap)
    return reserve_cap


def _shared_org_counter_key(credential: ReadCredential, now: datetime) -> str:
    bucket = (
        "anon"
        if credential.anonymous_public
        else f"shared:{credential.installation_id or 'fallback'}"
    )
    return (
        f"harness:gh-shared-org-reads:{bucket}:{credential.organization_id}:"
        f"{now:%Y%m%d%H}"
    )


def _next_hour_reset_at(now: datetime) -> float:
    wait = _HOUR - (now.minute * 60 + now.second)
    return time.time() + max(wait, 1)


def _take_shared_org_read(credential: ReadCredential, purpose: str) -> float | None:
    """Enforce per-organization fairness on shared credentials before calling GitHub."""
    limit = _shared_org_hourly_limit(credential)
    if limit <= 0:
        return None
    now = datetime.now(UTC)
    key = _shared_org_counter_key(credential, now)
    cache.add(key, 0, _HOUR)
    try:
        used = cache.incr(key)
    except ValueError:
        cache.add(key, 1, _HOUR)
        used = 1
    if used <= limit:
        return None
    reset_at = _next_hour_reset_at(now)
    logger.warning(
        "harness_github_shared_org_limit",
        organization_id=credential.organization_id,
        installation_id=credential.installation_id,
        anonymous_public=credential.anonymous_public,
        limit=limit,
        purpose=purpose,
    )
    return reset_at


def background_read_allowed(credential: ReadCredential) -> bool:
    """Whether a background read may spend a call now. Reads on a shared credential
    reserve headroom for interactive reads both globally and per organization."""
    if credential.workspace_owned or (
        not credential.token and not credential.anonymous_public
    ):
        return True
    org_limit = _shared_org_hourly_limit(credential)
    if org_limit > 0:
        used = cache.get(_shared_org_counter_key(credential, datetime.now(UTC)))
        background_cap = _shared_org_background_cap(credential, org_limit)
        if used is not None and int(used) >= background_cap:
            return False
    left = remaining(credential)
    if left is None:
        return True
    limit = cache.get(_limit_key(credential.installation_id))
    default_limit = (
        _ANONYMOUS_HOURLY_LIMIT
        if credential.anonymous_public
        else _FALLBACK_HOURLY_LIMIT
    )
    return left >= (limit or default_limit) * _ANONYMOUS_RESERVE_SHARE


def _header_int(headers: Any, name: str) -> int | None:
    value = headers.get(name)
    return int(value) if value is not None and str(value).isdigit() else None


def _reset_at(headers: Any) -> float:
    """When GitHub's window resets (X-RateLimit-Reset); 0 when not given."""
    try:
        return float(headers.get("X-RateLimit-Reset") or 0)
    except ValueError:
        return 0


def _note_remaining(
    response: requests.Response, credential: ReadCredential, purpose: str
) -> None:
    left = _header_int(response.headers, "X-RateLimit-Remaining")
    if left is None:
        return
    reset = _reset_at(response.headers)
    ttl = max(int(reset - time.time()), 1) if reset else _HOUR
    cache.set(_remaining_key(credential.installation_id), left, ttl)
    limit = _header_int(response.headers, "X-RateLimit-Limit")
    if limit and not credential.workspace_owned:
        cache.set(_limit_key(credential.installation_id), limit, ttl)
    if (
        limit
        and left < limit * _HEADROOM_SHARE
        and cache.add(
            f"harness:gh-headroom-warned:{credential.installation_id}",
            1,
            _HEADROOM_WARNED_FOR,
        )
    ):
        logger.warning(
            "harness_github_headroom_low",
            installation_id=credential.installation_id,
            workspace_owned=credential.workspace_owned,
            remaining=left,
            limit=limit,
            purpose=purpose,
        )


def _says_rate_limited(response: requests.Response) -> bool:
    try:
        body = response.json()
    except ValueError:
        return False
    message = body.get("message") if isinstance(body, dict) else None
    return isinstance(message, str) and "rate limit" in message.lower()


def _note_rate_limit(
    response: requests.Response, credential: ReadCredential, purpose: str
) -> float | None:
    headers = response.headers
    retry_after = headers.get("Retry-After")
    exhausted = headers.get("X-RateLimit-Remaining") == "0"
    if (
        retry_after is None
        and not exhausted
        and response.status_code != 429
        and not _says_rate_limited(response)
    ):
        return None
    try:
        if retry_after is not None:
            reset_at = time.time() + float(retry_after)
        elif exhausted:
            reset_at = _reset_at(headers)
        else:
            reset_at = time.time() + _SECONDARY_LIMIT_WAIT
    except ValueError:
        reset_at = 0
    if reset_at <= time.time():
        reset_at = time.time() + 60
    cache.set(
        _reset_key(credential.installation_id),
        reset_at,
        max(int(reset_at - time.time()) + 1, 1),
    )
    logger.warning(
        "harness_github_rate_limited",
        installation_id=credential.installation_id,
        workspace_owned=credential.workspace_owned,
        purpose=purpose,
        reset_at=int(reset_at),
    )
    return reset_at


def github_get(
    path: str,
    *,
    accept: str,
    credential: ReadCredential,
    etag: str | None = None,
    purpose: str,
) -> GitHubResponse:
    """``GET`` one API path built from checked names only, with the credential's
    installation token or an explicitly requested public read."""
    if not credential.token and not credential.anonymous_public:
        logger.info("harness_github_not_connected", purpose=purpose)
        return GitHubResponse("not_connected")
    waiting = waiting_until(credential)
    if waiting:
        return GitHubResponse("rate_limited", reset_at=waiting)
    shared_reset = _take_shared_org_read(credential, purpose)
    if shared_reset is not None:
        return GitHubResponse("org_rate_limited", reset_at=shared_reset)
    headers = {
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "futureagi-harness",
    }
    if credential.token:
        headers["Authorization"] = f"Bearer {credential.token}"
    if etag:
        headers["If-None-Match"] = etag
    base = str(getattr(settings, "GITHUB_API_ENDPOINT", "https://api.github.com"))
    try:
        response = requests.get(
            base.rstrip("/") + path, headers=headers, timeout=_TIMEOUT
        )
    except requests.RequestException as exc:
        logger.warning(
            "harness_github_request_failed",
            purpose=purpose,
            error=type(exc).__name__,
        )
        return GitHubResponse("error")
    # Quota telemetry is best effort; a cache write must not hide GitHub's answer.
    try:
        _note_remaining(response, credential, purpose)
    except Exception as exc:  # noqa: BLE001 - quota telemetry is best effort
        logger.warning("harness_github_quota_not_recorded", error=type(exc).__name__)
    code = response.status_code
    if code == 401:
        if credential.anonymous_public:
            return GitHubResponse("error")
        if credential.workspace_owned:
            logger.warning(
                "harness_github_token_rejected",
                installation_id=credential.installation_id,
                purpose=purpose,
            )
            return GitHubResponse("revoked")
        from integrations.services.github_app import forget_fallback_read_token

        forget_fallback_read_token()
        logger.error("harness_github_fallback_token_rejected", purpose=purpose)
        return GitHubResponse("error")
    if code == 200:
        try:
            body = response.json() if "json" in accept else response.text
        except ValueError:
            return GitHubResponse("error")
        return GitHubResponse("ok", body, response.headers.get("ETag"))
    if code == 304:
        return GitHubResponse("not_modified", etag=etag)
    if code in (404, 422):
        return GitHubResponse("not_found")
    if code in (403, 429):
        limited_until = _note_rate_limit(response, credential, purpose)
        if limited_until:
            return GitHubResponse("rate_limited", reset_at=limited_until)
    logger.warning("harness_github_unexpected", purpose=purpose, status=code)
    return GitHubResponse("error")


def _wait_text(seconds: int) -> str:
    minutes = max(1, math.ceil(seconds / 60))
    return "1 minute" if minutes == 1 else f"{minutes} minutes"


def _seconds_until(at: float | None) -> int:
    return max(int(math.ceil((at or 0) - time.time())), 60)


def read_refused(
    status: str, reset_at: float | None = None
) -> HostedHarnessError | None:
    if status == "not_connected":
        return HostedHarnessError(
            "github_not_connected",
            "Connect GitHub in Settings > Integrations to read this repository",
            status_code=422,
        )
    if status == "revoked":
        return HostedHarnessError(
            "github_installation_revoked",
            "The GitHub App was removed or suspended; reconnect GitHub in Settings >"
            " Integrations",
            status_code=422,
        )
    if status == "org_rate_limited":
        wait = _seconds_until(reset_at)
        return HostedHarnessError(
            "github_shared_org_limit",
            "This organization reached the shared GitHub request limit; try again in"
            f" {_wait_text(wait)} or connect GitHub in Settings > Integrations to"
            " remove the shared limit",
            status_code=429,
            retryable=True,
            details={"retry_after": wait},
        )
    if status == "rate_limited":
        wait = _seconds_until(reset_at)
        return HostedHarnessError(
            "github_rate_limited",
            f"GitHub's request limit is reached; try again in {_wait_text(wait)}",
            status_code=429,
            retryable=True,
            details={"retry_after": wait},
        )
    if status == "error":
        return HostedHarnessError(
            "source_unreachable",
            "GitHub didn't respond; try again in a minute",
            status_code=503,
            retryable=True,
        )
    return None


def take_workspace_read(workspace_id: Any, organization_id: Any = None) -> None:
    now = datetime.now(UTC)
    wait = _HOUR - (now.minute * 60 + now.second)
    limit = int(getattr(settings, "HARNESS_GITHUB_WORKSPACE_HOURLY_LIMIT", 200))
    if workspace_id and limit > 0:
        key = f"harness:gh-workspace-reads:{workspace_id}:{now:%Y%m%d%H}"
        cache.add(key, 0, _HOUR)
        try:
            used = cache.incr(key)
        except ValueError:
            cache.add(key, 1, _HOUR)
            used = 1
        if used > limit:
            logger.warning(
                "harness_github_workspace_limit",
                workspace_id=str(workspace_id),
                limit=limit,
            )
            raise HostedHarnessError(
                "github_workspace_limit",
                "Too many repository reads from this workspace this hour; try again in"
                f" {_wait_text(wait)}",
                status_code=429,
                retryable=True,
                details={"retry_after": wait},
            )
    org_limit = int(
        getattr(settings, "HARNESS_GITHUB_ORG_HOURLY_LIMIT", _ORG_HOURLY_LIMIT)
    )
    if organization_id and org_limit > 0:
        org_key = f"harness:gh-org-reads:{organization_id}:{now:%Y%m%d%H}"
        cache.add(org_key, 0, _HOUR)
        try:
            org_used = cache.incr(org_key)
        except ValueError:
            cache.add(org_key, 1, _HOUR)
            org_used = 1
        if org_used > org_limit:
            logger.warning(
                "harness_github_org_limit",
                organization_id=str(organization_id),
                limit=org_limit,
            )
            raise HostedHarnessError(
                "github_organization_limit",
                "Too many repository reads from this organization this hour; try again"
                f" in {_wait_text(wait)} or connect GitHub in Settings > Integrations",
                status_code=429,
                retryable=True,
                details={"retry_after": wait},
            )
