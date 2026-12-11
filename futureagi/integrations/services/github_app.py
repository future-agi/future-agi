import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlencode
from uuid import UUID

import jwt
import requests
import structlog
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from integrations.services.oauth_state import consume_state, issue_state, read_state
from integrations.services.source_hosts import (
    Branch,
    Repository,
    RepositoryPage,
    SourceHostError,
)

logger = structlog.get_logger(__name__)

API_URL = "https://api.github.com"
OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
API_VERSION = "2022-11-28"
HOST_URL = "https://github.com"
STATE_TTL_SECONDS = 600
STATE_SALT = "integrations.github.install.v1"
STATE_CACHE_PREFIX = "github-install-state"
REQUEST_CACHE_PREFIX = "github-install-request"
REQUEST_ORG_CACHE_PREFIX = "github-install-request-org"
REQUEST_TTL_SECONDS = 14 * 24 * 60 * 60
LIST_CACHE_SECONDS = 300
PAGE_SIZE = 50
SUSPENDED_MESSAGE = "The GitHub App installation is suspended on GitHub."
_GITHUB_PER_PAGE = 100
_GITHUB_MAX_PAGES = 10
_READ_TOKEN_SECONDS = 55 * 60
_READ_TOKEN_RETRY_SECONDS = 60
_read_tokens: dict[str, tuple[str, float]] = {}
_read_tokens_lock = threading.Lock()

InstallOutcome = Literal["connected", "requested", "already_connected"]


class GitHubAppError(SourceHostError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 502,
        retryable: bool = False,
        github_status: int | None = None,
        installation_gone: bool = False,
    ) -> None:
        super().__init__(code, message, status_code=status_code, retryable=retryable)
        self.github_status = github_status
        self.installation_gone = installation_gone


class GitHubRateLimited(GitHubAppError):
    def __init__(self, reset_at: float) -> None:
        super().__init__(
            "github_rate_limited",
            "GitHub's request limit is reached",
            status_code=429,
            retryable=True,
        )
        self.reset_at = reset_at


@dataclass(frozen=True)
class InstallResult:
    outcome: InstallOutcome
    connection_id: UUID | None = None


def _setting(name: str) -> str:
    return str(getattr(settings, name, "") or "")


def _send(method: str, url: str, **kwargs: Any) -> requests.Response:
    try:
        return requests.request(method, url, timeout=(5, 30), **kwargs)
    except requests.RequestException as exc:
        raise GitHubAppError(
            "github_unreachable",
            "GitHub could not be reached",
            retryable=True,
        ) from exc


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
    }


def _json(response: requests.Response, *, code: str, message: str) -> object:
    if response.status_code != 200:
        rate_limited = (
            response.status_code in (403, 429)
            and _rate_limit_reset(response) is not None
        )
        raise GitHubAppError(
            code, message, retryable=rate_limited or response.status_code >= 500
        )
    try:
        return response.json()
    except ValueError as exc:
        raise GitHubAppError(code, message, retryable=True) from exc


def _paged(
    url: str, token: str, *, key: str | None, code: str, message: str
) -> Iterator[dict[str, Any]]:
    for page in range(1, _GITHUB_MAX_PAGES + 1):
        body = _json(
            _send(
                "get",
                url,
                headers=_headers(token),
                params={"per_page": _GITHUB_PER_PAGE, "page": page},
            ),
            code=code,
            message=message,
        )
        items = body.get(key) if key and isinstance(body, dict) else body
        if not isinstance(items, list):
            raise GitHubAppError(code, message)
        yield from (item for item in items if isinstance(item, dict))
        if len(items) < _GITHUB_PER_PAGE:
            return


def _app_jwt() -> str:
    app_id = _setting("GITHUB_APP_ID")
    private_key = _setting("GITHUB_APP_PRIVATE_KEY").replace("\\n", "\n")
    if not app_id or not private_key:
        raise GitHubAppError(
            "github_app_not_configured",
            "GitHub App credentials are not configured",
            status_code=503,
            retryable=True,
        )
    now = int(time.time())
    return jwt.encode(
        {"iat": now - 30, "exp": now + 540, "iss": app_id},
        private_key,
        algorithm="RS256",
    )


