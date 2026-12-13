"""Short-lived, single-use Slack OAuth installation state."""

import hashlib
import hmac
import re
import secrets
from urllib.parse import urlencode, urlsplit

import requests
from django.conf import settings

from integrations.models import IntegrationConnection, IntegrationPlatform
from integrations.services.oauth_state import consume_state, issue_state, read_state

AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
ACCESS_URL = "https://slack.com/api/oauth.v2.access"
SCOPES = "channels:read,channels:join,groups:read,chat:write"
STATE_TTL_SECONDS = 600
STATE_SALT = "integrations.slack.oauth.v1"


def slack_redirect_uri() -> str:
    return getattr(settings, "SLACK_REDIRECT_URI", "") or (
        f"{settings.BASE_URL.rstrip('/')}/integrations/slack/callback/"
    )


STATE_CACHE_PREFIX = "slack-oauth-state"
# The browser that starts an install holds a random value in an HttpOnly
# cookie; the state keeps only its hash, and the callback must present it.
# Over https the cookie carries the __Host- prefix so only this host sets it.
BROWSER_COOKIE = "fai_slack_b"
BROWSER_COOKIE_SECURE = "__Host-fai_slack_b"
_BROWSER_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")


def cookie_secure() -> bool:
    return urlsplit(settings.BASE_URL or "").scheme.lower() == "https"


def browser_cookie_name() -> str:
    return BROWSER_COOKIE_SECURE if cookie_secure() else BROWSER_COOKIE


def new_browser_value() -> str:
    return secrets.token_urlsafe(32)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def start_slack_install(
    *, organization, workspace, user, connection_id=None, browser_value=None
) -> dict:
    """Return a Slack consent URL for this specific user/org/workspace.

    ``connection_id`` rotates an existing Slack installation after consent.
    State is signed, expires after ten minutes, is consumed once, and is bound
    to the browser that holds ``browser_value`` (also returned, so the caller
    can set it as a cookie on its response).
    """
    client_id = getattr(settings, "SLACK_CLIENT_ID", "")
    if not client_id or not getattr(settings, "SLACK_CLIENT_SECRET", ""):
        raise ValueError("Slack OAuth is not configured.")
    if (
        not organization
        or not workspace
        or workspace.organization_id != organization.id
        or not user
        or not user.is_authenticated
        or not user.can_write_to_workspace(workspace)
    ):
        raise ValueError("A valid user and workspace are required to connect Slack.")
    if (
        connection_id is not None
        and not IntegrationConnection.objects.filter(
            id=connection_id,
            organization=organization,
            workspace=workspace,
            platform=IntegrationPlatform.SLACK,
            deleted=False,
        ).exists()
    ):
        raise ValueError("Slack connection was not found in this workspace.")

    if not browser_value or not _BROWSER_VALUE.fullmatch(browser_value):
        browser_value = new_browser_value()
    state = issue_state(
        {
            "browser_hash": _digest(browser_value),
            "user_id": str(user.pk),
            "organization_id": str(organization.pk),
            "workspace_id": str(workspace.pk),
            "connection_id": str(connection_id) if connection_id else None,
        },
        salt=STATE_SALT,
        cache_prefix=STATE_CACHE_PREFIX,
        ttl_seconds=STATE_TTL_SECONDS,
        label="Slack",
    )
    authorize_url = getattr(settings, "SLACK_OAUTH_AUTHORIZE_URL", "") or AUTHORIZE_URL
    authorization_url = f"{authorize_url}?{urlencode({'client_id': client_id, 'scope': SCOPES, 'redirect_uri': slack_redirect_uri(), 'state': state})}"
    return {"authorization_url": authorization_url, "browser_value": browser_value}


def consume_slack_state(state: str, *, browser_value: str = "") -> dict:
    """Verify and consume a signed state before exchanging an OAuth code.

    The browser completing the flow must present the value that was issued to
    the browser that started it; a mismatch leaves the state unused.
    """
    context = read_state(
        state,
        salt=STATE_SALT,
        cache_prefix=STATE_CACHE_PREFIX,
        ttl_seconds=STATE_TTL_SECONDS,
        label="Slack",
    )
    if not browser_value or not hmac.compare_digest(
        _digest(browser_value), context.get("browser_hash") or ""
    ):
        raise ValueError("Slack installation was started in a different browser.")
    return consume_state(
        state,
        salt=STATE_SALT,
        cache_prefix=STATE_CACHE_PREFIX,
        ttl_seconds=STATE_TTL_SECONDS,
        label="Slack",
    )


def exchange_slack_code(code: str) -> dict:
    """Exchange the authorization code for a Slack bot installation."""
    api_base = getattr(settings, "SLACK_API_URL", "")
    access_url = f"{api_base.rstrip('/')}/oauth.v2.access" if api_base else ACCESS_URL
    try:
        response = requests.post(
            access_url,
            data={
                "client_id": settings.SLACK_CLIENT_ID,
                "client_secret": settings.SLACK_CLIENT_SECRET,
                "code": code,
                "redirect_uri": slack_redirect_uri(),
            },
            timeout=15,
        )
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise ValueError("Could not finish Slack installation.") from exc
    if not isinstance(body, dict):
        raise ValueError("Slack did not return a valid bot installation.")
    token = body.get("access_token", "")
    if body.get("refresh_token") or body.get("expires_in"):
        raise ValueError("Slack token rotation is not supported by this integration.")
    team = body.get("team") or {}
    granted_scopes = set((body.get("scope") or "").split(","))
    if (
        not body.get("ok")
        or not token.startswith("xoxb-")
        or not isinstance(team, dict)
        or not team.get("id")
        or not set(SCOPES.split(",")).issubset(granted_scopes)
    ):
        raise ValueError("Slack did not return a valid bot installation.")
    return {
        "bot_token": token,
        "team_id": team["id"],
        "team_name": team.get("name", ""),
        "bot_user_id": body.get("bot_user_id", ""),
        "scope": body.get("scope", ""),
    }
