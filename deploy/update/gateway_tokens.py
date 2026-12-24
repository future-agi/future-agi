"""The gateway credential rule bin/update shares with bin/install.

The LLM gateway (v1.68.0 and later) refuses to start on an AGENTCC_ADMIN_TOKEN
or AGENTCC_INTERNAL_API_KEY that is or contains a default published in this
repository, compared in lower case, or is a CHANGEME- placeholder. A
Distributed install made before bin/install generated them has neither in
.env, so Compose hands the app and the gateway the published defaults.
bin/install replaces such a value (bin/lib/secrets.sh
replace_published_gateway_tokens); bin/update applies the same rule before a
manual update (apply.Updater), so the release's gateway starts. Nothing but
the env file keeps either value: the app and the gateway read both at every
start, and the compose files derive AGENTCC_CONTROL_PLANE_TOKEN from
AGENTCC_ADMIN_TOKEN, so a new value needs only the restart the update does.

The rule, for each name: a CHANGEME- value, or one that contains a published
default in any case, gets a new 64-hex value; so does an unset or empty one on
Distributed, where Compose falls back to the published default. Standalone's
start script makes per-start values for empty keys, so an empty key stays
empty there. Any other value is the operator's and never changes.

PUBLISHED is the gateway's publishedAdminTokens
(agentcc-gateway/internal/config/admin_token.go) and
bin/lib/published-gateway-tokens.txt, which bin/install reads; this package
must not read outside deploy/update, so it keeps its own copy.
deploy/tests/test_gateway_token_rotation.py keeps the copies equal.

Nothing here writes a file or prints a value: messages name variables only.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping, Sequence

ADMIN_TOKEN = "AGENTCC_ADMIN_TOKEN"
INTERNAL_API_KEY = "AGENTCC_INTERNAL_API_KEY"
NAMES = (ADMIN_TOKEN, INTERNAL_API_KEY)
PUBLISHED = (
    "agentcc-admin-secret",
    "local-dev-only-admin-token-replace-me",
    "local-dev-only-shared-secret-replace-me",
    "your-secret-admin-token",
    "test-admin-secret",
    "fi-internal-dev-key-change-in-prod",
    "test-webhook-secret",
)
PLACEHOLDER_PREFIX = "CHANGEME-"
_NEW = re.compile(r"[0-9a-f]{64}")


class GatewayTokensRefused(ValueError):
    """The rule cannot be applied here; the message names variables only."""


def replaced(value: str | None, *, distributed: bool) -> bool:
    """Whether the rule replaces this value (None: unset)."""

    if not value:
        return distributed
    if value.startswith(PLACEHOLDER_PREFIX):
        return True
    lower = value.lower()
    return any(published in lower for published in PUBLISHED)


def pending(
    env: Mapping[str, str], environ: Mapping[str, str], *, distributed: bool
) -> list[str]:
    """The names whose env file value the rule replaces, in NAMES order.

    A name exported in the shell is the shell's: Compose prefers it to the env
    file. One the rule would replace is refused, as bin/install refuses it;
    any other export is left alone.
    """

    exported = [
        name
        for name in NAMES
        if name in environ and replaced(environ[name], distributed=distributed)
    ]
    if exported:
        raise GatewayTokensRefused(exported_text(exported))
    return [
        name
        for name in NAMES
        if name not in environ and replaced(env.get(name), distributed=distributed)
    ]


def new_token() -> str:
    try:
        value = secrets.token_hex(32)
        if isinstance(value, str) and _NEW.fullmatch(value):
            return value
    except Exception:
        pass
    raise GatewayTokensRefused("could not generate a new gateway credential")


def _listed(names: Sequence[str]) -> str:
    return " and ".join(names)


def exported_text(names: Sequence[str]) -> str:
    """Why a shell export is refused, and what to do: names only."""

    listed = _listed(names)
    verb = "is" if len(names) == 1 else "are"
    return (
        f"{listed} {verb} set in your shell to a value the LLM gateway refuses "
        "(empty, a CHANGEME- placeholder or a default published in this "
        "repository), and Docker Compose prefers the shell to the env file. Run "
        f"`unset {' '.join(names)}` and run bin/update again: it then writes a new "
        "value to the env file. Nothing was changed"
    )


def set_text(names: Sequence[str], env_name: str) -> str:
    """What apply says once the step's env commit is accepted: names only."""

    return (
        f"Set {_listed(names)} to new values in a change of {env_name} of its own "
        "made before the rollout: the LLM gateway refuses the previous ones (empty, "
        "a CHANGEME- placeholder or a default published in this repository). "
        f"Anything outside this install that used them needs the new values from "
        f"{env_name}"
    )