def _installation_gone(installation_id: str, response: requests.Response) -> bool:
    """Whether GitHub's refusal to mint an installation token means the app was
    removed (404) or suspended (403 on an installation GitHub reports as
    suspended), not another 403 such as permissions, org policy, or IP
    allowlist."""
    if response.status_code == 404:
        return True
    if response.status_code != 403:
        return False
    try:
        _account, suspended = _installation_account(installation_id)
    except GitHubAppError:
        return False
    return suspended


def installation_token(installation_id: str) -> str:
    response = _send(
        "post",
        f"{API_URL}/app/installations/{installation_id}/access_tokens",
        headers=_headers(_app_jwt()),
    )
    if response.status_code in (403, 429):
        reset_at = _rate_limit_reset(response)
        if reset_at is not None:
            raise GitHubRateLimited(reset_at)
    if response.status_code != 201:
        raise GitHubAppError(
            "github_installation_token_failed",
            f"GitHub rejected installation {installation_id}",
            retryable=response.status_code >= 500,
            github_status=response.status_code,
            installation_gone=_installation_gone(installation_id, response),
        )
    try:
        token = response.json().get("token")
    except (ValueError, AttributeError):
        token = None
    if not token:
        raise GitHubAppError(
            "github_installation_token_missing",
            "GitHub returned no installation token",
            retryable=True,
        )
    return str(token)


def revoke_installation_token(token: str) -> None:
    try:
        response = _send(
            "delete", f"{API_URL}/installation/token", headers=_headers(token)
        )
    except GitHubAppError:
        logger.warning("github_installation_token_not_revoked", exc_info=True)
        return
    if response.status_code != 204:
        logger.warning(
            "github_installation_token_not_revoked", status_code=response.status_code
        )


@contextmanager
def installation_credential(installation_id: str) -> Iterator[str]:
    token = installation_token(installation_id)
    try:
        yield token
    finally:
        revoke_installation_token(token)


def fallback_read_token() -> str | None:
    """A token of Future AGI's own installation for reading public repositories,
    held in this process only and replaced before GitHub's hour runs out; None when
    no fallback installation is configured or GitHub refuses one."""
    installation_id = _setting("GITHUB_APP_FALLBACK_INSTALLATION_ID")
    if not installation_id:
        return None
    with _read_tokens_lock:
        held = _read_tokens.get(installation_id)
        if held is not None and held[1] > time.monotonic():
            return held[0] or None
        try:
            token = installation_token(installation_id)
        except GitHubAppError as exc:
            logger.warning("github_fallback_token_unavailable", code=exc.code)
            _read_tokens[installation_id] = (
                "",
                time.monotonic() + _READ_TOKEN_RETRY_SECONDS,
            )
            return None
        _read_tokens[installation_id] = (token, time.monotonic() + _READ_TOKEN_SECONDS)
        return token


def forget_fallback_read_token() -> None:
    with _read_tokens_lock:
        _read_tokens.clear()


def can_manage_org_github(user: Any, organization: Organization | None) -> bool:
    """Whether ``user`` may connect or disconnect org-wide GitHub integrations.

    GitHub App connections are shared across every workspace in the
    organization, so connecting or disconnecting one requires organization-wide
    admin/owner access (``has_global_workspace_access``), preventing a user
    confined to a single workspace from claiming or breaking GitHub access for
    other workspaces.
    """
    return bool(
        organization is not None
        and user is not None
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", True)
        and user.has_global_workspace_access(organization)
    )


def _storage_workspace(
    organization: Organization, workspace: Workspace | None
) -> Workspace:
    """Resolve the workspace FK stored on a newly created org-level GitHub row.

    Keeping ``workspace`` populated (initiating workspace, else the org's
    default active workspace) preserves backward compatibility across rolling
    deploys and rollbacks without requiring a destructive data migration.
    """
    if workspace is not None and workspace.organization_id == organization.id:
        return workspace
    resolved = (
        Workspace.no_workspace_objects.filter(organization=organization, is_active=True)
        .order_by("-is_default", "created_at", "id")
        .first()
    )
    if resolved is None:
        raise ValueError("An active workspace is required to connect GitHub.")
    return resolved


