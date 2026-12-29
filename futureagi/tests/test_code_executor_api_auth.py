"""code inside a jail must not be able to drive the executor's own API, and every
jail runs under the inner seccomp filter, whatever its network.

What is proven where:
- The executor API's token check (401 without or with a wrong token, 503 for every request when
  the server has no token, constant-time compare) runs the real Falcon resources here.
- The inner filter (egress_guard.restrict_child) is installed for real by the kernel of the
  machine running these tests, in a child process, and is shown to refuse CLONE_NEWUSER,
  unshare, setns and AF_NETLINK sockets.
- That every nsjail command line (Python and JavaScript)
  execs through that filter is proven on the generated argv only: nsjail is not needed.
- That the eval uid has no TCP path to the executor's port is proven on the generated nftables
  script text and the policy model (allows_destination) only: installing it needs NET_ADMIN.
"""

import importlib.util
import json
import os
import platform
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

EXECUTOR = Path(__file__).resolve().parents[1] / "code-executor"
SYNTHETIC_TOKEN = "synthetic-test-token-0123456789abcdef0123456789"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FALCON = SimpleNamespace(
    App=mock.Mock, HTTP_401="401 Unauthorized", HTTP_503="503 Service Unavailable"
)


def load_server(token=SYNTHETIC_TOKEN):
    guard = load_module("egress_guard", EXECUTOR / "egress_guard.py")
    stubs = {"falcon": FALCON, "egress_guard": guard}
    env = {} if token is None else {"CODE_EXECUTOR_API_TOKEN": token}
    with mock.patch.dict(sys.modules, stubs), mock.patch.dict(os.environ, env):
        if token is None:
            os.environ.pop("CODE_EXECUTOR_API_TOKEN", None)
        return load_module("executor_auth_under_test", EXECUTOR / "server.py")


def request(body=None, headers=None):
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    raw = json.dumps(body or {}).encode()
    return SimpleNamespace(
        bounded_stream=SimpleNamespace(read=lambda: raw),
        get_header=lambda name, default=None: headers.get(name.lower(), default),
    )


def answer(resource, method, req):
    headers = {}
    resp = SimpleNamespace(
        media=None,
        status="200 OK",
        headers=headers,
        set_header=lambda name, value: headers.__setitem__(name, value),
    )
    getattr(resource, method)(req, resp)
    return resp


BODY = {
    "code": "def evaluate():\n    return True\n",
    "language": "python",
    "timeout": 5,
}


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.server = load_server()
        self.ran = mock.Mock(return_value={"status": "success", "data": True})
        for name in (
            "_execute_python_nsjail",
            "_execute_python_fallback",
            "_execute_javascript",
        ):
            patch = mock.patch.object(self.server, name, self.ran)
            patch.start()
            self.addCleanup(patch.stop)

    def post(self, headers, body=BODY):
        return answer(self.server.ExecuteResource(), "on_post", request(body, headers))

    def test_no_token_header_is_refused_and_runs_nothing(self):
        resp = self.post({}, BODY)
        self.assertEqual(resp.status, "401 Unauthorized")
        self.assertEqual(resp.media["error_code"], "executor_token_invalid")
        self.ran.assert_not_called()

    def test_a_wrong_token_is_refused_and_runs_nothing(self):
        for value in (
            "Bearer wrong",
            f"Bearer {SYNTHETIC_TOKEN}x",
            SYNTHETIC_TOKEN,
            f"Basic {SYNTHETIC_TOKEN}",
            f"Bearer {SYNTHETIC_TOKEN[:-1]}",
            "Bearer ",
            "Bearer é",
        ):
            resp = self.post({"Authorization": value}, BODY)
            self.assertEqual(resp.status, "401 Unauthorized", value)
        self.ran.assert_not_called()

    def test_the_deployment_token_runs_the_request(self):
        resp = self.post({"Authorization": f"Bearer {SYNTHETIC_TOKEN}"})
        self.assertEqual(resp.status, "200 OK")
        self.assertEqual(resp.media["status"], "success")
        self.ran.assert_called_once()

    def test_the_token_is_compared_in_constant_time(self):
        with mock.patch.object(
            self.server.hmac, "compare_digest", wraps=self.server.hmac.compare_digest
        ) as compare:
            self.post({"Authorization": "Bearer wrong"})
        compare.assert_called_once()

    def test_the_token_leaves_the_server_environment_at_start(self):
        """Read once at import and removed, so nsjail (and through it no jail) and no
        fallback run inherits it."""
        guard = load_module("egress_guard", EXECUTOR / "egress_guard.py")
        with (
            mock.patch.dict(sys.modules, {"falcon": FALCON, "egress_guard": guard}),
            mock.patch.dict(os.environ, {"CODE_EXECUTOR_API_TOKEN": SYNTHETIC_TOKEN}),
        ):
            server = load_module("executor_env_under_test", EXECUTOR / "server.py")
            # Never print the environment in a failure message.
            self.assertFalse(
                "CODE_EXECUTOR_API_TOKEN" in os.environ, "token left in environ"
            )
        self.assertEqual(server.API_TOKEN, SYNTHETIC_TOKEN)
        self.assertFalse("CODE_EXECUTOR_API_TOKEN" in server.FALLBACK_ENV)


