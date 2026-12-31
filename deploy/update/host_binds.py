"""Keep the UI and the LLM gateway listening where they did before an update.

Releases up to v1.68.0 published the UI (:3000) and the LLM gateway (:8090) on
every interface (IPv4 and IPv6). The compose files publish them on FI_UI_BIND and
FI_GATEWAY_BIND, every interface when unset, so the update writes nothing for
them. An operator's override file or another release can still resolve an unset
bind to 127.0.0.1, which would cut off the browsers and SDK clients of an install
reached from other machines. The update then preserves the existing wide bind for
a variable, when all of these hold:

- it is unset in the env file and not exported in the shell;
- a container of the install publishes that port on every interface today;
- the resolved Compose model (the release's compose files, the env file as it
  is) publishes it on 127.0.0.1, so the update would narrow it.

The value written matches the existing binding: empty (`""`) for dual-stack
every-interface bindings (`HostIp` `""`, or both `0.0.0.0` and `::`), `0.0.0.0`
for IPv4-only wildcard, and `::` for IPv6-only wildcard. A fresh install, an
install already on 127.0.0.1 and any value the operator chose (including empty)
keep what they have. bin/install does the same (keep_wide_binds in
bin/lib/ports.sh).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any, Dict, List, Optional, Tuple

WIDE = "0.0.0.0"
WIDE_DUAL = ""
WIDE_V6 = "::"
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


def _wide_value(rows: object) -> Optional[str]:
    """Bind value preserving every-interface PortBindings rows, or None."""

    if not isinstance(rows, list):
        return None
    ips = {
        row.get("HostIp", "")
        for row in rows
        if isinstance(row, Mapping) and row.get("HostIp", "") in _EVERY_INTERFACE
    }
    if not ips:
        return None
    if "" in ips or ("0.0.0.0" in ips and "::" in ips):
        return WIDE_DUAL
    if "0.0.0.0" in ips:
        return WIDE
    return WIDE_V6


def _merge_wide(values: Iterable[str]) -> str:
    """Combine wide bind values observed across matching containers."""

    found = set(values)
    if WIDE_DUAL in found or (WIDE in found and WIDE_V6 in found):
        return WIDE_DUAL
    if WIDE in found:
        return WIDE
    return WIDE_V6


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
    """The bind variables to write to preserve wide binds (empty when nothing changes).

    `containers` are Installation.containers() rows; their "published" is the
    container's HostConfig.PortBindings (a row without it changes nothing).
    `config` returns the resolved Compose model; it is called only when a
    container publishes a port on every interface.
    """

    rows = [row for row in containers if not row.get("oneoff")]
    wide: Dict[str, List[Tuple[str, str, str]]] = {}
    for name, ports in PORTS.items():
        if name in environ or name in env:
            continue
        for row in rows:
            published = row.get("published")
            if not isinstance(published, Mapping):
                continue
            for service, port in ports:
                if row.get("service") != service:
                    continue
                value = _wide_value(published.get(port))
                if value is not None:
                    wide.setdefault(name, []).append((service, port, value))
    if not wide:
        return {}
    services = config().get("services")
    if not isinstance(services, Mapping):
        return {}
    # The release may publish the service on another container port than the
    # running container (Distributed's frontend): any of the variable's ports.
    return {
        name: _merge_wide(val for _, _, val in triples)
        for name, triples in wide.items()
        if any(
            _loopback(services.get(service), port)
            for service, port in PORTS[name]
            if service in {wide_service for wide_service, _, _ in triples}
        )
    }


def kept_text(env_name: str, written: Mapping[str, str]) -> str:
    """What apply says after writing `written`: names and fixed bind values only."""

    parts = []
    for name in sorted(written):
        value = written[name]
        if value == WIDE_DUAL:
            parts.append(f"{name}= (all IPv4/IPv6 interfaces)")
        else:
            parts.append(f"{name}={value}")
    names = " and ".join(parts)
    return (
        f"Wrote {names} to {env_name}: this install published them on every "
        "interface before, and the release defaults them to 127.0.0.1. Set them "
        f"to 127.0.0.1 in {env_name} to keep them to this machine"
    )
