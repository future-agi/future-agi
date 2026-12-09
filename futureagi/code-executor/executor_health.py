"""Container health probe: GET /health (or the path given) over the executor's Unix socket.

Exit 0 when the server answers 200, 1 otherwise. Docker's HEALTHCHECK and the
Compose services run it inside the container. The probe needs no TCP connection to
the executor's own port, which the egress policy refuses to the uid the server and
the evals share, and eval code cannot open a Unix socket (egress_guard's filter).
"""

import socket
import sys

HEALTH_SOCKET = "/tmp/fa-code-executor.sock"


def probe(path="/health", socket_path=HEALTH_SOCKET, timeout=5.0):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(socket_path)
        conn.sendall(f"GET {path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode("ascii"))
        with conn.makefile("rb") as answer:
            status = answer.readline().split()
    return len(status) >= 2 and status[1] == b"200"


if __name__ == "__main__":
    try:
        healthy = probe(*sys.argv[1:2])
    except OSError:
        healthy = False
    sys.exit(0 if healthy else 1)