def github_app_configured() -> bool:
    """Whether GitHub App OAuth installation settings are configured."""
    return bool(
        _setting("GITHUB_APP_SLUG").strip()
        and _setting("GITHUB_APP_CLIENT_ID").strip()
        and _setting("GITHUB_APP_CLIENT_SECRET").strip()
    )


def start_github_install(
    *, organization: Organization, workspace: Workspace | None, user: Any
) -> str:
    slug = _setting("GITHUB_APP_SLUG")
    if (
        not slug
        or not _setting("GITHUB_APP_CLIENT_ID")
        or not _setting("GITHUB_APP_CLIENT_SECRET")
    ):
        raise ValueError("The GitHub App is not configured.")
    if not can_manage_org_github(user, organization) or (
        workspace is not None and workspace.organization_id != organization.id
    ):
        raise ValueError("Organization admin access is required to connect GitHub.")
    state = issue_state(
        {
            "user_id": str(user.pk),
            "organization_id": str(organization.pk),
            "workspace_id": str(workspace.pk) if workspace is not None else None,
        },
        salt=STATE_SALT,
        cache_prefix=STATE_CACHE_PREFIX,
        ttl_seconds=STATE_TTL_SECONDS,
        label="GitHub",
    )
    return f"{HOST_URL}/apps/{slug}/installations/new?{urlencode({'state': state})}"


def _revoke_user_token(token: str) -> None:
    client_id = _setting("GITHUB_APP_CLIENT_ID")
    try:
        response = _send(
            "delete",
            f"{API_URL}/applications/{client_id}/token",
            auth=(client_id, _setting("GITHUB_APP_CLIENT_SECRET")),
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
            },
            json={"access_token": token},
        )
    except GitHubAppError:
        logger.warning("github_user_token_not_revoked", exc_info=True)
        return
    if response.status_code != 204:
        logger.warning(
            "github_user_token_not_revoked", status_code=response.status_code
        )


def _user_token(code: str) -> str:
    body = _json(
        _send(
            "post",
            OAUTH_TOKEN_URL,
            headers={"Accept": "application/json"},
            data={
                "client_id": _setting("GITHUB_APP_CLIENT_ID"),
                "client_secret": _setting("GITHUB_APP_CLIENT_SECRET"),
                "code": code,
            },
        ),
        code="github_oauth_failed",
        message="GitHub did not authorize the user",
    )
    user_token = body.get("access_token") if isinstance(body, dict) else None
    if not user_token:
        raise GitHubAppError(
            "github_oauth_failed", "GitHub did not authorize the user", status_code=403
        )
    return str(user_token)


def _github_user_id(code: str) -> int:
    user_token = _user_token(code)
    try:
        viewer = _json(
            _send("get", f"{API_URL}/user", headers=_headers(user_token)),
            code="github_user_unreadable",
            message="GitHub did not return the signed-in user",
        )
    finally:
        _revoke_user_token(user_token)
    github_user_id = viewer.get("id") if isinstance(viewer, dict) else None
    if not isinstance(github_user_id, int):
        raise GitHubAppError(
            "github_user_unreadable", "GitHub did not return the signed-in user"
        )
    return github_user_id


def _verify_user_installation(code: str, installation_id: str) -> None:
    user_token = _user_token(code)
    try:
        for installation in _paged(
            f"{API_URL}/user/installations",
            str(user_token),
            key="installations",
            code="github_installations_unreadable",
            message="GitHub did not list the user's installations",
        ):
            if str(installation.get("id")) != installation_id:
                continue
            if _administers(str(user_token), installation):
                return
            raise GitHubAppError(
                "github_installation_not_admin",
                "Only an admin of this GitHub account can connect its installation",
                status_code=403,
            )
    finally:
        _revoke_user_token(str(user_token))
    raise GitHubAppError(
        "github_installation_not_yours",
        "That GitHub App installation is not accessible to you",
        status_code=403,
    )


