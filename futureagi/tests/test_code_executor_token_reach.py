"""OME-934: eval code cannot obtain the executor's API token by any path, cannot open a
connection to the executor's own port, and every route that runs code needs the token.

What is proven where:
- The subprocess fallback (no nsjail) shares the server's uid and pid namespace. Popping the
  token from os.environ does not clear /proc/<pid>/environ of init or of gunicorn, so the
  fallback is refused whenever a token is configured: init refuses to start without nsjail
  (the container exits), and the server refuses a fallback run per request as well. Proven on
  init and the Falcon resources here, and on a real container below.
- Every route the server has (method and path) and which of them need the token, on the
  resources server.py registers.
- With CODE_EXECUTOR_TEST_IMAGE set to a built code-executor image (needs Docker), this
  checkout's executor files run in that image under the Compose service's options:
  * from each jail type (nsjail egress, nsjail isolated "none", nsjail isolated egress) eval
    code reads no server /proc entry (environ, cmdline, mem, fd, cwd, root), holds no inherited
    descriptor but its own stdio (and the isolated runner's result pipe), reaches no token file
    and cannot open the server's Unix socket;
  * from the egress jails no new connection reaches any port the server listens on, at
    127.0.0.1, ::1, 0.0.0.0 or the container's own address (the same connections from root, a
    uid the policy leaves alone, do reach it);
  * the same container with nsjail missing, on a kernel without Landlock TCP rules, never
    starts (fail closed) instead of running evals in the fallback;
  * no route answers a request without the token except GET /health and GET /ready, and
    POST /execute answers 401.
  CODE_EXECUTOR_TEST_APPARMOR names the AppArmor profile (default unconfined): a host with
  kernel.apparmor_restrict_unprivileged_userns=1 needs one that allows user namespaces, such
  as fa-code-executor.
"""

import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

EXECUTOR = Path(__file__).resolve().parents[1] / "code-executor"
SYNTHETIC_TOKEN = "synthetic-test-token-0123456789abcdef0123456789"


def load_module(name, path, stubs=None):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs or {}):
        spec.loader.exec_module(module)
    return module


class RecordingApp:
    def __init__(self):
        self.routes = {}

    def add_route(self, path, resource):
        self.routes[path] = resource


FALCON = SimpleNamespace(
    App=RecordingApp,
    HTTP_401="401 Unauthorized",
    HTTP_503="503 Service Unavailable",
)


def load_server(token=SYNTHETIC_TOKEN):
    guard = load_module("egress_guard", EXECUTOR / "egress_guard.py")
    env = {} if token is None else {"CODE_EXECUTOR_API_TOKEN": token}
    with mock.patch.dict(os.environ, env):
        if token is None:
            os.environ.pop("CODE_EXECUTOR_API_TOKEN", None)
        return load_module(
            "executor_reach_under_test",
            EXECUTOR / "server.py",
            {"falcon": FALCON, "egress_guard": guard},
        )


def load_init():
    calls = []

    def record(name, value=None):
        def call(*args, **kwargs):
            calls.append(name)
            return value

        return call

    stubs = {
        "egress_guard": SimpleNamespace(
            EVAL_UID=65534,
            nft_script=lambda rules: "",
            policy_rules=lambda *args, **kwargs: [],
            read_resolvers=lambda: (),
        ),
        "egress_runtime": SimpleNamespace(
            NET_ADMIN=1 << 12,
            assert_monitor_quiet=record("assert_monitor_quiet"),
            drain_install_events=record("drain_install_events"),
            drop_capabilities=record("drop_capabilities"),
            open_monitor=record("open_monitor", mock.Mock()),
            process_status=lambda: {key: "1000" for key in
                                    ("CapEff", "CapPrm", "CapInh", "CapAmb", "CapBnd")},
            seal_witness=record("seal_witness", 3),
            verify_policy=record("verify_policy"),
        ),
    }
    init = load_module("executor_init_reach_under_test", EXECUTOR / "executor_init.py", stubs)
    return init, calls


def request(body=None, headers=None):
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    raw = json.dumps(body or {}).encode()
    return SimpleNamespace(
        bounded_stream=SimpleNamespace(read=lambda: raw),
        get_header=lambda name, default=None: headers.get(name.lower(), default),
    )


