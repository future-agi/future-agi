"""A throwaway TrajectDB for the live builder tests."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.client import TrajectDbClient

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)


def free_ports(count: int) -> list[int]:
    with contextlib.ExitStack() as stack:
        probes = [stack.enter_context(socket.socket()) for _ in range(count)]
        for probe in probes:
            probe.bind(("127.0.0.1", 0))
        return [probe.getsockname()[1] for probe in probes]


_CERTIFICATES = """[req]
distinguished_name = dn
[dn]
[ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
[server]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = DNS:trajectdb,DNS:localhost,IP:127.0.0.1
"""


def certificate(folder: Path) -> tuple[Path, Path, Path]:
    """``(CA, certificate, key)``, made as ``deploy/setup.sh`` makes them."""
    config, ca, ca_key, cert, key, request = (folder / n for n in ("openssl.cnf", "ca.crt", "ca.key", "tls.crt", "tls.key", "tls.csr"))
    config.write_text(_CERTIFICATES)
    new = ("-newkey", "rsa:3072", "-nodes", "-sha256", "-config", config)
    for command in (
        ("req", "-x509", *new, "-days", "2", "-extensions", "ca", "-subj", "/CN=test-ca", "-keyout", ca_key, "-out", ca),
        ("req", "-new", *new, "-subj", "/CN=trajectdb", "-keyout", key, "-out", request),
        ("x509", "-req", "-sha256", "-days", "2", "-in", request, "-CA", ca, "-CAkey", ca_key, "-set_serial", "1", "-extfile", config, "-extensions", "server", "-out", cert),
    ):
        subprocess.run(["openssl", *map(str, command)], check=True, capture_output=True)
    return ca, cert, key


@contextlib.contextmanager
def trajectdb(name: str, *options: str, api_key: str = "") -> Iterator[TrajectDbClient]:
    """A server of its own, on free ports, with every schema file applied. It
    and its data are gone at the end. One that does not start fails the test."""
    folder = Path(tempfile.mkdtemp(prefix=f"fagi-tdb-{name}-", dir="/tmp"))
    port, health = free_ports(2)
    url = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with (folder / "server.log").open("w") as log:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(folder / "db")]
            + ["--bind", f"127.0.0.1:{port}", "--health-bind", f"127.0.0.1:{health}"]
            + ["--max-query-memory-mb", "512", *options],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(
        url, credential=(lambda: api_key) if api_key else None, timeout_seconds=30
    )
    try:
        for _ in range(600):
            try:
                client.select_one()
                break
            except Exception:
                output = (folder / "server.log").read_text()[-2000:]
                assert process.poll() is None, output
                time.sleep(0.1)
        else:
            raise AssertionError("TrajectDB did not become ready")
        SchemaApplier(TrajectDBHTTP(url, api_key=api_key)).apply()
        yield client
    finally:
        client.close()
        process.kill()
        process.wait(timeout=10)
        shutil.rmtree(folder, ignore_errors=True)