def _administers(user_token: str, installation: dict[str, Any]) -> bool:
    account = installation.get("account")
    if not isinstance(account, dict) or not account.get("login"):
        return False
    if account.get("type") == "Organization":
        response = _send(
            "get",
            f"{API_URL}/user/memberships/orgs/{quote(str(account['login']), safe='')}",
            headers=_headers(user_token),
        )
        if response.status_code in (403, 404):
            return False
        membership = _json(
            response,
            code="github_membership_unreadable",
            message="GitHub did not return the user's organization role",
        )
        return (
            isinstance(membership, dict)
            and membership.get("state") == "active"
            and membership.get("role") == "admin"
        )
    viewer = _json(
        _send("get", f"{API_URL}/user", headers=_headers(user_token)),
        code="github_user_unreadable",
        message="GitHub did not return the signed-in user",
    )
    return isinstance(viewer, dict) and viewer.get("id") == account.get("id")


def _installation_account(installation_id: str) -> tuple[str, bool]:
    body = _json(
        _send(
            "get",
            f"{API_URL}/app/installations/{installation_id}",
            headers=_headers(_app_jwt()),
        ),
        code="github_installation_unreadable",
        message=f"GitHub did not return installation {installation_id}",
    )
    payload = body if isinstance(body, dict) else {}
    account = payload.get("account")
    login = account.get("login") if isinstance(account, dict) else None
    if not login:
        raise GitHubAppError(
            "github_installation_unreadable",
            f"GitHub did not return installation {installation_id}",
        )
    return str(login), bool(payload.get("suspended_at"))


def _save_connection(
    *,
    organization: Organization,
    workspace: Workspace | None,
    user: Any,
    installation_id: str,
    account: str,
    suspended: bool,
) -> InstallResult:
    status = ConnectionStatus.PAUSED if suspended else ConnectionStatus.ACTIVE
    status_message = SUSPENDED_MESSAGE if suspended else ""
    with transaction.atomic():
        # Serialize concurrent GitHub installs across all workspaces of the
        # same organization so only one live GitHub connection is created per
        # organization.
        Organization.objects.select_for_update().get(pk=organization.pk)
        org_connections = list(
            IntegrationConnection.no_workspace_objects.select_for_update()
            .filter(
                organization=organization,
                platform=IntegrationPlatform.GITHUB,
            )
            .order_by("-created_at", "id")
        )
        matching = next(
            (c for c in org_connections if c.external_project_name == installation_id),
            None,
        )
        if matching is None and org_connections:
            return InstallResult(
                outcome="already_connected", connection_id=org_connections[0].id
            )
        connection: IntegrationConnection | None
        if matching is not None:
            matching.display_name = account
            matching.status = status
            matching.status_message = status_message
            matching.save(
                update_fields=["display_name", "status", "status_message", "updated_at"]
            )
            connection = matching
        else:
            connection = _create_connection(
                organization=organization,
                workspace=_storage_workspace(organization, workspace),
                created_by=user,
                platform=IntegrationPlatform.GITHUB,
                display_name=account,
                host_url=HOST_URL,
                encrypted_credentials=CredentialManager.encrypt(
                    {"installation_id": installation_id}
                ),
                project=None,
                external_project_name=installation_id,
                status=status,
                status_message=status_message,
                backfill_completed=True,
            )
            if connection is None:
                return InstallResult(outcome="already_connected")
    forget_repositories(installation_id)
    logger.info(
        "github_connection_saved",
        connection_id=str(connection.id),
        organization_id=str(organization.id),
        status=status,
    )
    return InstallResult(outcome="connected", connection_id=connection.id)


def _create_connection(**fields: Any) -> IntegrationConnection | None:
    try:
        with transaction.atomic():
            return IntegrationConnection.no_workspace_objects.create(**fields)
    except IntegrityError:
        logger.info(
            "github_connection_raced",
            organization_id=str(fields["organization"].pk),
        )
        return None


def _consume(state: str) -> None:
    consume_state(
        state,
        salt=STATE_SALT,
        cache_prefix=STATE_CACHE_PREFIX,
        ttl_seconds=STATE_TTL_SECONDS,
        label="GitHub",
    )


def _request_key(github_user_id: int) -> str:
    return f"{REQUEST_CACHE_PREFIX}:{github_user_id}"