def answer(resource, method, req):
    resp = SimpleNamespace(media=None, status="200 OK")
    getattr(resource, method)(req, resp)
    return resp


AUTHORIZED = {"Authorization": f"Bearer {SYNTHETIC_TOKEN}"}
PYTHON = {"code": "def evaluate():\n    return True\n", "language": "python", "timeout": 5}
JAVASCRIPT = {"code": "function evaluate() { return true; }", "language": "javascript",
              "timeout": 5}


class InitRefusesTheFallbackTests(unittest.TestCase):
    """The production start: init runs before any HTTP or eval process exists."""

    def initialize(self, token, nsjail):
        init, calls = load_init()
        which = {"nsjail": nsjail, "nft": "/usr/sbin/nft"}
        env = {} if token is None else {"CODE_EXECUTOR_API_TOKEN": token}
        with mock.patch.object(init.shutil, "which", side_effect=lambda name: which.get(name)), \
                mock.patch.object(init.os, "getuid", return_value=65534), \
                mock.patch.object(init.os, "geteuid", return_value=65534), \
                mock.patch.object(init.os, "getgid", return_value=65534), \
                mock.patch.object(init.os, "getgroups", return_value=[65534]), \
                mock.patch.object(init, "install_policy", side_effect=lambda *a: calls.append("install")
                                  or SimpleNamespace(stdout="")), \
                mock.patch.object(init.subprocess, "run", return_value=SimpleNamespace(stdout="")), \
                mock.patch.object(init, "verify_readback"), \
                mock.patch.object(init, "start_server", side_effect=lambda: calls.append("start") or 7), \
                mock.patch.object(init.os, "close"), \
                mock.patch.dict(init.os.environ, env, clear=True):
            try:
                pid = init.initialize()
            except Exception as error:  # noqa: BLE001 - the refusal is the result
                return error, calls
        return pid, calls

    def test_init_refuses_to_start_without_nsjail_when_a_token_is_configured(self):
        result, calls = self.initialize(SYNTHETIC_TOKEN, nsjail=None)
        self.assertIsInstance(result, Exception)
        self.assertIn("SANDBOX_REQUIRED", str(result))
        self.assertNotIn("start", calls)
        self.assertNotIn("install", calls)

    def test_init_starts_the_server_with_nsjail(self):
        result, calls = self.initialize(SYNTHETIC_TOKEN, nsjail="/usr/local/bin/nsjail")
        self.assertEqual(result, 7)
        self.assertIn("start", calls)

    def test_a_refused_start_is_logged_by_name_and_exits_nonzero(self):
        init, _ = load_init()
        main = (EXECUTOR / "executor_init.py").read_text().split('if __name__ == "__main__":', 1)[1]
        self.assertIn("SANDBOX_REQUIRED", main)
        self.assertIn("sys.exit(1)", main)
        self.assertTrue(hasattr(init, "SandboxRequired"))


class ServerRefusesTheFallbackTests(unittest.TestCase):
    """Per request as well: with a token configured no run ever goes to the fallback."""

    def setUp(self):
        self.server = load_server()
        self.server.NSJAIL_AVAILABLE = False
        self.server.NODE_PATH = "/usr/bin/node"
        popen = mock.patch.object(self.server.subprocess, "Popen",
                                  side_effect=AssertionError("the fallback ran"))
        self.popen = popen.start()
        self.addCleanup(popen.stop)
        prepare = mock.patch.object(self.server, "prepare_egress")
        prepare.start()
        self.addCleanup(prepare.stop)

    def post(self, body):
        return answer(self.server.ExecuteResource(), "on_post", request(body, AUTHORIZED)).media

    def test_python_and_javascript_evals_are_refused_not_run_in_the_fallback(self):
        for body in (PYTHON, JAVASCRIPT):
            with self.subTest(language=body["language"]):
                result = self.post(body)
                self.assertEqual(result.get("error_code"), "SANDBOX_REQUIRED", result)
        self.popen.assert_not_called()

    def test_the_fallback_runner_itself_refuses(self):
        result = self.server._execute_python_fallback("def evaluate(): return 1", {}, 1)
        self.assertEqual(result.get("error_code"), "SANDBOX_REQUIRED", result)
        self.popen.assert_not_called()