class TokenWhitespaceTests(unittest.TestCase):
    def test_surrounding_whitespace_is_not_part_of_the_token(self):
        server = load_server(token=f"  {SYNTHETIC_TOKEN}\n")
        self.assertEqual(server.API_TOKEN, SYNTHETIC_TOKEN)
        self.assertTrue(
            server._authorized(
                request(headers={"Authorization": f"Bearer {SYNTHETIC_TOKEN}"})
            )
        )

    def test_whitespace_alone_is_no_token(self):
        self.assertTrue(load_server(token=" " * 40)._api_token_unset())


class MissingTokenTests(unittest.TestCase):
    """A server without a token refuses execution and readiness checks with 503."""

    def check_refuses_execution(self, server):
        ran = mock.Mock(side_effect=AssertionError("ran"))
        with (
            mock.patch.object(server, "_execute_python_nsjail", ran),
            mock.patch.object(server, "_execute_python_fallback", ran),
            mock.patch.object(server, "_prepare_network", return_value=None),
        ):
            for headers in (
                {},
                {"Authorization": "Bearer "},
                {"Authorization": f"Bearer {SYNTHETIC_TOKEN}"},
            ):
                for resource, method in (
                    (server.ExecuteResource(), "on_post"),
                    (server.ReadyResource(), "on_get"),
                ):
                    resp = answer(resource, method, request(BODY, headers))
                    self.assertEqual(resp.status, "503 Service Unavailable", method)
                    error_key = "error_code" if method == "on_post" else "status"
                    self.assertEqual(
                        resp.media[error_key], "executor_token_unconfigured"
                    )
            health_resp = answer(server.HealthResource(), "on_get", request(BODY, {}))
            self.assertEqual(health_resp.status, "200 OK")
            self.assertFalse(health_resp.media["token_configured"])
        ran.assert_not_called()

    def test_no_token_refuses_every_execution_request(self):
        self.check_refuses_execution(load_server(token=None))

    def test_an_empty_token_refuses_every_execution_request(self):
        self.check_refuses_execution(load_server(token=""))


class MissingTokenStartupLogTests(unittest.TestCase):
    """The executor's logs say why it refuses execution requests, without the token."""

    def startup_errors(self, token):
        with self.assertLogs(level="ERROR") as logs:
            load_server(token=token)
        return [record.getMessage() for record in logs.records]

    def check_names_the_cause(self, token):
        errors = self.startup_errors(token)
        self.assertEqual(len(errors), 1)
        line = errors[0]
        self.assertIn("CODE_EXECUTOR_API_TOKEN", line)
        self.assertIn("executor_token_unconfigured", line)
        self.assertIn("503", line)
        self.assertIn("code-executor service and every backend service", line)
        if token and token.strip():
            self.assertNotIn(token.strip(), line)

    def test_no_token_is_one_error_line_at_start(self):
        self.check_names_the_cause(None)

    def test_an_empty_token_is_one_error_line_at_start(self):
        self.check_names_the_cause("")

    def test_a_usable_token_logs_no_error(self):
        with self.assertNoLogs(level="ERROR"):
            load_server()


class FakeJail:
    def __init__(self):
        self.argv = None

    def __call__(self, argv, **kwargs):
        self.argv = list(argv)
        nonce = kwargs.get("input", b"").decode()
        kwargs["stdout"].write(
            f'\n{nonce}:{{"status": "success", "data": {{"result": "1"}}}}\n'.encode()
            if nonce
            else b'{"status": "success", "data": true}\n'
        )
        return SimpleNamespace(returncode=0)