def _org_request_key(organization_id: Any) -> str:
    return f"{REQUEST_ORG_CACHE_PREFIX}:{organization_id}"


def pending_install_request(organization: Organization) -> str | None:
    if IntegrationConnection.no_workspace_objects.filter(
        organization=organization, platform=IntegrationPlatform.GITHUB
    ).exists():
        return None
    pending = cache.get(_org_request_key(organization.pk))
    return pending.get("requested_at") if isinstance(pending, dict) else None


def _org_requesters(organization_id: str) -> list[int]:
    pending = cache.get(_org_request_key(organization_id))
    ids = pending.get("github_user_ids") if isinstance(pending, dict) else None
    return [i for i in ids if isinstance(i, int)] if isinstance(ids, list) else []


def _requested_for(github_user_id: int, organization_id: str) -> bool:
    requested = cache.get(_request_key(github_user_id))
    return (
        isinstance(requested, dict)
        and requested.get("organization_id") == organization_id
    )


def _forget_requester(github_user_id: int, organization_id: str) -> None:
    if _requested_for(github_user_id, organization_id):
        cache.delete(_request_key(github_user_id))
    org_key = _org_request_key(organization_id)
    pending = cache.get(org_key)
    remaining = [i for i in _org_requesters(organization_id) if i != github_user_id]
    if isinstance(pending, dict) and remaining:
        cache.set(
            org_key,
            {**pending, "github_user_ids": remaining},
            timeout=REQUEST_TTL_SECONDS,
        )
    else:
        cache.delete(org_key)


def _forget_org_requests(organization_id: str) -> None:
    cache.delete_many(
        [_org_request_key(organization_id)]
        + [
            _request_key(github_user_id)
            for github_user_id in _org_requesters(organization_id)
            if _requested_for(github_user_id, organization_id)
        ]
    )


def cancel_install_request(organization: Organization) -> None:
    _forget_org_requests(str(organization.pk))
    logger.info("github_install_request_canceled", organization_id=str(organization.pk))


def _remember_request(
    *,
    github_user_id: int,
    user: Any,
    organization: Organization,
    workspace: Workspace | None,
) -> None:
    organization_id = str(organization.pk)
    previous = cache.get(_request_key(github_user_id))
    previous_org = (
        previous.get("organization_id") if isinstance(previous, dict) else None
    )
    if previous_org and previous_org != organization_id:
        _forget_requester(github_user_id, previous_org)
    cache.set(
        _request_key(github_user_id),
        {
            "user_id": str(user.pk),
            "organization_id": organization_id,
            "workspace_id": str(workspace.pk) if workspace is not None else None,
        },
        timeout=REQUEST_TTL_SECONDS,
    )
    requesters = [i for i in _org_requesters(organization_id) if i != github_user_id]
    cache.set(
        _org_request_key(organization_id),
        {
            "github_user_ids": [*requesters, github_user_id],
            "requested_at": timezone.now().isoformat(),
        },
        timeout=REQUEST_TTL_SECONDS,
    )
    logger.info(
        "github_install_request_kept",
        organization_id=str(organization.pk),
        github_user_id=github_user_id,
    )


def link_requested_installation(*, installation_id: str, requester_id: int) -> None:
    key = _request_key(requester_id)
    pending = cache.get(key)
    if not isinstance(pending, dict):
        return
    user_id = pending.get("user_id")
    organization_id = pending.get("organization_id")
    if (
        not isinstance(user_id, str)
        or not isinstance(organization_id, str)
        or not isinstance(cache.get(_org_request_key(organization_id)), dict)
    ):
        cache.delete(key)
        logger.info(
            "github_install_request_canceled_before_approval",
            installation_id=installation_id,
            organization_id=organization_id,
        )
        return
    user = get_user_model().objects.filter(pk=user_id).first()
    organization = Organization.objects.filter(pk=organization_id).first()
    if organization is None or not can_manage_org_github(user, organization):
        _forget_requester(requester_id, organization_id)
        logger.warning(
            "github_install_request_dropped",
            installation_id=installation_id,
            organization_id=organization_id,
        )
        return
    workspace_id = pending.get("workspace_id")
    workspace = (
        Workspace.objects.filter(
            pk=workspace_id, organization=organization, is_active=True
        ).first()
        if workspace_id
        else None
    )
    account, suspended = _installation_account(installation_id)
    result = _save_connection(
        organization=organization,
        workspace=workspace,
        user=user,
        installation_id=installation_id,
        account=account,
        suspended=suspended,
    )
    _forget_org_requests(str(organization.pk))
    logger.info(
        "github_install_request_linked",
        installation_id=installation_id,
        organization_id=str(organization.pk),
        outcome=result.outcome,
    )