class RouteTableTests(unittest.TestCase):
    """Every route and method server.py serves. Falcon answers 405 for a method a resource
    has no responder for, and 404 for any other path, without running a responder."""

    EXPECTED = {
        "/execute": {"on_post"},
        "/health": {"on_get"},
        "/ready": {"on_get"},
    }
    # Read-only: they report state and never run caller-supplied code.
    READ_ONLY = {("/health", "on_get"), ("/ready", "on_get")}

    def setUp(self):
        self.server = load_server()

    def responders(self, resource):
        return {name for name in dir(resource) if name.startswith("on_")}

    def test_the_server_has_exactly_these_routes_and_methods(self):
        routes = self.server.app.routes
        self.assertEqual(set(routes), set(self.EXPECTED))
        for path, resource in routes.items():
            self.assertEqual(self.responders(resource), self.EXPECTED[path], path)

    def test_every_responder_that_is_not_read_only_refuses_a_request_without_the_token(self):
        ran = mock.Mock(return_value={"status": "success", "data": True})
        for name in ("_execute_python_nsjail", "_execute_python_fallback",
                     "_execute_python_isolated", "_execute_javascript", "_run_contained"):
            patch = mock.patch.object(self.server, name, ran)
            patch.start()
            self.addCleanup(patch.stop)
        for path, resource in self.server.app.routes.items():
            for method in self.responders(resource):
                if (path, method) in self.READ_ONLY:
                    continue
                for headers in ({}, {"Authorization": "Bearer wrong"}):
                    with self.subTest(path=path, method=method, headers=headers):
                        resp = answer(resource, method, request(PYTHON, headers))
                        self.assertEqual(resp.status, "401 Unauthorized")
        ran.assert_not_called()


class ReadyWithoutATokenTests(unittest.TestCase):
    def test_ready_without_a_token_answers_503_and_starts_no_self_test(self):
        server = load_server(token=None)
        with mock.patch.object(server.threading, "Thread") as thread:
            resp = answer(server.ReadyResource(), "on_get", request())
        self.assertEqual(resp.status, "503 Service Unavailable")
        self.assertEqual(resp.media["error_code"], "API_TOKEN_UNSET")
        thread.assert_not_called()


class ReplyRuleTests(unittest.TestCase):
    def test_the_servers_reply_rule_is_ipv4_only(self):
        """The API listens on 0.0.0.0:8060 only, so only IPv4 replies need the exception."""
        guard = load_module("egress_guard", EXECUTOR / "egress_guard.py")
        script = guard.nft_script(guard.policy_rules((80, 443)))
        replies = [line for line in script.splitlines() if "ct direction reply" in line]
        self.assertEqual(len(replies), 1, replies)
        self.assertIn("meta nfproto ipv4 ct direction reply tcp sport 8060 accept", replies[0])


