"""Keep the network of an upgraded Standalone install's Python code evals.

Up to v1.68 Standalone ran Python code evals inside the app container, where
they could call an API or a webhook. The compose files now run them in the
`code-executor` container, without a network unless CODE_EXECUTOR_ALLOW_NETWORK
is true. The update writes `true` when all of these hold:

- the variable is unset in the env file and not exported in the shell;
- the install's app container maps `code-executor` to itself, as only the
  compose files of releases up to v1.68 did;
- code evals ran there: COMPOSE_PROFILES does not name `sandbox`, whose evals
  had no network, and CODE_EXECUTOR_URL names no executor of the operator's own.

A fresh install, an install made by this release and any value the operator
chose (including empty) keep what they have. bin/install does the same
(keep_eval_network in bin/lib/ports.sh).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

NAME = "CODE_EXECUTOR_ALLOW_NETWORK"
DEFAULT_URL = "http://code-executor:8060"
# HostConfig.ExtraHosts entries of an app container that runs code evals itself.
_IN_APP = ("code-executor:127.0.0.1", "code-executor=127.0.0.1")


def _sandbox_profile(value: object) -> bool:
    return "sandbox" in [name.strip() for name in str(value or "").split(",")]


def changes(
    env: Mapping[str, str],
    environ: Mapping[str, str],
    containers: Iterable[Mapping[str, Any]],
) -> dict[str, str]:
    """`{CODE_EXECUTOR_ALLOW_NETWORK: "true"}` to keep the network, or nothing.

    `containers` are Installation.containers() rows; their "extra_hosts" is the
    container's HostConfig.ExtraHosts (a row without it changes nothing).
    """

    if NAME in environ or NAME in env:
        return {}
    if any(
        _sandbox_profile(values.get("COMPOSE_PROFILES")) for values in (env, environ)
    ):
        return {}
    url = environ.get("CODE_EXECUTOR_URL", env.get("CODE_EXECUTOR_URL")) or DEFAULT_URL
    if url.strip().rstrip("/") != DEFAULT_URL:
        return {}
    in_app = any(
        row.get("service") == "app"
        and not row.get("oneoff")
        and any(entry in _IN_APP for entry in row.get("extra_hosts") or ())
        for row in containers
    )
    return {NAME: "true"} if in_app else {}


def kept_text(env_name: str) -> str:
    """What apply says after writing it."""

    return (
        f"Wrote {NAME}=true to {env_name}: this install's Python code evals could reach the network "
        "before, and the release runs them without one by default. Set it to false in "
        f"{env_name} to run them without a network"
    )