def complete_github_install(
    *,
    state: str,
    setup_action: str,
    code: str,
    installation_id: str,
    user: Any,
    request_organization: Organization | None = None,
) -> InstallResult:
    """Finish an install the signed-in ``user`` started: the state names them, and
    only they may complete it, so a link forwarded to someone else binds nothing."""
    context = read_state(
        state,
        salt=STATE_SALT,
        cache_prefix=STATE_CACHE_PREFIX,
        ttl_seconds=STATE_TTL_SECONDS,
        label="GitHub",
    )
    if str(getattr(user, "pk", "")) != str(context.get("user_id") or ""):
        raise GitHubAppError(
            "github_install_not_yours",
            "This GitHub installation was started by another user.",
            status_code=403,
        )
    user_model = get_user_model()
    user_id = context["user_id"]
    organization_id = context["organization_id"]
    workspace_id = context.get("workspace_id")
    if user_id is None or organization_id is None:
        raise ValueError("The GitHub installation no longer matches an organization.")
    if request_organization is not None and str(request_organization.pk) != str(
        organization_id
    ):
        raise GitHubAppError(
            "github_install_wrong_organization",
            "This GitHub installation was started in another organization.",
            status_code=403,
        )
    try:
        user = user_model.objects.get(pk=user_id)
        organization = Organization.objects.get(pk=organization_id)
    except (
        user_model.DoesNotExist,
        Organization.DoesNotExist,
    ) as exc:
        raise ValueError(
            "The GitHub installation no longer matches an organization."
        ) from exc
    workspace = (
        Workspace.objects.filter(
            pk=workspace_id, organization=organization, is_active=True
        ).first()
        if workspace_id is not None
        else None
    )
    if not can_manage_org_github(user, organization):
        raise ValueError("The user can no longer connect GitHub in this organization.")
    if setup_action == "request":
        if not code:
            raise ValueError("GitHub did not return the user's authorization.")
        github_user_id = _github_user_id(code)
        _consume(state)
        _remember_request(
            github_user_id=github_user_id,
            user=user,
            organization=organization,
            workspace=workspace,
        )
        return InstallResult(outcome="requested")
    if not code or not installation_id.isdigit():
        raise ValueError("GitHub did not return an installation.")
    _verify_user_installation(code, installation_id)
    account, suspended = _installation_account(installation_id)
    _consume(state)
    return _save_connection(
        organization=organization,
        workspace=workspace,
        user=user,
        installation_id=installation_id,
        account=account,
        suspended=suspended,
    )


def disconnect_org_github_connections(organization: Organization) -> int:
    """Soft-delete all live GitHub connections for ``organization``.

    Clears every pre-existing per-workspace GitHub connection in the
    organization inside one transaction so disconnecting GitHub never falls
    back silently to an older workspace's installation, drops any cached
    repository lists for the disconnected installations, and releases each
    installation on GitHub once no other organization references it.
    """
    now = timezone.now()
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=organization.pk)
        connections = (
            IntegrationConnection.no_workspace_objects.select_for_update().filter(
                organization=organization,
                platform=IntegrationPlatform.GITHUB,
            )
        )
        installation_ids = list(
            dict.fromkeys(
                str(iid)
                for iid in connections.values_list("external_project_name", flat=True)
                if iid
            )
        )
        changed = connections.update(deleted=True, deleted_at=now, updated_at=now)
    for installation_id in installation_ids:
        forget_repositories(installation_id)
        release_installation(installation_id)
    return changed


