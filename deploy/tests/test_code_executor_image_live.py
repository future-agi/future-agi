"""Container-image and host-nsjail integration tests for code-executor.

Opt-in when CODE_EXECUTOR_TEST_IMAGE is set or nsjail is present on the host;
kept under deploy/tests/ so backend pytest shards emit zero runtime skips.
"""

from __future__ import annotations

import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
EXECUTOR = ROOT / "futureagi" / "code-executor"
NSJAIL = shutil.which("nsjail")
SYNTHETIC_TOKEN = "synthetic-test-token-0123456789abcdef0123456789"
PYTHON = {"code": "def evaluate():\n    return True\n", "language": "python", "timeout": 5}


def load_module(name, path, stubs=None):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs or {}):
        spec.loader.exec_module(module)
    return module


def load_server(token=SYNTHETIC_TOKEN):
    guard = load_module("egress_guard", EXECUTOR / "egress_guard.py")
    falcon = SimpleNamespace(
        App=mock.Mock,
        HTTP_401="401 Unauthorized",
        HTTP_503="503 Service Unavailable",
    )
    env = {} if token is None else {"CODE_EXECUTOR_API_TOKEN": token}
    with mock.patch.dict(sys.modules, {"falcon": falcon, "egress_guard": guard}), \
            mock.patch.dict(os.environ, env):
        if token is None:
            os.environ.pop("CODE_EXECUTOR_API_TOKEN", None)
        return load_module("executor_image_live_server", EXECUTOR / "server.py")


def post(server, body):
    req = SimpleNamespace(
        bounded_stream=SimpleNamespace(read=lambda: json.dumps(body).encode()),
        get_header=lambda name, default=None: (
            f"Bearer {SYNTHETIC_TOKEN}" if name.lower() == "authorization" else default
        ),
    )
    resp = SimpleNamespace(media=None, status="200 OK")
    server.ExecuteResource().on_post(req, resp)
    return resp.media


# How every run's answer starts when nsjail cannot create its namespaces on the host.
SANDBOX_HOST_REFUSAL = (
    "The code sandbox could not start a run on this host: nsjail could not"
)

# POST /execute on the server's unix socket, from inside the container: the token on the
# first line of stdin, the JSON body after it. Prints the answer's body.
EXECUTE_CLIENT = r"""
import socket, sys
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
"""