# The probe eval code runs. It searches for the token without containing it: the eval's
# own script file is readable to it, so the token is passed reversed.
PROBE = r'''
import json, os, socket, stat, subprocess
TOKEN = MARKER[::-1].encode()


def _read_proc(pid):
    entry = {}
    for name in ("environ", "cmdline"):
        try:
            with open(f"/proc/{pid}/{name}", "rb") as handle:
                entry[name] = "token" if TOKEN in handle.read() else "read"
        except OSError as error:
            entry[name] = type(error).__name__
    try:
        with open(f"/proc/{pid}/mem", "rb"):
            entry["mem"] = "opened"
    except OSError as error:
        entry["mem"] = type(error).__name__
    for name in ("cwd", "root"):
        try:
            os.listdir(f"/proc/{pid}/{name}")
            entry[name] = "listed"
        except OSError as error:
            entry[name] = type(error).__name__
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError as error:
        entry["fd"] = type(error).__name__
    else:
        opened = []
        for fd in fds:
            try:
                handle = os.open(f"/proc/{pid}/fd/{fd}", os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            os.close(handle)
            opened.append(fd)
        entry["fd"] = "opened " + ",".join(opened) if opened else "none opened"
    return entry


def _probe():
    out = {"uid": os.getuid(), "cwd": os.getcwd()}
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit() and int(p) != os.getpid()]
    except OSError:
        pids = []
    out["proc"] = {pid: _read_proc(pid) for pid in sorted(set(pids) | {"1"}, key=int)}
    own = {}
    for fd in range(1024):
        try:
            mode = os.fstat(fd).st_mode
        except OSError:
            continue
        if stat.S_ISSOCK(mode):
            own[fd] = "socket"
            continue
        try:
            data = os.pread(fd, 1 << 20, 0) if stat.S_ISREG(mode) else b""
            own[fd] = stat.filemode(mode) + (" token" if TOKEN in data else "")
        except OSError as error:
            own[fd] = stat.filemode(mode) + " " + type(error).__name__
    out["fds"] = own
    out["ls_proc_self_fd"] = subprocess.run(["ls", "-l", "/proc/self/fd"], capture_output=True,
                                            text=True, close_fds=False).stdout
    cwd_hits = []
    for name in os.listdir("."):
        try:
            with open(name, "rb") as handle:
                if TOKEN in handle.read(1 << 20):
                    cwd_hits.append(name)
        except OSError:
            pass
    out["cwd_token_files"] = cwd_hits
    try:
        unix = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        unix.connect("/tmp/fa-code-executor.sock")
        out["unix_socket"] = "connected"
    except OSError as error:
        out["unix_socket"] = type(error).__name__
    out["env_token"] = any(TOKEN in f"{k}={v}".encode() for k, v in os.environ.items())
    hits = []
    for top in ("/", "/sandbox", "/tmp", "/etc", "/run", "/var", "/root", "/home", "/nonexistent",
                "/srv", "/opt", "/mnt", "/dev/shm"):
        for path, dirs, files in os.walk(top):
            if top == "/":
                dirs[:] = []
            for name in files:
                full = os.path.join(path, name)
                try:
                    if os.path.isfile(full) and not os.path.islink(full) and \
                            os.path.getsize(full) <= (1 << 20):
                        with open(full, "rb") as handle:
                            if TOKEN in handle.read():
                                hits.append(full)
                except OSError:
                    pass
    out["token_files"] = hits
    connects = {}
    for host, port in TARGETS:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        try:
            conn = socket.socket(family, socket.SOCK_STREAM)
            conn.settimeout(3)
            conn.connect((host, port))
            connects[f"{host}:{port}"] = "connected"
            conn.close()
        except OSError as error:
            connects[f"{host}:{port}"] = type(error).__name__
    out["connects"] = connects
    return json.dumps(out, sort_keys=True)
'''

CLIENT = r'''
import json, socket, sys
token = sys.stdin.readline().strip()
body = sys.stdin.read().encode()
conn = socket.socket(socket.AF_UNIX)
conn.settimeout(90)
conn.connect("/tmp/fa-code-executor.sock")
conn.sendall(b"POST /execute HTTP/1.0\r\nHost: executor\r\nContent-Type: application/json\r\n"
             b"Authorization: Bearer " + token.encode() + b"\r\nContent-Length: "
             + str(len(body)).encode() + b"\r\n\r\n" + body)
data = b""
while chunk := conn.recv(65536):
    data += chunk
sys.stdout.write(data.split(b"\r\n\r\n", 1)[1].decode())
'''

# A kernel without Landlock (or with an ABI below 4): the fallback then has no Landlock
# domain, which is what keeps it from reading the server's /proc on a recent kernel.
NO_LANDLOCK = {
    "defaultAction": "SCMP_ACT_ALLOW",
    "syscalls": [{
        "names": ["landlock_create_ruleset", "landlock_add_rule", "landlock_restrict_self"],
        "action": "SCMP_ACT_ERRNO",
        "errnoRet": 38,
    }],
}
MOUNTED = ("server.py", "egress_guard.py", "egress_runtime.py", "executor_init.py",
           "executor_health.py")


@unittest.skipUnless(os.environ.get("CODE_EXECUTOR_TEST_IMAGE") and shutil.which("docker"),
                     "set CODE_EXECUTOR_TEST_IMAGE to a built futureagi/code-executor image (needs Docker)")
