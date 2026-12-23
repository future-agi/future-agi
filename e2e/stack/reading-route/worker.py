"""Per-session worker for reading-route: runs the kit's real entry step and scripted calls.

Each session runs in its own process so os.environ and temporary secrets files are
isolated across concurrent tests. Writes session secrets only to a 0600 file inside
its per-session TemporaryDirectory; never prints or returns any credential value.
"""

from __future__ import annotations

import concurrent.futures
import errno
import http.client
import inspect
import json
import os
import re
import shlex
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

DIRECT_URL_ENV = "ALK_READING_DIRECT_GATEWAY_URL"
DIRECT_KEY_ENV = "ALK_READING_DIRECT_GATEWAY_API_KEY"
BACKEND_URL_ENVS = ("AGENTCC_BASE_URL", "ALK_CLAUDE_GATEWAY_URL")
BACKEND_KEY_ENVS = ("AGENTCC_API_KEY", "ALK_CLAUDE_GATEWAY_API_KEY")
REQUIRED_COMMAND_ENVS = (*BACKEND_URL_ENVS, *BACKEND_KEY_ENVS)

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_command_exports(command: str) -> dict[str, str]:
    """Extract leading shell ``export KEY='val' ... &&`` assignments prepended by Daytona."""
    prefix = command.split("&&", 1)[0] if "&&" in command else ""
    parsed: dict[str, str] = {}
    if not prefix.strip():
        return parsed
    try:
        tokens = shlex.split(prefix)
    except ValueError:
        return parsed
    in_export = False
    for token in tokens:
        if token == ";":
            in_export = False
            continue
        if token == "export":
            in_export = True
            continue
        if not in_export:
            continue
        name, sep, value = token.partition("=")
        if sep and _ENV_NAME_RE.match(name):
            parsed[name] = value
    return parsed


def swap_origin(url: str, replacement_base: str) -> str:
    """Replace scheme+netloc of ``url`` with ``replacement_base``, preserving path."""
    cleaned_url = (url or "").strip()
    cleaned_base = (replacement_base or "").strip()
    if not cleaned_url or not cleaned_base:
        return cleaned_url
    src = urlsplit(cleaned_url)
    dst = urlsplit(cleaned_base)
    base_path = dst.path.rstrip("/")
    kept_path = src.path
    merged_path = f"{base_path}{kept_path}" if base_path else kept_path
    return urlunsplit((dst.scheme, dst.netloc, merged_path, src.query, ""))


def _bind_loopback_ephemeral(sock: socket.socket) -> tuple[str, int]:
    """Bind ``sock`` to 127.0.0.2:0, falling back to 127.0.0.1:0 when unavailable."""
    try:
        sock.bind(("127.0.0.2", 0))
    except OSError as exc:
        if exc.errno != errno.EADDRNOTAVAIL:
            raise
        sock.bind(("127.0.0.1", 0))
    host, port = sock.getsockname()[:2]
    return str(host), int(port)


def allocate_closed_loopback_url(*, exclude_port: int | None = None) -> str:
    """Return an HTTP loopback URL on an ephemeral port nothing listens on."""
    for _ in range(16):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            host, port = _bind_loopback_ephemeral(sock)
        if exclude_port is None or host != "127.0.0.1" or port != exclude_port:
            return f"http://{host}:{port}"
    raise RuntimeError("unable to allocate a distinct closed loopback port")