def installation_connected(
    *, organization_id: UUID, workspace_id: UUID | None = None, installation_id: str
) -> bool:
    """Whether ``installation_id`` is an active GitHub connection for ``organization_id``.

    GitHub App installations are scoped to the organization (shared across all
    workspaces); ``workspace_id`` is accepted for caller compatibility.
    """
    del workspace_id
    if not organization_id or not installation_id:
        return False
    return IntegrationConnection.no_workspace_objects.filter(
        organization_id=organization_id,
        platform=IntegrationPlatform.GITHUB,
        external_project_name=installation_id,
        status=ConnectionStatus.ACTIVE,
    ).exists()


def _repositories_key(installation_id: str) -> str:
    return f"github-installation-repositories:{installation_id}"


def forget_repositories(installation_id: str) -> None:
    cache.delete(_repositories_key(installation_id))


def installation_has_repository(
    installation_id: str,
    *,
    repository: str = "",
    repository_id: int | None = None,
) -> bool:
    """Whether ``installation_id`` grants access to this repository.

    Reads cached installation repositories first and queries GitHub via
    ``_installation_repositories`` on cache miss (populating the cache). Fails
    safely to False on transient GitHub or config errors without caching
    failures.
    """
    if not installation_id:
        return False
    target_name = repository.strip().lower()
    try:
        target_id = int(repository_id) if repository_id is not None else None
    except (TypeError, ValueError):
        target_id = None
    if target_id is None and not target_name:
        return False
    try:
        repositories = _installation_repositories(installation_id)
    except GitHubAppError:
        logger.warning(
            "github_installation_repository_check_failed",
            installation_id=installation_id,
            exc_info=True,
        )
        return False
    return any(
        (target_id is not None and item.id == target_id)
        or (target_name and item.full_name.lower() == target_name)
        for item in repositories
    )


def _installation_suspended(installation_id: str) -> bool:
    try:
        _account, suspended = _installation_account(installation_id)
    except GitHubAppError:
        logger.warning(
            "github_installation_state_unreadable",
            installation_id=installation_id,
            exc_info=True,
        )
        return True
    return suspended


def apply_installation_event(
    *, installation_id: str, action: str, requester_id: int | None = None
) -> None:
    if action == "created":
        if requester_id is not None:
            link_requested_installation(
                installation_id=installation_id, requester_id=requester_id
            )
        return
    connections = IntegrationConnection.no_workspace_objects.filter(
        platform=IntegrationPlatform.GITHUB, external_project_name=installation_id
    )
    now = timezone.now()
    if action == "deleted":
        changed = connections.update(deleted=True, deleted_at=now, updated_at=now)
    elif action in ("suspend", "unsuspend"):
        if _installation_suspended(installation_id):
            changed = connections.update(
                status=ConnectionStatus.PAUSED,
                status_message=SUSPENDED_MESSAGE,
                updated_at=now,
            )
        else:
            changed = connections.update(
                status=ConnectionStatus.ACTIVE, status_message="", updated_at=now
            )
    else:
        return
    forget_repositories(installation_id)
    logger.info(
        "github_installation_event_applied",
        installation_id=installation_id,
        action=action,
        connections=changed,
    )


def uninstall_installation(installation_id: str) -> None:
    try:
        response = _send(
            "delete",
            f"{API_URL}/app/installations/{installation_id}",
            headers=_headers(_app_jwt()),
        )
    except GitHubAppError:
        logger.warning("github_installation_not_uninstalled", exc_info=True)
        return
    if response.status_code not in (204, 404):
        logger.warning(
            "github_installation_not_uninstalled", status_code=response.status_code
        )
        return
    forget_repositories(installation_id)


def release_installation(installation_id: str) -> None:
    still_used = IntegrationConnection.no_workspace_objects.filter(
        platform=IntegrationPlatform.GITHUB, external_project_name=installation_id
    ).exists()
    if not still_used:
        uninstall_installation(installation_id)


