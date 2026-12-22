"""Keep the UI and the LLM gateway listening where they did before an update.

Releases up to v1.68.0 published the UI (:3000) and the LLM gateway (:8090) on
every interface. The compose files now publish them on FI_UI_BIND and
FI_GATEWAY_BIND, which default to 127.0.0.1, so an update alone would cut off
the browsers and SDK clients of an install reached from other machines. The
update writes 0.0.0.0 for a variable when all of these hold:

- it is unset (or empty) in the env file and not exported in the shell;
- a container of the install publishes that port on every interface today;
- the resolved Compose model (the release's compose files, the env file as it
  is) publishes it on 127.0.0.1, so the update would narrow it.

A fresh install, an install already on 127.0.0.1 and any value the operator
chose keep what they have. bin/install does the same (keep_wide_binds in
bin/lib/ports.sh).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any, Dict, List, Tuple

WIDE = "0.0.0.0"
LOOPBACK = "127.0.0.1"

# Each variable, with the (service, container port) pairs that publish it in
# Standalone (app) and Distributed (frontend, agentcc-gateway). Distributed's
# frontend listened on 80 in releases up to v1.68.0 and listens on 8080 now.
PORTS = {
    "FI_UI_BIND": (
        ("app", "3000/tcp"),
        ("frontend", "80/tcp"),
        ("frontend", "8080/tcp"),
    ),
    "FI_GATEWAY_BIND": (("app", "8080/tcp"), ("agentcc-gateway", "8080/tcp")),
}

# HostIp as `docker inspect` gives it for a port published on every interface:
# empty when the compose file names no address (as releases up to v1.68.0 did).
_EVERY_INTERFACE = ("", "0.0.0.0", "::")


def _wide(rows: object) -> bool:
    """Whether HostConfig.PortBindings rows of one port include every interface."""

    return isinstance(rows, list) and any(
        isinstance(row, Mapping) and row.get("HostIp", "") in _EVERY_INTERFACE
        for row in rows
    )


def _loopback(definition: object, port: str) -> bool:
    """Whether a resolved Compose service publishes `port` ("3000/tcp") on 127.0.0.1."""

    ports = definition.get("ports") if isinstance(definition, Mapping) else None
    return isinstance(ports, list) and any(
        isinstance(item, Mapping)
        and f"{item.get('target')}/{item.get('protocol') or 'tcp'}" == port
        and item.get("host_ip") == LOOPBACK
        for item in ports
    )


def changes(
    env: Mapping[str, str],
    environ: Mapping[str, str],
    containers: Iterable[Mapping[str, Any]],
    config: Callable[[], Mapping[str, Any]],
) -> Dict[str, str]:
    """The bind variables to write as 0.0.0.0 (empty when nothing changes).

    `containers` are Installation.containers() rows; their "published" is the
    container's HostConfig.PortBindings (a row without it changes nothing).
    `config` returns the resolved Compose model; it is called only when a
    container publishes a port on every interface.
    """

    rows = [row for row in containers if not row.get("oneoff")]
    wide: Dict[str, List[Tuple[str, str]]] = {}
    for name, ports in PORTS.items():
        if name in environ or (env.get(name) or "").strip():
            continue
        for row in rows:
            published = row.get("published")
            if not isinstance(published, Mapping):
                continue
            wide[name] = wide.get(name, []) + [
                (service, port)
                for service, port in ports
                if row.get("service") == service and _wide(published.get(port))
            ]
    wide = {name: pairs for name, pairs in wide.items() if pairs}
    if not wide:
        return {}
    services = config().get("services")
    if not isinstance(services, Mapping):
        return {}
    # The release may publish the service on another container port than the
    # running container (Distributed's frontend): any of the variable's ports.
    return {
        name: WIDE
        for name, pairs in wide.items()
        if any(
            _loopback(services.get(service), port)
            for service, port in PORTS[name]
            if service in {wide_service for wide_service, _ in pairs}
        )
    }


def kept_text(env_name: str, written: Mapping[str, str]) -> str:
    """What apply says after writing `written`: names and the fixed 0.0.0.0 only."""

    names = " and ".join(f"{name}={WIDE}" for name in sorted(written))
    return (
        f"Wrote {names} to {env_name}: this install published them on every "
        "interface before, and the release defaults them to 127.0.0.1. Set them "
        f"to 127.0.0.1 in {env_name} to keep them to this machine"
    )