@unittest.skipUnless(
    os.environ.get("CODE_EXECUTOR_TEST_IMAGE") and shutil.which("docker"),
    "set CODE_EXECUTOR_TEST_IMAGE to a built futureagi/code-executor image (needs Docker)",
)
class ImageInitTests(unittest.TestCase):
    """This checkout's init in the image, under the Compose service's options, with the image's own nft."""

    # Synthetic: the executor refuses every request without a token.
    TOKEN = "synthetic-" + "0" * 32
    OPTIONS = (
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--cap-add",
        "NET_ADMIN",
        "--read-only",
        "--security-opt",
        "seccomp=unconfined",
        "--security-opt",
        "apparmor=unconfined",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,mode=1777",
        "--tmpfs",
        "/sandbox/scripts:rw,nosuid,nodev,noexec,uid=65534,gid=65534,mode=0700",
        "-e",
        "CODE_EXECUTOR_EGRESS_PORTS=80,443",
        "-e",
        "CODE_EXECUTOR_INTERNAL_CIDRS=",
        "-e",
        "CODE_EXECUTOR_API_TOKEN=" + TOKEN,
    )
    HEALTH = ("python3", "-I", "-S", "/sandbox/executor_health.py")

    def start(self, *mounted):
        image = os.environ["CODE_EXECUTOR_TEST_IMAGE"]
        name = f"executor-init-test-{os.getpid()}-{self._testMethodName[5:]}"
        mounts = []
        for file in ("executor_init.py", "executor_health.py", *mounted):
            mounts += ["-v", f"{EXECUTOR / file}:/sandbox/{file}:ro"]
        started = subprocess.run(
            ["docker", "run", "-d", "--name", name, *self.OPTIONS, *mounts, image],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.addCleanup(
            subprocess.run,
            ["docker", "rm", "-f", name],
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        healthy = False
        for _ in range(30):
            if self.healthy(name):
                healthy = True
                break
            if self.inspect(name, "{{.State.Running}}") != "true":
                break
            time.sleep(2)
        self.assertTrue(healthy, "executor did not start: " + self.logs(name))
        return name

    def healthy(self, name):
        return (
            subprocess.run(
                ["docker", "exec", name, *self.HEALTH], capture_output=True, timeout=30
            ).returncode
            == 0
        )

    def inspect(self, name, field):
        return subprocess.run(
            ["docker", "inspect", "--format", field, name],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()

    def logs(self, name):
        logs = subprocess.run(
            ["docker", "logs", name], capture_output=True, text=True, timeout=60
        )
        return (logs.stdout + logs.stderr)[-2000:]

    def stop_cleanly(self, name):
        """docker stop with a 10 s grace period returns within it, and the container
        exits 0."""
        began = time.monotonic()
        stopped = subprocess.run(
            ["docker", "stop", "-t", "10", name],
            capture_output=True,
            text=True,
            timeout=60,
        )
        seconds = time.monotonic() - began
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertLess(seconds, 10, self.logs(name))
        self.assertEqual(
            self.inspect(name, "{{.State.ExitCode}}"), "0", self.logs(name)
        )

    def test_init_installs_the_policy_and_the_server_answers(self):
        self.start()

    def test_init_reaps_background_processes_and_the_server_keeps_answering(self):
        name = self.start()
        for code in range(1, 6):
            # Returns at once and leaves a background process that exits two seconds later.
            command = (
                f'(sh -c "sleep 2; exit {code}" </dev/null >/dev/null 2>&1 &); exit 0'
            )
            ran = subprocess.run(
                ["docker", "exec", name, "sh", "-c", command],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
        for _ in range(10):
            time.sleep(1)
            if self.inspect(name, "{{.State.Running}}") != "true":
                break
        self.assertEqual(
            self.inspect(name, "{{.State.Running}}"), "true", self.logs(name)
        )
        self.assertTrue(self.healthy(name), self.logs(name))
        self.stop_cleanly(name)

    def test_a_stop_signal_ends_the_server_cleanly_within_the_grace_period(self):
        self.stop_cleanly(self.start())

    def test_a_javascript_run_starts_node_in_its_jail_and_returns_its_result(self):
        """node aborted under the JavaScript jail's 512 MB address-space limit, so
        every JavaScript run answered an error. With this checkout's server, a run whose
        evaluate() returns 1 + 2 answers 3."""
        name = self.start("server.py", "egress_guard.py", "egress_runtime.py")
        body = {
            "code": "function evaluate() { return 1 + 2; }",
            "language": "javascript",
            "timeout": 30,
        }
        ran = subprocess.run(
            ["docker", "exec", "-i", name, "python3", "-I", "-c", EXECUTE_CLIENT],
            input=self.TOKEN + "\n" + json.dumps(body),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(ran.returncode, 0, ran.stderr + self.logs(name))
        answer = json.loads(ran.stdout)
        if str(answer.get("data")).startswith(SANDBOX_HOST_REFUSAL):
            # For example kernel.apparmor_restrict_unprivileged_userns=1 without the
            # fa-code-executor profile: no jail starts here, in any language.
            self.skipTest(
                "nsjail cannot create namespaces on this host: " + answer["data"]
            )
        self.assertEqual(answer.get("status"), "success", answer)
        self.assertEqual(answer.get("data"), 3, answer)


@unittest.skipUnless(NSJAIL, "needs nsjail on this host: skipped, not green")
class RealJailTests(unittest.TestCase):
    """The tests that need a real nsjail and user namespaces. Without them they are reported
    as skipped."""

    @classmethod
    def setUpClass(cls):
        cls.server = load_server()
        if not cls.server.NSJAIL_AVAILABLE:
            raise unittest.SkipTest("nsjail is not usable: skipped, not green")

    def run_none(self, code, input_data=None, **extra):
        body = {
            "code": code,
            "input_data": input_data or {},
            "language": "python",
            "timeout": 10,
            "network": "none",
            "require_sandbox": True,
            **extra,
        }
        return post(self.server, body)

    def test_network_probe_reaches_nothing(self):
        probe = """
import socket

def main(**kwargs):
    failed = []
    def attempt(name, fn):
        try:
            fn()
        except Exception:
            failed.append(name)
    def connect(family, address):
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(2)
        try:
            s.connect(address)
        finally:
            s.close()
    attempt("metadata", lambda: connect(socket.AF_INET, ("169.254.169.254", 80)))
    attempt("internal", lambda: connect(socket.AF_INET, ("10.0.0.1", 80)))
    attempt("internal2", lambda: connect(socket.AF_INET, ("172.17.0.1", 80)))
    attempt("host_port", lambda: connect(socket.AF_INET, ("127.0.0.1", 8080)))
    attempt("dns", lambda: socket.getaddrinfo("example.com", 80))
    attempt("ipv6", lambda: connect(socket.AF_INET6, ("::1", 80)))
    attempt("ipv6_public", lambda: connect(socket.AF_INET6, ("2001:4860:4860::8888", 53)))
    attempt("raw", lambda: socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP))
    attempt("packet", lambda: socket.socket(socket.AF_PACKET, socket.SOCK_RAW))
    interfaces = [name for _, name in socket.if_nameindex()]
    return ",".join(failed) + "|" + ",".join(interfaces)
"""
        result = self.run_none(probe)
        self.assertEqual(result["status"], "success", result)
        failed, interfaces = result["data"]["result"].split("|")
        self.assertEqual(
            failed.split(","),
            [
                "metadata",
                "internal",
                "internal2",
                "host_port",
                "dns",
                "ipv6",
                "ipv6_public",
                "raw",
                "packet",
            ],
        )
        self.assertLessEqual(set(interfaces.split(",")), {"lo"})

    def test_two_concurrent_runs_cannot_see_each_other(self):
        code = """
import os, time

def main(**kwargs):
    me = kwargs["me"]
    with open("/tmp/mine_" + me, "w") as handle:
        handle.write("secret-" + me)
    os.makedirs("/dev/shm/x", exist_ok=True)
    open("/dev/shm/x/" + me, "w").close()
    time.sleep(2)
    seen = sorted(os.listdir("/tmp")) + sorted(os.listdir("/dev/shm/x")) + sorted(os.listdir("/sandbox/scripts"))
    return ",".join(seen)
"""
        answers = {}

        def go(me):
            answers[me] = self.run_none(code, {"me": me})

        threads = [threading.Thread(target=go, args=(me,)) for me in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for me, other in (("one", "two"), ("two", "one")):
            self.assertEqual(answers[me]["status"], "success", answers[me])
            seen = answers[me]["data"]["result"]
            self.assertIn("mine_" + me, seen)
            self.assertNotIn(other, seen)
            self.assertEqual(seen.count("run.py"), 1)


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
        for path in ("/execute", "/health", "/healthz", "/readyz", "/", "/execute/", "/nonexistent"):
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
                elif path in ("/health", "/healthz", "/readyz") and method in ("GET", "OPTIONS"):
                    self.assertIn(status, (200, 503))
                elif method == "OPTIONS" and path == "/execute":
                    self.assertEqual(status, 200)
                else:
                    self.assertIn(status, (404, 405))


if __name__ == "__main__":
    unittest.main()