class EveryJailIsFilteredTests(unittest.TestCase):
    """Every nsjail command line execs the run through egress_guard (restrict_child)."""

    def setUp(self):
        self.server = load_server()
        self.server.NSJAIL_AVAILABLE = True
        self.server.NSJAIL_PATH = "/synthetic/nsjail"
        self.server.NODE_PATH = "/synthetic/node"
        for patch in (
            mock.patch.object(
                self.server,
                "_write_run_script",
                side_effect=lambda s, suffix: f"/sandbox/scripts/eval_x{suffix}",
            ),
            mock.patch.object(self.server.os, "remove"),
            mock.patch.object(self.server, "_prepare_network", return_value=None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def jail_command(self, body):
        jail = FakeJail()

        def bounded(argv, timeout, *, cwd=None, max_output_bytes=None, pass_fds=()):
            jail.argv = list(argv)
            return ('{"status": "success", "data": true}\n', "", 0, False)

        with (
            mock.patch.object(self.server.subprocess, "run", jail),
            mock.patch.object(self.server, "_run_nsjail_bounded", bounded),
        ):
            resp = answer(
                self.server.ExecuteResource(),
                "on_post",
                request(body, {"Authorization": f"Bearer {SYNTHETIC_TOKEN}"}),
            )
        self.assertEqual(resp.media["status"], "success", resp.media)
        self.assertEqual(jail.argv[0], "/synthetic/nsjail")
        return jail.argv[jail.argv.index("--") + 1 :]

    def assert_filtered(self, command):
        self.assertEqual(
            command[:3], [self.server.PYTHON_PATH, "-I", self.server.EGRESS_GUARD]
        )
        self.assertEqual(os.path.basename(self.server.EGRESS_GUARD), "egress_guard.py")

    def test_legacy_python_jail(self):
        self.assert_filtered(self.jail_command(BODY))

    def test_javascript_jail(self):
        self.assert_filtered(
            self.jail_command(
                {
                    **BODY,
                    "language": "javascript",
                    "code": "function evaluate() { return true }",
                }
            )
        )


CLONE_NEWUSER = 0x10000000
CLONE_NEWNET = 0x40000000
SIGCHLD = 17

# Installs egress_guard's real filter in this child, as the jail's launcher does (the eval-uid
# and group checks are pointed at this test's own identity), then tries what F1 needs.
PROBE = r"""
import ctypes, errno, json, os, platform, socket, sys
import asyncio, tempfile
sys.path.insert(0, sys.argv[1])
import egress_guard
folder = tempfile.TemporaryDirectory()
path = folder.name + "/server.sock"
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(path)
server.listen()
egress_guard.EVAL_UID = os.getuid()
egress_guard.os.getgid = lambda: os.getuid()
egress_guard.os.getgroups = lambda: [os.getuid()]
egress_guard.restrict_child()
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
results = {}
def outcome(fn):
    try:
        fn()
        return "allowed"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))
results["netlink"] = outcome(lambda: socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 12).close())
results["unix"] = outcome(lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).close())
def pair(family, kind):
    for end in socket.socketpair(family, kind):
        end.close()
results["pair"] = outcome(lambda: pair(socket.AF_UNIX, socket.SOCK_STREAM))
results["datagram_pair"] = outcome(lambda: pair(socket.AF_UNIX, socket.SOCK_DGRAM))
results["packet_pair"] = outcome(lambda: pair(socket.AF_UNIX, socket.SOCK_SEQPACKET))
def connect_a_pair():
    ends = socket.socketpair()
    ends[0].shutdown(socket.SHUT_RDWR)
    ends[0].connect(path)
results["pair_to_a_server"] = outcome(connect_a_pair)
async def work():
    await asyncio.sleep(0)
results["asyncio"] = outcome(lambda: asyncio.run(work()))
def unshare_newuser():
    rc = libc.unshare(ctypes.c_int(0x10000000))
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
results["unshare_newuser"] = outcome(unshare_newuser)
clone_nr = {"x86_64": 56, "aarch64": 220}[platform.machine()]
def clone_newuser():
    pid = libc.syscall(ctypes.c_long(clone_nr), ctypes.c_long(0x10000000 | 0x40000000 | 17),
                       ctypes.c_long(0), ctypes.c_long(0), ctypes.c_long(0), ctypes.c_long(0))
    if pid == 0:
        os._exit(0)
    if pid < 0:
        raise OSError(ctypes.get_errno(), "clone")
    os.waitpid(pid, 0)
results["clone_newuser"] = outcome(clone_newuser)
results["inet"] = outcome(lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM).close())
print(json.dumps(results))
"""


@unittest.skipUnless(
    sys.platform.startswith("linux") and platform.machine() in ("x86_64", "aarch64"),
    "the inner filter is Linux x86_64/aarch64 seccomp",
)
class InnerFilterKernelTests(unittest.TestCase):
    def test_the_inner_filter_refuses_new_user_namespaces_and_other_sockets(self):
        """A run may have a connected pair of its own, which asyncio needs, and nothing
        that reaches a socket of somebody else."""
        ran = subprocess.run(
            [sys.executable, "-I", "-c", PROBE, str(EXECUTOR)],
            capture_output=True,
            text=True,
            timeout=60,
            env={},
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        results = json.loads(ran.stdout)
        self.assertEqual(
            results,
            {
                "netlink": "EPERM",
                "unix": "EPERM",
                "pair": "allowed",
                "datagram_pair": "EPERM",
                "packet_pair": "EPERM",
                "pair_to_a_server": "EISCONN",
                "asyncio": "allowed",
                "unshare_newuser": "EPERM",
                "clone_newuser": "EPERM",
                "inet": "allowed",
            },
        )


class NoTcpPathToTheApiTests(unittest.TestCase):
    """The egress policy gives the eval uid no new TCP connection to the executor's API."""

    def setUp(self):
        self.guard = load_module(
            "egress_guard_policy_under_test", EXECUTOR / "egress_guard.py"
        )
        self.rules = self.guard.policy_rules((80, 443), resolvers=("127.0.0.11",))

    def test_no_eval_uid_connection_to_the_executor_port_is_accepted(self):
        script = self.guard.nft_script(self.rules)
        for line in script.splitlines():
            if "8060" in line:
                self.assertIn("ct direction reply", line)
                self.assertNotIn("ct direction original", line)
        self.assertIn(
            f"meta skuid {self.guard.EVAL_UID} fib daddr type local reject", script
        )

    def test_the_policy_model_refuses_the_executor_port_everywhere(self):
        for address in ("127.0.0.1", "127.0.0.2", "::1", "10.0.0.1", "169.254.169.254"):
            for transport in ("tcp", "udp"):
                self.assertFalse(
                    self.guard.allows_destination(self.rules, address, 8060, transport),
                    (address, transport),
                )


class HealthProbeTests(unittest.TestCase):
    """The in-container probe needs no TCP to the executor: it uses the Unix socket gunicorn
    binds, which eval code cannot open."""

    def setUp(self):
        self.health = load_module(
            "executor_health_under_test", EXECUTOR / "executor_health.py"
        )

    def serve(self, status):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "s.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(1)
        seen = []

        def one():
            conn, _ = listener.accept()
            with conn:
                seen.append(conn.recv(4096))
                conn.sendall(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\n\r\n".encode())
            listener.close()

        thread = threading.Thread(target=one, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return path, seen

    def test_healthy_answer(self):
        path, seen = self.serve("200 OK")
        self.assertTrue(self.health.probe("/health", path))
        self.assertTrue(seen[0].startswith(b"GET /health HTTP/1.0\r\n"))

    def test_unhealthy_answer(self):
        path, _ = self.serve("503 Service Unavailable")
        self.assertFalse(self.health.probe("/health", path))

    def test_the_image_and_init_use_the_unix_socket_not_tcp(self):
        dockerfile = (EXECUTOR / "Dockerfile").read_text()
        healthcheck = dockerfile.split("HEALTHCHECK", 1)[1].split("\n", 2)[1]
        self.assertIn("/sandbox/executor_health.py", healthcheck)
        self.assertNotIn("8060", healthcheck)
        self.assertIn(
            "executor_health.py",
            dockerfile.split("COPY server.py", 1)[1].split("\n")[0],
        )
        init = (EXECUTOR / "executor_init.py").read_text()
        self.assertIn(f'HEALTH_SOCKET = "{self.health.HEALTH_SOCKET}"', init)
        self.assertIn('f"unix:{HEALTH_SOCKET}"', init)


class InitPassesTheTokenTests(unittest.TestCase):
    def test_the_capability_launcher_passes_the_token_setting(self):
        source = (EXECUTOR / "executor_init.c").read_text()
        self.assertIn('setting("CODE_EXECUTOR_API_TOKEN", "")', source)


if __name__ == "__main__":
    unittest.main()