class _StalledLoopbackListener:
    """TCP loopback listener that accepts connections and never sends bytes."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._host, self._port = _bind_loopback_ephemeral(self._sock)
            self._sock.listen(16)
            self._sock.settimeout(0.2)
        except Exception:
            self._sock.close()
            raise
        self._stop = threading.Event()
        self._clients_lock = threading.Lock()
        self._clients: list[socket.socket] = []
        self._thread = threading.Thread(
            target=self._accept_loop,
            name="reading-route-stall",
            daemon=True,
        )
        self._thread.start()

    @property
    def url(self) -> str:
        return f"https://{self._host}:{self._port}"

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._clients_lock:
                if self._stop.is_set():
                    try:
                        conn.close()
                    except OSError:
                        pass
                    break
                self._clients.append(conn)

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for conn in clients:
            try:
                conn.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)


def _serialize_json_body(body: dict[str, Any], pad_bytes: int = 0) -> bytes:
    """Serialize a JSON object, optionally padding with RFC 8259 whitespace to ``pad_bytes``."""
    encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
    if pad_bytes <= 0 or len(encoded) >= pad_bytes:
        return encoded
    if not encoded.endswith(b"}"):
        raise ValueError("JSON body must serialize to a JSON object")
    needed = pad_bytes - len(encoded)
    return encoded[:-1] + (b" " * needed) + b"}"


def _resolve_endpoints(url: str) -> set[tuple[str, int]]:
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host:
        return set()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    endpoints: set[tuple[str, int]] = {(host, port)}
    try:
        for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            sockaddr = info[4]
            if isinstance(sockaddr, tuple) and len(sockaddr) >= 2:
                endpoints.add((str(sockaddr[0]), int(sockaddr[1])))
    except OSError:
        pass
    return endpoints


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    out = text
    for value in secrets:
        if value:
            out = out.replace(value, "[redacted]")
    return out


def _post_json(
    base_url: str,
    api_key: str,
    path: str,
    body: dict[str, Any],
    *,
    timeout: float,
    secrets: tuple[str, ...],
    pad_bytes: int = 0,
) -> dict[str, Any]:
    parsed = urlsplit(base_url.rstrip("/"))
    full_path = f"{parsed.path.rstrip('/')}/{path.lstrip('/')}"
    payload = _serialize_json_body(body, pad_bytes)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    started = time.monotonic()
    conn: http.client.HTTPConnection | None = None
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(
                parsed.hostname or "", parsed.port or 443, timeout=timeout
            )
        else:
            conn = http.client.HTTPConnection(
                parsed.hostname or "", parsed.port or 80, timeout=timeout
            )
        conn.request("POST", full_path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        return {
            "status": resp.status,
            "contentType": resp.getheader("content-type", ""),
            "hasGatewayRequestId": bool(resp.getheader("x-agentcc-request-id")),
            "body": _scrub(raw[:4096], secrets),
            "elapsedMs": elapsed_ms,
            "requestBytes": len(payload),
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 - report error cleanly without secrets
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        return {
            "status": None,
            "contentType": "",
            "hasGatewayRequestId": False,
            "body": "",
            "elapsedMs": elapsed_ms,
            "requestBytes": len(payload),
            "error": _scrub(f"{type(exc).__name__}: {exc}", secrets),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                conn = None


def _write_line(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    init_line = sys.stdin.readline()
    if not init_line:
        return 1
    init = json.loads(init_line)
    raw_secrets = init.get("secrets") or {}
    command = str(init.get("command") or "")
    platform_url = str(init.get("platformUrl") or os.environ.get("PLATFORM_URL") or "")
    swap_dead = bool(init.get("swapDeadDirectGateway"))
    swap_stalled = bool(init.get("swapStalledDirectGateway"))
    if swap_dead and swap_stalled:
        raise ValueError(
            "swapDeadDirectGateway and swapStalledDirectGateway are mutually exclusive"
        )
    connect_timeout_raw = init.get("connectTimeoutSeconds")
    connect_timeout_seconds: float | None = None
    if connect_timeout_raw is not None:
        connect_timeout_seconds = float(connect_timeout_raw)
        if connect_timeout_seconds <= 0:
            raise ValueError("connectTimeoutSeconds must be positive")

    command_env = parse_command_exports(command)
    command_has_four_names = all(
        bool(command_env.get(k)) for k in REQUIRED_COMMAND_ENVS
    )
    command_has_direct_names = (
        DIRECT_URL_ENV in command_env
        or DIRECT_KEY_ENV in command_env
        or DIRECT_URL_ENV in command
        or DIRECT_KEY_ENV in command
    )

    swapped_secrets = {
        str(k): str(v) for k, v in raw_secrets.items() if isinstance(v, str)
    }
    swapped_command_env = dict(command_env)

    # Swap 1: backend public address -> stack PLATFORM_URL, preserving path.
    for key in BACKEND_URL_ENVS:
        if swapped_secrets.get(key):
            swapped_secrets[key] = swap_origin(swapped_secrets[key], platform_url)
        if swapped_command_env.get(key):
            swapped_command_env[key] = swap_origin(
                swapped_command_env[key], platform_url
            )

    # Swap 2: when requested, point direct gateway at a closed or stalled loopback endpoint.
    stalled_listener: _StalledLoopbackListener | None = None
    if swap_stalled and swapped_secrets.get(DIRECT_URL_ENV):
        stalled_listener = _StalledLoopbackListener()
        swapped_secrets[DIRECT_URL_ENV] = stalled_listener.url
    elif swap_dead and swapped_secrets.get(DIRECT_URL_ENV):
        swapped_secrets[DIRECT_URL_ENV] = allocate_closed_loopback_url()

    try:
        return _run_worker(
            raw_secrets=raw_secrets,
            swapped_secrets=swapped_secrets,
            swapped_command_env=swapped_command_env,
            command_has_four_names=command_has_four_names,
            command_has_direct_names=command_has_direct_names,
            swap_dead=swap_dead,
            swap_stalled=swap_stalled,
            connect_timeout_seconds=connect_timeout_seconds,
        )
    finally:
        if stalled_listener is not None:
            stalled_listener.close()


def _run_worker(
    *,
    raw_secrets: dict[str, Any],
    swapped_secrets: dict[str, str],
    swapped_command_env: dict[str, str],
    command_has_four_names: bool,
    command_has_direct_names: bool,
    swap_dead: bool,
    swap_stalled: bool,
    connect_timeout_seconds: float | None,
) -> int:

    # Populate os.environ from the recorded reading command (never direct names).
    for key in (
        *REQUIRED_COMMAND_ENVS,
        "ALK_HARNESS_MODEL",
        "HARNESS_OBSERVABILITY",
        "ALK_READING_MAX_DURATION_SECONDS",
        "ALK_READING_MAX_MODEL_CALLS",
    ):
        if key in swapped_command_env:
            os.environ[key] = swapped_command_env[key]

    direct_url = swapped_secrets.get(DIRECT_URL_ENV, "")
    direct_key = swapped_secrets.get(DIRECT_KEY_ENV, "")
    backend_url = (
        swapped_secrets.get("ALK_CLAUDE_GATEWAY_URL")
        or swapped_secrets.get("AGENTCC_BASE_URL")
        or swapped_command_env.get("ALK_CLAUDE_GATEWAY_URL")
        or swapped_command_env.get("AGENTCC_BASE_URL")
        or ""
    )
    backend_key = (
        swapped_secrets.get("ALK_CLAUDE_GATEWAY_API_KEY")
        or swapped_secrets.get("AGENTCC_API_KEY")
        or swapped_command_env.get("ALK_CLAUDE_GATEWAY_API_KEY")
        or swapped_command_env.get("AGENTCC_API_KEY")
        or ""
    )

    gateway_endpoints = _resolve_endpoints(direct_url) if direct_url else set()
    backend_endpoints = _resolve_endpoints(backend_url) if backend_url else set()
    connect_lock = threading.Lock()
    connect_counts = {"gateway": 0, "backend": 0}

    def _audit_connect(event: str, args: tuple[Any, ...]) -> None:
        if event != "socket.connect" or len(args) < 2:
            return
        addr = args[1]
        if not isinstance(addr, tuple) or len(addr) < 2:
            return
        pair = (str(addr[0]), int(addr[1]))
        with connect_lock:
            if pair in gateway_endpoints:
                connect_counts["gateway"] += 1
            elif pair in backend_endpoints:
                connect_counts["backend"] += 1

    sys.addaudithook(_audit_connect)

    import fi.alk.harness.hosted_authoring_entrypoint as entrypoint

    secret_values: list[str] = []
    for mapping in (raw_secrets, swapped_secrets, swapped_command_env):
        for key, value in mapping.items():
            if (
                any(part in key.upper() for part in ("KEY", "TOKEN", "SECRET"))
                and value
            ):
                secret_values.append(value)

    route = None
    with tempfile.TemporaryDirectory(prefix="reading-route-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        secrets_path = tmp_path / "secrets.json"
        sim_secrets_path = tmp_path / "simulator-secrets.json"
        secrets_path.write_text("{}", encoding="utf-8")
        sim_secrets_path.write_text(
            json.dumps(swapped_secrets, separators=(",", ":")), encoding="utf-8"
        )
        os.chmod(secrets_path, 0o600)
        os.chmod(sim_secrets_path, 0o600)

        entrypoint._SECRETS_PATH = secrets_path
        entrypoint._SIMULATOR_SECRETS_PATH = sim_secrets_path

        _all_values, gateway_values = entrypoint.configure_authoring_credentials()
        if connect_timeout_seconds is not None:
            import fi.alk.harness.model_route as model_route_mod

            orig_init = model_route_mod.ModelRoute.__init__
            sig_default = (
                inspect.signature(orig_init).parameters["connect_timeout"].default
            )
            kit_default = max(
                float(model_route_mod.CONNECT_TIMEOUT_SECONDS),
                float(sig_default),
            )

            def _init_with_connect_timeout(
                route_self: Any, *args: Any, **kwargs: Any
            ) -> None:
                # Honor the shorter test timeout only while the kit default stays <= 10 s,
                # so raising the kit default still fails the stalled-connect check.
                if "connect_timeout" not in kwargs and kit_default <= 10.0:
                    kwargs["connect_timeout"] = connect_timeout_seconds
                orig_init(route_self, *args, **kwargs)

            model_route_mod.ModelRoute.__init__ = _init_with_connect_timeout  # type: ignore[method-assign]
            try:
                route = entrypoint.start_model_route(gateway_values)
            finally:
                model_route_mod.ModelRoute.__init__ = orig_init  # type: ignore[method-assign]
        else:
            route = entrypoint.start_model_route(gateway_values)
        if route is not None:
            secret_values.append(route.local_token)

        secrets_tuple = tuple(sorted(set(secret_values), key=len, reverse=True))
        direct_env_absent = (
            DIRECT_URL_ENV not in os.environ and DIRECT_KEY_ENV not in os.environ
        )
        env_urls_match = bool(
            os.environ.get("ALK_CLAUDE_GATEWAY_URL")
            and os.environ.get("ALK_CLAUDE_GATEWAY_URL")
            == os.environ.get("AGENTCC_BASE_URL")
        )
        env_keys_match = bool(
            os.environ.get("ALK_CLAUDE_GATEWAY_API_KEY")
            and os.environ.get("ALK_CLAUDE_GATEWAY_API_KEY")
            == os.environ.get("AGENTCC_API_KEY")
        )
        _write_line(
            {
                "ready": True,
                "routeActive": route is not None,
                "usingBackend": bool(route.using_backend)
                if route is not None
                else True,
                "directEnvAbsent": direct_env_absent,
                "envUrlsMatch": env_urls_match,
                "envKeysMatch": env_keys_match,
                "commandHasFourNames": command_has_four_names,
                "commandHasDirectNames": command_has_direct_names,
                "swapDeadDirectGateway": swap_dead,
                "swapStalledDirectGateway": swap_stalled,
            }
        )

        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                msg = json.loads(line)
                op = msg.get("op")
                if op == "close":
                    _write_line({"closed": True})
                    return 0
                if op == "status":
                    with connect_lock:
                        counts = dict(connect_counts)
                    _write_line(
                        {
                            "routeActive": route is not None,
                            "usingBackend": (
                                bool(route.using_backend) if route is not None else True
                            ),
                            "directEnvAbsent": (
                                DIRECT_URL_ENV not in os.environ
                                and DIRECT_KEY_ENV not in os.environ
                            ),
                            "connectCounts": counts,
                        }
                    )
                    continue
                if op == "call":
                    requests_spec = msg.get("requests") or []
                    concurrent_mode = bool(msg.get("concurrent"))
                    timeout = float(msg.get("timeoutSeconds") or 30.0)
                    top_pad_bytes = int(msg.get("padBytes") or 0)
                    route_url = os.environ.get("ALK_CLAUDE_GATEWAY_URL", "")
                    route_key = os.environ.get("ALK_CLAUDE_GATEWAY_API_KEY", "")

                    def _run_one(
                        item: dict[str, Any],
                        barrier: threading.Barrier | None,
                        *,
                        cur_route_url: str = route_url,
                        cur_route_key: str = route_key,
                        cur_timeout: float = timeout,
                        cur_top_pad: int = top_pad_bytes,
                    ) -> dict[str, Any]:
                        target = str(item.get("target") or "route")
                        if target == "backend":
                            url, key = backend_url, backend_key
                        elif target == "gateway":
                            url, key = direct_url, direct_key
                        else:
                            url, key = cur_route_url, cur_route_key
                        path = str(item.get("path") or "/v1/messages")
                        item_pad = int(item.get("padBytes") or cur_top_pad or 0)
                        body = dict(item.get("body") or {})
                        if barrier is not None:
                            try:
                                barrier.wait(timeout=10.0)
                            except threading.BrokenBarrierError:
                                pass
                        return _post_json(
                            url,
                            key,
                            path,
                            body,
                            timeout=cur_timeout,
                            secrets=secrets_tuple,
                            pad_bytes=item_pad,
                        )

                    with connect_lock:
                        before = dict(connect_counts)

                    if concurrent_mode and len(requests_spec) > 1:
                        barrier = threading.Barrier(len(requests_spec))
                        with concurrent.futures.ThreadPoolExecutor(
                            max_workers=len(requests_spec)
                        ) as pool:
                            futures = [
                                pool.submit(_run_one, item, barrier)
                                for item in requests_spec
                            ]
                            results = [f.result() for f in futures]
                    else:
                        results = []
                        for item in requests_spec:
                            with connect_lock:
                                step_before = dict(connect_counts)
                            res = _run_one(item, None)
                            with connect_lock:
                                step_after = dict(connect_counts)
                            res["gatewayConnectsDelta"] = (
                                step_after["gateway"] - step_before["gateway"]
                            )
                            res["backendConnectsDelta"] = (
                                step_after["backend"] - step_before["backend"]
                            )
                            results.append(res)

                    with connect_lock:
                        after = dict(connect_counts)

                    _write_line(
                        {
                            "results": results,
                            "usingBackend": (
                                bool(route.using_backend) if route is not None else True
                            ),
                            "directEnvAbsent": (
                                DIRECT_URL_ENV not in os.environ
                                and DIRECT_KEY_ENV not in os.environ
                            ),
                            "gatewayConnectsDelta": after["gateway"]
                            - before["gateway"],
                            "backendConnectsDelta": after["backend"]
                            - before["backend"],
                            "connectCounts": after,
                        }
                    )
                    continue
                _write_line({"error": f"unknown op: {op}"})
        finally:
            if route is not None:
                route.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