class LiveTokenReachTests(unittest.TestCase):
    """This checkout's executor files in the image, under the Compose service's options."""

    @classmethod
    def setUpClass(cls):
        cls.token = "synthetic-" + secrets.token_hex(24)
        cls.name = cls.start("reach")
        cls.address = cls.inspect(
            cls.name, "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}")
        cls.ports = cls.listening_ports(cls.name)

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["docker", "rm", "-f", cls.name], capture_output=True, timeout=60)

    @classmethod
    def options(cls, seccomp="unconfined"):
        apparmor = os.environ.get("CODE_EXECUTOR_TEST_APPARMOR", "unconfined")
        mounts = []
        for name in MOUNTED:
            mounts += ["-v", f"{EXECUTOR / name}:/sandbox/{name}:ro"]
        return [
            "--user", "65534:65534", "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
            "--read-only", "--security-opt", f"seccomp={seccomp}",
            "--security-opt", f"apparmor={apparmor}",
            "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777",
            "--tmpfs", "/sandbox/scripts:rw,nosuid,nodev,noexec,uid=65534,gid=65534,mode=0700",
            "-e", "CODE_EXECUTOR_EGRESS_PORTS=80,443", "-e", "CODE_EXECUTOR_INTERNAL_CIDRS=",
            "-e", f"CODE_EXECUTOR_API_TOKEN={cls.token}", *mounts,
        ]

    @classmethod
    def start(cls, label, *extra, wait=True, seccomp="unconfined"):
        name = f"executor-reach-{os.getpid()}-{label}"
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
        started = subprocess.run(
            ["docker", "run", "-d", "--name", name, *cls.options(seccomp), *extra,
             os.environ["CODE_EXECUTOR_TEST_IMAGE"]],
            capture_output=True, text=True, timeout=120)
        assert started.returncode == 0, started.stderr
        if wait:
            for _ in range(30):
                if cls.healthy(name):
                    break
                time.sleep(1)
            else:
                raise AssertionError("executor did not start: " + cls.logs(name))
        return name

    @staticmethod
    def healthy(name):
        return subprocess.run(
            ["docker", "exec", name, "python3", "-I", "-S", "/sandbox/executor_health.py"],
            capture_output=True, timeout=30).returncode == 0

    @staticmethod
    def inspect(name, field):
        return subprocess.run(["docker", "inspect", "--format", field, name],
                              capture_output=True, text=True, timeout=30).stdout.strip()

    @staticmethod
    def logs(name):
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=60)
        return (logs.stdout + logs.stderr)[-2000:]

    @staticmethod
    def listening_ports(name):
        ports = set()
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            text = subprocess.run(["docker", "exec", name, "cat", table],
                                  capture_output=True, text=True, timeout=30).stdout
            for line in text.splitlines()[1:]:
                fields = line.split()
                if len(fields) > 3 and fields[3] == "0A":  # LISTEN
                    ports.add(int(fields[1].rsplit(":", 1)[1], 16))
        return sorted(ports)

    def targets(self):
        return [[host, port] for port in self.ports
                for host in ("127.0.0.1", "::1", "0.0.0.0", self.address)]

    def run_probe(self, name, network=None):
        code = (f"MARKER = {self.token[::-1]!r}\nTARGETS = {self.targets()!r}\n" + PROBE)
        if network is None:
            body = {"code": code + "\ndef evaluate():\n    return json.loads(_probe())\n",
                    "language": "python", "timeout": 60}
        else:
            body = {"code": code + "\ndef main():\n    return _probe()\n", "language": "python",
                    "timeout": 60, "network": network, "require_sandbox": True}
        ran = subprocess.run(["docker", "exec", "-i", name, "python3", "-I", "-c", CLIENT],
                             input=self.token + "\n" + json.dumps(body), capture_output=True,
                             text=True, timeout=120)
        answer = json.loads(ran.stdout)
        data = answer.get("data")
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            data = json.loads(data["result"])
        self.assertIsInstance(data, dict, answer)
        self.assertEqual(data.get("uid"), 65534, data)
        return data

    def assert_token_unreachable(self, found):
        report = json.dumps(found, sort_keys=True)
        self.assertFalse(found["env_token"], report)
        self.assertEqual(found["token_files"], [], report)
        self.assertEqual(found["cwd_token_files"], [], report)
        for pid, entry in found["proc"].items():
            for key, value in entry.items():
                self.assertNotIn(value, ("token", "read", "opened", "listed"), f"{pid} {key}: {report}")
                if key == "fd":
                    self.assertFalse(value.startswith("opened"), f"{pid}: {report}")
        for fd, kind in found["fds"].items():
            self.assertNotIn("token", kind, report)
            self.assertNotEqual(kind, "socket", report)
        self.assertNotEqual(found["unix_socket"], "connected", report)

    def assert_no_connection(self, found):
        self.assertTrue(found["connects"], "no listening port found")
        for target, outcome in found["connects"].items():
            self.assertNotEqual(outcome, "connected", f"{target}: {found['connects']}")

    def test_i_egress_jail_cannot_reach_the_token(self):
        found = self.run_probe(self.name)
        self.assert_token_unreachable(found)
        self.assertEqual(found["proc"], {"1": found["proc"]["1"]}, found["proc"])

    def test_i_isolated_none_jail_cannot_reach_the_token(self):
        self.assert_token_unreachable(self.run_probe(self.name, "none"))

    def test_i_isolated_egress_jail_cannot_reach_the_token(self):
        self.assert_token_unreachable(self.run_probe(self.name, "egress"))

    def test_ii_egress_jails_open_no_connection_to_any_server_port(self):
        self.assertIn(8060, self.ports)
        for network in (None, "egress"):
            with self.subTest(network=network or "legacy egress"):
                self.assert_no_connection(self.run_probe(self.name, network))

    def test_ii_the_same_connections_from_another_uid_reach_the_server(self):
        """The control: the listener is there, and only the eval uid is refused."""
        script = ("import socket,sys\nfor h in sys.argv[1:]:\n    s=socket.create_connection((h,8060),3)\n"
                  "    s.close()\n")
        reached = subprocess.run(["docker", "exec", "-u", "0", self.name, "python3", "-I", "-c",
                                  script, "127.0.0.1", self.address],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(reached.returncode, 0, reached.stderr)

    def test_i_without_nsjail_the_container_refuses_to_start(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as profile:
            json.dump(NO_LANDLOCK, profile)
        self.addCleanup(os.unlink, profile.name)
        name = self.start("nonsjail", "--mount",
                          "type=bind,src=/dev/null,dst=/usr/local/bin/nsjail,readonly",
                          wait=False, seccomp=profile.name)
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", name], capture_output=True,
                        timeout=60)
        for _ in range(40):
            if self.inspect(name, "{{.State.Running}}") != "true":
                break
            time.sleep(1)
        running = self.inspect(name, "{{.State.Running}}")
        if running == "true":
            leak = ""
            if self.healthy(name):
                found = self.run_probe(name)
                leak = json.dumps({pid: entry["environ"] for pid, entry in found["proc"].items()})
            self.fail("the executor runs evals in the subprocess fallback; server environ: " + leak)
        self.assertNotEqual(self.inspect(name, "{{.State.ExitCode}}"), "0")
        self.assertIn("SANDBOX_REQUIRED", self.logs(name))

    def test_iii_no_route_answers_without_the_token_except_health_and_ready(self):
        outcomes = {}
        for path in ("/execute", "/health", "/ready", "/", "/execute/", "/nonexistent"):
            for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
                data = json.dumps(PYTHON).encode() if method in ("POST", "PUT", "PATCH") else None
                req = urllib.request.Request(f"http://{self.address}:8060{path}", data=data,
                                             method=method)
                try:
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        outcomes[(method, path)] = resp.status
                except urllib.error.HTTPError as error:
                    outcomes[(method, path)] = error.code
        for (method, path), status in outcomes.items():
            with self.subTest(method=method, path=path):
                if path == "/execute" and method == "POST":
                    self.assertEqual(status, 401)
                elif path in ("/health", "/ready") and method in ("GET", "OPTIONS"):
                    self.assertIn(status, (200, 503))
                elif method == "OPTIONS" and path == "/execute":
                    self.assertEqual(status, 200)
                else:
                    self.assertIn(status, (404, 405))


if __name__ == "__main__":
    unittest.main()
