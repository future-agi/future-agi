"""Find Compose overrides written for the UI image that ran as root.

Up to v1.68 the ``futureagi/frontend`` image ran as root and listened on 80
and 443. It now runs as uid 101 and listens on 8080 and 8443, and the shipped
Compose files publish 8080. An override with the old ports leaves a published
port with nothing behind it, and a TLS key only root can read stops the
container from starting. bin/update and bin/install ask here before they
restart anything.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping
from typing import Any

FRONTEND_SERVICE = "frontend"
FRONTEND_UID = 101
# Host ids from here on may be a rootless or remapped Docker's view of uid 101.
_REMAPPED_IDS = 65536
_GUIDE = "deploy/README.md › Native HTTPS for the gateway and dashboard"


def _port(value: Any) -> int | None:
    try:
        return int(str(value))
    except ValueError:
        return None


def _unserved_ports(service: Mapping[str, Any], env: Mapping[str, str]) -> str | None:
    http = (env.get("FRONTEND_HTTP_ENABLED") or "true") == "true"
    tls = env.get("FRONTEND_TLS_ENABLED") == "true"
    listening = []
    if http:
        listening.append(_port(env.get("FRONTEND_HTTP_PORT") or 8080))
    if tls:
        listening.append(_port(env.get("FRONTEND_TLS_PORT") or 8443))
    # Without HTTP, the shipped mapping to 8080 is meant to lead nowhere.
    ignored = set(listening) | (set() if http else {8080})
    unserved = sorted(
        {
            port
            for entry in service.get("ports") or []
            if isinstance(entry, Mapping)
            and (port := _port(entry.get("target"))) is not None
            and port not in ignored
        }
    )
    if not unserved or None in listening:
        return None
    return (
        "the frontend service publishes container port "
        f"{' and '.join(map(str, unserved))}, but with its settings the UI listens on "
        f"{' and '.join(map(str, listening)) or 'no port'}, so nothing would answer there. "
        "Up to v1.68 the UI image listened on 80 and 443; it now listens on 8080 and 8443. In your "
        'Compose override set FRONTEND_HTTP_PORT to "8080" and, for HTTPS, FRONTEND_TLS_PORT '
        f'to "8443", and publish 443:8443 ({_GUIDE})'
    )


def _host_path(service: Mapping[str, Any], path: str) -> str | None:
    """The host's file behind ``path``, when a bind mount holds it."""
    for volume in service.get("volumes") or []:
        if not isinstance(volume, Mapping) or volume.get("type") != "bind":
            continue
        source = str(volume.get("source") or "")
        target = str(volume.get("target") or "").rstrip("/")
        if source and path == target:
            return source
        if source and target and path.startswith(target + "/"):
            return os.path.join(source, path[len(target) + 1 :])
    return None


def _unreadable_key(service: Mapping[str, Any], env: Mapping[str, str]) -> str | None:
    # Docker Desktop shows bind mounts with the container's own ids, so only a
    # Linux host's ids say who may read the file.
    if (
        not sys.platform.startswith("linux")
        or env.get("FRONTEND_TLS_ENABLED") != "true"
    ):
        return None
    path = _host_path(service, env.get("FRONTEND_TLS_KEY_FILE") or "")
    if path is None:
        return None
    try:
        key = os.stat(path)
    except OSError:
        return None  # missing, or in a directory this user may not enter: cannot tell
    if max(key.st_uid, key.st_gid) >= _REMAPPED_IDS:
        return None
    if key.st_uid == FRONTEND_UID:
        readable = key.st_mode & stat.S_IRUSR
    elif key.st_gid == FRONTEND_UID:
        readable = key.st_mode & stat.S_IRGRP
    else:
        readable = key.st_mode & stat.S_IROTH
    if readable:
        return None
    return (
        f"the UI image ran as root up to v1.68 and now runs as uid {FRONTEND_UID}, which may not read "
        f"the dashboard's TLS key {path}, so the frontend would not start. Run "
        f"`sudo chown {FRONTEND_UID}:{FRONTEND_UID} {path}` first ({_GUIDE})"
    )


def frontend_listener_problems(services: Mapping[str, Any]) -> list[str]:
    """Why the UI of this release would not answer, from the rendered Compose services."""
    service = services.get(FRONTEND_SERVICE)
    # Another image or command (the dev server, say) listens as it likes.
    if not isinstance(service, Mapping) or any(
        service.get(key) for key in ("build", "command", "entrypoint")
    ):
        return []
    raw = service.get("environment")
    env = {
        str(name): "" if value is None else str(value)
        for name, value in (raw.items() if isinstance(raw, Mapping) else ())
    }
    found = (_unserved_ports(service, env), _unreadable_key(service, env))
    return [problem for problem in found if problem]


def main() -> int:
    """Read ``docker compose config --format json``; exit 1 with the problems, one per line."""
    try:
        config = json.load(sys.stdin)
        problems = frontend_listener_problems(config.get("services") or {})
    except (ValueError, AttributeError):
        return 0  # no readable configuration: `up` reports that itself
    for problem in problems:
        sys.stdout.write(problem + "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
