"""How a remote scorer's addresses are shown.

People who may edit a workspace's scorers read them in full. Everybody else reads
the scheme, host and port, with ``HIDDEN`` in place of the rest. Stored definitions,
versions and calls always hold the full address.
"""

from typing import Any
from urllib.parse import urlsplit

from tfc.middleware.workspace_context import get_current_user
from tfc.permissions.utils import is_read_only_user

HIDDEN = "****"


def shortened_address(url: Any) -> str:
    """Scheme, host and port of ``url``; ``HIDDEN`` marks that there is more."""
    try:
        parsed = urlsplit(url)
        host = parsed.netloc.rsplit("@", 1)[-1]
        origin = f"{parsed.scheme}://{host}" if parsed.scheme and host else ""
    except (AttributeError, TypeError, ValueError):
        origin = ""
    if not origin:
        return HIDDEN
    return url if url in (origin, f"{origin}/") else f"{origin}/{HIDDEN}"


def is_shortened_address(url: Any) -> bool:
    return isinstance(url, str) and HIDDEN in url


def shortened_definition(remote: dict) -> dict:
    """A copy of a remote definition with its scorer and token addresses shortened."""
    shown = dict(remote)
    if shown.get("url"):
        shown["url"] = shortened_address(shown["url"])
    auth = shown.get("auth")
    if isinstance(auth, dict) and isinstance(auth.get("oauth"), dict):
        oauth = dict(auth["oauth"])
        if oauth.get("token_url"):
            oauth["token_url"] = shortened_address(oauth["token_url"])
            shown["auth"] = {**auth, "oauth": oauth}
    return shown


def shortened_config(config: Any) -> Any:
    """An evaluator config, or a version's snapshot of one, as shown to a reader."""
    if not isinstance(config, dict):
        return config
    shown = dict(config)
    if isinstance(shown.get("remote"), dict):
        shown["remote"] = shortened_definition(shown["remote"])
    # A snapshot may hold the config one level down (see remote_eval.version_config).
    if isinstance(shown.get("config"), dict):
        shown["config"] = shortened_config(shown["config"])
    return shown


def reads_full_addresses(request=None) -> bool:
    """Whether the caller may edit the workspace's scorers, the rule for saving one."""
    user = getattr(request, "user", None) or get_current_user()
    if user is None or not user.is_authenticated:
        return False
    return not is_read_only_user(user, getattr(request, "workspace", None))


def config_for_reader(config: Any, request=None) -> Any:
    """``config`` as the caller may read it."""
    shown = shortened_config(config)
    return config if shown == config or reads_full_addresses(request) else shown