def _installation_repositories(installation_id: str) -> list[Repository]:
    key = _repositories_key(installation_id)
    cached: list[Repository] | None = cache.get(key)
    if cached is not None:
        return cached
    with installation_credential(installation_id) as token:
        repositories = [
            Repository(
                id=int(item["id"]),
                full_name=str(item["full_name"]),
                default_branch=str(item.get("default_branch") or ""),
                private=bool(item.get("private")),
            )
            for item in _paged(
                f"{API_URL}/installation/repositories",
                token,
                key="repositories",
                code="github_repositories_unreadable",
                message="GitHub did not list the installation's repositories",
            )
            if item.get("id") and item.get("full_name")
        ]
    cache.set(key, repositories, LIST_CACHE_SECONDS)
    return repositories


def list_repositories(installation_id: str, *, query: str, page: int) -> RepositoryPage:
    needle = query.strip().lower()
    matches = [
        repository
        for repository in _installation_repositories(installation_id)
        if needle in repository.full_name.lower()
    ]
    start = (page - 1) * PAGE_SIZE
    return RepositoryPage(
        repositories=matches[start : start + PAGE_SIZE],
        next_page=page + 1 if start + PAGE_SIZE < len(matches) else None,
    )


def list_branches(installation_id: str, *, repository_id: int) -> list[Branch] | None:
    repository = next(
        (
            candidate
            for candidate in _installation_repositories(installation_id)
            if candidate.id == repository_id
        ),
        None,
    )
    if repository is None:
        return None
    key = f"github-repository-branches:{installation_id}:{repository_id}"
    cached: list[Branch] | None = cache.get(key)
    if cached is not None:
        return cached
    with installation_credential(installation_id) as token:
        names = [
            str(item["name"])
            for item in _paged(
                f"{API_URL}/repositories/{repository_id}/branches",
                token,
                key=None,
                code="github_branches_unreadable",
                message="GitHub did not list the repository's branches",
            )
            if item.get("name")
        ]
    branches = sorted(
        (
            Branch(name=name, is_default=name == repository.default_branch)
            for name in names
        ),
        key=lambda branch: not branch.is_default,
    )
    cache.set(key, branches, LIST_CACHE_SECONDS)
    return branches


def branch_head(
    installation_id: str,
    *,
    repository: str,
    repository_id: int | None,
    ref: str | None,
) -> str | None:
    """The commit ``ref`` (the default branch when ``None``) points at, or None when
    the repository or branch is gone."""
    path = (
        f"repositories/{int(repository_id)}"
        if repository_id is not None
        else f"repos/{quote(repository, safe='/')}"
    )
    with installation_credential(installation_id) as token:
        response = _send(
            "get",
            f"{API_URL}/{path}/commits/{quote(ref or 'HEAD', safe='/')}",
            headers={**_headers(token), "Accept": "application/vnd.github.sha"},
        )
    if response.status_code in (404, 422):
        return None
    if response.status_code in (403, 429):
        reset_at = _rate_limit_reset(response)
        if reset_at is not None:
            raise GitHubRateLimited(reset_at)
    if response.status_code != 200:
        raise GitHubAppError(
            "github_head_unreadable",
            "GitHub did not return the branch's head",
            retryable=response.status_code >= 500,
        )
    return response.text.strip() or None


def _rate_limit_reset(response: requests.Response) -> float | None:
    headers = response.headers
    retry_after = headers.get("Retry-After")
    limited = (
        headers.get("X-RateLimit-Remaining") == "0"
        or retry_after is not None
        or "rate limit" in (response.text or "").lower()
    )
    if not limited and response.status_code != 429:
        return None
    try:
        reset_at = (
            time.time() + float(retry_after)
            if retry_after is not None
            else float(headers.get("X-RateLimit-Reset") or 0)
        )
    except ValueError:
        reset_at = 0
    now = time.time()
    return reset_at if reset_at > now else now + 60


class GitHubSourceHost:
    def list_repositories(
        self, connection: IntegrationConnection, *, query: str, page: int
    ) -> RepositoryPage:
        return list_repositories(
            connection.external_project_name, query=query, page=page
        )

    def list_branches(
        self, connection: IntegrationConnection, *, repository_id: int
    ) -> list[Branch] | None:
        return list_branches(
            connection.external_project_name, repository_id=repository_id
        )
