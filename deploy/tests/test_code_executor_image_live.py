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
# A host that restricts user namespaces runs no jail under "unconfined": load
# deploy/apparmor/fa-code-executor-relaxed there and name it here.
APPARMOR = os.environ.get("CODE_EXECUTOR_TEST_APPARMOR", "unconfined")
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

# The identity and capabilities of init and of every process of its server, as JSON.
PROCESS_RIGHTS = r"""
import glob, json
found = []
for path in glob.glob("/proc/[0-9]*"):
    argv = open(path + "/cmdline").read().split("\0")
    if path == "/proc/1" or "server:app" in argv:
        lines = (line.split() for line in open(path + "/status"))
        found.append({line[0][:-1]: line[1] for line in lines
                      if line[0].startswith(("Uid:", "Cap", "NoNewPrivs:"))})
print(json.dumps(found))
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
        f"apparmor={APPARMOR}",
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

    def start(self, *mounted, options=OPTIONS):
        image = os.environ["CODE_EXECUTOR_TEST_IMAGE"]
        name = f"executor-init-test-{os.getpid()}-{self._testMethodName[5:]}"
        mounts = []
        for file in ("executor_init.py", "executor_health.py", *mounted):
            mounts += ["-v", f"{EXECUTOR / file}:/sandbox/{file}:ro"]
        started = subprocess.run(
            ["docker", "run", "-d", "--name", name, *options, *mounts, image],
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

    # How the Compose files up to v1.68 start it. They follow the image tag "latest", so
    # `docker compose pull` puts this image under them.
    OLD_FILES = (
        "--privileged",
        "--security-opt",
        "label=disable",
        "--security-opt",
        f"apparmor={APPARMOR}",
        "-e",
        "CODE_EXECUTOR_API_TOKEN=" + TOKEN,
    )

    # The same rights without the word "privileged". Docker 28, for one, forgets the named
    # profile of a privileged container at its second start, and a host that restricts user
    # namespaces then refuses every run. The old files name no profile; these tests do.
    OLD_FILES_STARTED_AGAIN = (
        "--cap-add",
        "ALL",
        "--security-opt",
        "seccomp=unconfined",
        "--security-opt",
        "systempaths=unconfined",
        *OLD_FILES[1:],
    )

    def test_a_privileged_start_gives_every_other_right_up_and_serves(self):
        name = self.start(options=self.OLD_FILES)
        self.assertIn("The files are older than the images", self.logs(name))
        # Init, its server and the workers: no rights, and none to be had again.
        ran = subprocess.run(
            ["docker", "exec", name, "python3", "-I", "-c", PROCESS_RIGHTS],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        processes = json.loads(ran.stdout)
        self.assertGreater(len(processes), 2, processes)
        for rights in processes:
            self.assertEqual(rights.pop("CapBnd"), f"{1 << 12:016x}")
            self.assertEqual(rights.pop("Uid"), "65534")
            self.assertEqual(rights.pop("NoNewPrivs"), "1")
            self.assertEqual(set(rights.values()), {"0" * 16}, rights)

    def ready(self, name):
        return (
            subprocess.run(
                ["docker", "exec", name, *self.HEALTH, "/readyz"], capture_output=True, timeout=30
            ).returncode
            == 0
        )

    def wait_until(self, name, what):
        for _ in range(30):
            if what(name):
                return
            time.sleep(1)
        self.fail(f"not {what.__name__} again: " + self.logs(name))

    def test_the_container_starts_again_in_the_same_network(self):
        """As Kubernetes does it in a pod, where the policy of the start before is still
        there: after a clean end, a hard one, and several times."""
        for files, options in (("new", self.OPTIONS), ("old", self.OLD_FILES_STARTED_AGAIN)):
            with self.subTest(files=files):
                network = f"executor-init-test-{os.getpid()}-network"
                subprocess.run(["docker", "run", "-d", "--name", network, "--entrypoint", "sleep",
                                os.environ["CODE_EXECUTOR_TEST_IMAGE"], "600"],
                               capture_output=True, timeout=60, check=True)
                self.addCleanup(subprocess.run, ["docker", "rm", "-f", network],
                                capture_output=True, timeout=60)
                name = self.start("server.py", "egress_guard.py", "egress_runtime.py",
                                  options=(*options, "--network", f"container:{network}"))
                for signal in ("TERM", "KILL", "KILL"):
                    subprocess.run(["docker", "kill", "-s", signal, name],
                                   capture_output=True, timeout=60, check=True)
                    subprocess.run(["docker", "wait", name], capture_output=True, timeout=60)
                    subprocess.run(["docker", "start", name],
                                   capture_output=True, timeout=60, check=True)
                    self.wait_until(name, self.healthy)
                self.wait_until(name, self.ready)
                self.doCleanups()

    def test_a_start_finds_out_anew_whether_a_run_works(self):
        """/tmp outlasts a restart under the old files, and with it the note of the start
        before. What an administrator put in its place does not stop a start."""
        name = self.start("server.py", options=self.OLD_FILES_STARTED_AGAIN)
        self.assertIn("The files are older than the images", self.logs(name))
        note = "/tmp/fa-code-executor.a-run-has-worked"

        def look(*command):
            return subprocess.run(["docker", "exec", "-u", "0", name, *command],
                                  capture_output=True, text=True, timeout=30).stdout

        self.wait_until(name, self.ready)
        before = look("cat", note)
        self.assertEqual(len(before), 32, before)
        subprocess.run(["docker", "restart", name], capture_output=True, timeout=60, check=True)
        self.wait_until(name, self.healthy)
        self.assertEqual(look("cat", note), before)
        self.wait_until(name, self.ready)
        self.assertNotEqual(look("cat", note), before)
        look("sh", "-c", f"rm {note} && mkdir {note}")
        subprocess.run(["docker", "restart", name], capture_output=True, timeout=60, check=True)
        self.wait_until(name, self.healthy)
        self.wait_until(name, self.ready)

    def test_a_start_without_net_admin_is_refused(self):
        image = os.environ["CODE_EXECUTOR_TEST_IMAGE"]
        ran = subprocess.run(
            ["docker", "run", "--rm", "--cap-drop", "ALL", image],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertNotEqual(ran.returncode, 0)

    def test_a_stop_signal_ends_the_server_cleanly_within_the_grace_period(self):
        self.stop_cleanly(self.start())

    def test_a_javascript_run_starts_node_in_its_jail_and_returns_its_result(self):
        """node aborted under the JavaScript jail's 512 MB address-space limit, so
        every JavaScript run answered an error. With this checkout's server, a run whose
        evaluate() returns 1 + 2 answers 3."""
        self.assertEqual(
            self.run_code("javascript", "function evaluate() { return 1 + 2; }"), 3
        )

    def test_the_jail_accepts_iface_no_lo_and_hides_executor_sources(self):
        dockerfile = (EXECUTOR / "Dockerfile.base").read_text(encoding="utf-8")
        self.assertIn("ARG NSJAIL_REF=3.4", dockerfile)
        self.assertIn(
            "ARG NSJAIL_COMMIT=079d70dda4aa1edd9512cfd25ff1e47e316dc355",
            dockerfile,
        )
        name = self.start("server.py", "egress_guard.py", "egress_runtime.py")
        help_result = subprocess.run(
            ["docker", "exec", name, "nsjail", "--help"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--iface_no_lo", help_result.stdout + help_result.stderr)
        # Each run below starts a container of the same name.
        self.doCleanups()

        # Nothing listens in a run's network: with lo up the answer is ECONNREFUSED.
        python = (
            "import errno, os, socket\n"
            "def evaluate():\n"
            "    try:\n"
            "        with open('/sandbox/server.py', encoding='utf-8') as source:\n"
            "            visible = bool(source.read())\n"
            "    except OSError:\n"
            "        visible = False\n"
            "    with socket.socket() as probe:\n"
            "        probe.settimeout(2)\n"
            "        code = probe.connect_ex(('127.0.0.1', 80))\n"
            "    return {\n"
            "        'visible': visible,\n"
            "        'config': os.listdir('/sandbox/config'),\n"
            "        'loopback': errno.errorcode.get(code, code),\n"
            "        'value': 2 + 2,\n"
            "    }\n"
        )
        javascript = (
            "function evaluate() {\n"
            "  let visible;\n"
            "  try {\n"
            "    visible = Boolean(\n"
            "      require('fs').readFileSync('/sandbox/server.py', 'utf8')\n"
            "    );\n"
            "  }\n"
            "  catch (_) { visible = false; }\n"
            "  const config = require('fs').readdirSync('/sandbox/config');\n"
            "  return {visible: visible, config: config, value: 2 + 2};\n"
            "}\n"
        )
        hidden = {"visible": False, "config": [], "value": 4}
        for language, code, expected in (
            ("python", python, {**hidden, "loopback": "ENETUNREACH"}),
            ("javascript", javascript, hidden),
        ):
            with self.subTest(language=language):
                self.assertEqual(self.run_code(language, code), expected)
            # Outside the subtest, so that a failed or skipped one cleans up as well.
            self.doCleanups()

    def test_a_javascript_run_can_load_the_modules_of_node(self):
        code = (
            "const crypto = require('crypto');\n"
            "function evaluate() {\n"
            "  const said = require('child_process').execSync('echo hi').toString();\n"
            "  return {score: 1, reason: crypto.createHash('md5').update('x').digest('hex') + said};\n"
            "}\n"
        )
        self.assertEqual(
            self.run_code("javascript", code)["reason"],
            "9dd4e461268c8034f5c8564e155c67a6hi\n",
        )

    def test_javascript_can_write_to_this_at_the_top(self):
        """As a file of node can: `this` is its exports. Libraries that are pasted in do."""
        for code, reason in (
            ("this.twice = (n) => n * 2;\nconst own = this;", "own.twice(2)"),
            ("(function (root) { root.twice = (n) => n * 2; })(this);\nconst own = this;", "own.twice(2)"),
            ("(function () { this.four = 4; }).call(this);\nconst own = module.exports;", "own.four"),
        ):
            with self.subTest(code=code):
                answer = self.run_code(
                    "javascript",
                    code + "\nfunction evaluate() { return {score: 1, reason: String(" + reason + ")}; }",
                )
                self.assertEqual(answer["reason"], "4")
                self.doCleanups()

    def test_a_file_of_the_executor_put_over_the_images_own_is_used(self):
        """A repair may be a mounted file or a COPY on top of the image. Python must not
        go on with what the image has compiled."""
        with tempfile.TemporaryDirectory() as folder:
            os.chmod(folder, 0o755)
            mine = Path(folder) / "mine.py"
            mine.write_text("print('mine')\n")
            mine.chmod(0o644)
            for module in ("server", "egress_runtime"):
                ran = subprocess.run(
                    ["docker", "run", "--rm", "--entrypoint", "python",
                     "-v", f"{mine}:/sandbox/{module}.py:ro",
                     os.environ["CODE_EXECUTOR_TEST_IMAGE"], "-c",
                     f"import sys; sys.path.insert(0, '/sandbox'); import {module}"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(ran.stdout, "mine\n", ran.stderr)

    def test_a_run_does_not_see_the_file_that_kubernetes_puts_into_dev(self):
        with tempfile.NamedTemporaryFile() as there:
            os.chmod(there.name, 0o666)
            options = (*self.OPTIONS, "-v", f"{there.name}:/dev/termination-log")
            code = (
                "def evaluate():\n"
                "    with open('/dev/termination-log', 'w') as f: f.write('x')\n"
                "    return {'score': 1, 'reason': repr(open('/dev/termination-log').read())}\n"
            )
            self.assertEqual(self.run_code("python", code, options=options)["reason"], "''")
            self.assertEqual(Path(there.name).read_text(), "")

    def test_a_python_run_can_use_asyncio(self):
        code = (
            "import asyncio\n"
            "async def two():\n"
            "    return sum(await asyncio.gather(asyncio.sleep(0, 1), asyncio.sleep(0, 1)))\n"
            "def evaluate():\n"
            "    return {'score': 1, 'reason': str(asyncio.run(two()))}\n"
        )
        self.assertEqual(self.run_code("python", code)["reason"], "2")

    def test_a_run_sees_the_machine_in_proc_and_no_process(self):
        code = (
            "import os\n"
            "def evaluate():\n"
            "    lines = [open(f).readline().split(':')[0].strip() for f in ('/proc/cpuinfo', '/proc/meminfo')]\n"
            "    return {'score': 1, 'reason': '%s %s' % (sorted(os.listdir('/proc')), lines)}\n"
        )
        self.assertEqual(
            self.run_code("python", code)["reason"],
            "['cpuinfo', 'meminfo'] ['processor', 'MemTotal']",
        )

    def test_ready_says_whether_a_run_can_start(self):
        """Asked over the socket, as a probe inside the container does."""
        name = self.start("server.py", "egress_guard.py", "egress_runtime.py")
        ask = (
            "import socket\n"
            "s = socket.socket(socket.AF_UNIX); s.settimeout(30)\n"
            "s.connect('/tmp/fa-code-executor.sock')\n"
            "s.sendall(b'GET /readyz HTTP/1.0\\r\\nHost: x\\r\\n\\r\\n')\n"
            "d = b''\n"
            "while c := s.recv(4096): d += c\n"
            "print(d.split()[1].decode())\n"
        )
        ran = subprocess.run(
            ["docker", "exec", name, "python3", "-I", "-c", ask],
            capture_output=True,
            text=True,
            timeout=60,
        )
        works = "sandbox_unavailable" not in self.logs(name)
        self.assertEqual(ran.stdout.strip(), "200" if works else "503", ran.stderr)

    def test_the_image_holds_compiled_python(self):
        """The server and the runs cannot write any. Without it a short run takes four
        times as long, most of it to compile the standard library."""
        check = (
            "import ctypes, functools, importlib.util, json, numpy, os, re, typing\n"
            "for m in (ctypes, functools, json, numpy, re, typing):\n"
            "    assert os.path.exists(importlib.util.cache_from_source(m.__file__)), m\n"
        )
        ran = subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "python",
             os.environ["CODE_EXECUTOR_TEST_IMAGE"], "-I", "-c", check],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_a_run_under_the_old_files_gets_folders_of_its_own(self):
        code = (
            "import ctypes, os\n"
            "def evaluate():\n"
            "    with open('/dev/null', 'w') as null:\n"
            "        null.write('x')\n"
            "    libc = ctypes.CDLL(None, use_errno=True)\n"
            "    made = libc.syscall(248 if os.uname().machine == 'x86_64' else 217,\n"
            "        b'user', b'a', b'b', ctypes.c_size_t(1), ctypes.c_int(-3))\n"
            "    folders = [os.path.isdir(f) and os.listdir(f) or [] for f in ('/sys/fs/cgroup', '/sys/firmware')]\n"
            "    return {'score': 1, 'reason': '%s %s %s' % (sorted(os.listdir('/dev')), folders, made)}\n"
        )
        self.assertEqual(
            self.run_code("python", code, options=self.OLD_FILES)["reason"],
            "['full', 'null', 'random', 'shm', 'urandom', 'zero'] [[], []] -1",
        )

    def run_code(self, language, code, options=OPTIONS):
        """What this checkout's server answers for a run of the code."""
        name = self.start(
            "server.py", "egress_guard.py", "egress_runtime.py", options=options
        )
        body = {"code": code, "language": language, "timeout": 30}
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
        return answer.get("data")

    def test_a_python_run_uses_the_packages_of_the_app_image(self):
        """The packages Python code evals commonly import, each used in a run of its
        own under the run's address-space and process limits. No run needs a network."""
        runs = {
            "jsonschema": "import jsonschema\n"
            "    jsonschema.validate({'a': 1}, {'required': ['a']})\n    return 'ok'",
            "yaml": "import yaml\n    return yaml.safe_load('a: ok')['a']",
            "pydantic": "import pydantic\n"
            "    Row = pydantic.create_model('Row', a=(str, ...))\n"
            "    return Row(a='ok').a",
            "bs4": "import bs4\n"
            "    return bs4.BeautifulSoup('<b>ok</b>', 'lxml').b.text",
            "lxml": "import lxml.etree\n    return lxml.etree.fromstring('<a>ok</a>').text",
            "json_repair": "import json_repair\n    return json_repair.loads('{a: \"ok\"')['a']",
            "orjson": "import orjson\n    return orjson.loads(orjson.dumps('ok'))",
            "tenacity": "import tenacity\n"
            "    return tenacity.Retrying(stop=tenacity.stop_after_attempt(1))(lambda: 'ok')",
            "sqlparse": "import sqlparse\n    return sqlparse.format('ok')",
            "sqlglot": "import sqlglot\n    return sqlglot.parse_one('select ok').selects[0].name",
            "openai": "import openai\n    openai.OpenAI(api_key='synthetic')\n    return 'ok'",
            "anthropic": "import anthropic\n"
            "    anthropic.Anthropic(api_key='synthetic')\n    return 'ok'",
            # Its encodings are downloaded on first use.
            "tiktoken": "import tiktoken\n"
            "    return 'ok' if tiktoken.list_encoding_names() else 'none'",
        }
        name = self.start("server.py", "egress_guard.py", "egress_runtime.py")
        for package, code in runs.items():
            body = {
                "code": f"def evaluate(**kwargs):\n    {code}\n",
                "language": "python",
                "timeout": 30,
            }
            with self.subTest(package=package):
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
                    self.skipTest(
                        "nsjail cannot create namespaces on this host: " + answer["data"]
                    )
                self.assertEqual(answer.get("status"), "success", answer)
                # A string the eval returns is its reason.
                self.assertEqual(
                    answer.get("data"), {"result": 1.0, "reason": "ok"}, answer
                )

    def test_missing_extra_modules_makes_health_503_and_logs_boot_error(self):
        """CODE_EVAL_EXTRA_MODULES passes through executor-init to gunicorn/server.py
        and turns /health into 503 with the boot error log line."""
        image = os.environ["CODE_EXECUTOR_TEST_IMAGE"]
        name = f"executor-init-test-{os.getpid()}-extra-modules"
        started = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                *self.OPTIONS,
                "-e",
                "CODE_EVAL_EXTRA_MODULES=nonexistent_pkg_xyz",
                image,
            ],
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

        health_probe = r"""
import socket, sys
c = socket.socket(socket.AF_UNIX)
c.settimeout(5)
c.connect("/tmp/fa-code-executor.sock")
c.sendall(b"GET /health HTTP/1.0\r\nHost: localhost\r\n\r\n")
chunks = []
while True:
    d = c.recv(4096)
    if not d:
        break
    chunks.append(d)
sys.stdout.write(b"".join(chunks).decode())
"""
        response = ""
        last_err = ""
        for _ in range(30):
            ran = subprocess.run(
                ["docker", "exec", name, "python3", "-I", "-c", health_probe],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if ran.returncode == 0:
                normalized = ran.stdout.replace("\r\n", "\n")
                if "\n\n" in normalized:
                    response = normalized
                    break
            last_err = f"rc={ran.returncode} stdout={ran.stdout!r} stderr={ran.stderr!r}"
            if self.inspect(name, "{{.State.Running}}") != "true":
                break
            time.sleep(2)

        self.assertTrue(
            response, f"executor /health never answered ({last_err}): " + self.logs(name)
        )
        headers, body = response.split("\n\n", 1)
        status_line = headers.splitlines()[0]
        self.assertIn(" 503 ", status_line, response)
        self.assertEqual(
            json.loads(body),
            {
                "status": "error",
                "missing_extra_modules": ["nonexistent_pkg_xyz"],
            },
        )
        self.assertFalse(self.healthy(name), "executor_health.py must fail on 503")
        logs = self.logs(name)
        self.assertIn("CODE_EVAL_EXTRA_MODULES", logs)
        self.assertIn("nonexistent_pkg_xyz", logs)


@unittest.skipUnless(NSJAIL, "needs nsjail on this host: skipped, not green")
class RealJailTests(unittest.TestCase):
    """The tests that need a real nsjail and user namespaces. Without them they are reported
    as skipped."""

    @classmethod
    def setUpClass(cls):
        cls.server = load_server()
        if not cls.server.NSJAIL_AVAILABLE:
            raise unittest.SkipTest("nsjail is not usable: skipped, not green")

    def run_none(self, code, input_data=None):
        body = {
            "code": code,
            "input_data": input_data or {},
            "language": "python",
            "timeout": 10,
        }
        with mock.patch.dict(os.environ, {"CODE_EXECUTOR_ALLOW_NETWORK": "false"}):
            return post(self.server, body)

    def test_network_probe_reaches_nothing(self):
        probe = """
import socket

def evaluate(**kwargs):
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
    return {"result": ",".join(failed) + "|" + ",".join(interfaces)}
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

def evaluate(**kwargs):
    me = kwargs["me"]
    with open("/tmp/mine_" + me, "w") as handle:
        handle.write("secret-" + me)
    os.makedirs("/dev/shm/x", exist_ok=True)
    open("/dev/shm/x/" + me, "w").close()
    time.sleep(2)
    seen = sorted(os.listdir("/tmp")) + sorted(os.listdir("/dev/shm/x")) + sorted(os.listdir("/sandbox/scripts"))
    return {"result": ",".join(seen)}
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
        mounts = []
        for name in MOUNTED:
            mounts += ["-v", f"{EXECUTOR / name}:/sandbox/{name}:ro"]
        return [
            "--user", "65534:65534", "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
            "--read-only", "--security-opt", f"seccomp={seccomp}",
            "--security-opt", f"apparmor={APPARMOR}",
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

    def run_probe(self, name, targets=None):
        code = (f"MARKER = {self.token[::-1]!r}\nTARGETS = {targets or self.targets()!r}\n" + PROBE)
        body = {"code": code + "\ndef evaluate():\n    return json.loads(_probe())\n",
                "language": "python", "timeout": 60}
        ran = subprocess.run(["docker", "exec", "-i", name, "python3", "-I", "-c", CLIENT],
                             input=self.token + "\n" + json.dumps(body), capture_output=True,
                             text=True, timeout=120)
        answer = json.loads(ran.stdout)
        data = answer.get("data")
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

    def test_i_jail_cannot_reach_the_token(self):
        found = self.run_probe(self.name)
        self.assert_token_unreachable(found)
        self.assertEqual(found["proc"], {"1": found["proc"]["1"]}, found["proc"])

    def test_ii_egress_jail_opens_no_connection_to_any_server_port(self):
        self.assertIn(8060, self.ports)
        self.assert_no_connection(self.run_probe(self.name))
        egress_name = self.start("egress", "-e", "CODE_EXECUTOR_ALLOW_NETWORK=true")
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", egress_name], capture_output=True, timeout=60)
        addr = self.inspect(egress_name, "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}")
        ports = self.listening_ports(egress_name)
        targets = [[host, port] for port in ports for host in ("127.0.0.1", "::1", "0.0.0.0", addr)]
        found = self.run_probe(egress_name, targets=targets)
        self.assert_token_unreachable(found)
        self.assert_no_connection(found)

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


# server.py's per-run process budget (CODE_EXECUTOR_MAX_PROCESSES, not set here).
PROCESS_BUDGET = 64

# Forks until the kernel refuses, keeps the children alive for HOLD seconds, and
# answers how many it started and why it stopped. The run answers once its children
# have exited, so they exit soon after HOLD.
FORK_PYTHON = """
import errno, os, time

def evaluate(**kwargs):
    started, stop = 0, ""
    while started < 2000:
        try:
            pid = os.fork()
        except OSError as error:
            stop = errno.errorcode.get(error.errno, str(error.errno))
            break
        if pid == 0:
            time.sleep(HOLD + 3)
            os._exit(0)
        started += 1
    time.sleep(HOLD)
    return {"started": started, "stop": stop}
"""

# The same with child_process. A refused spawn has no pid; its error event comes later.
FORK_JAVASCRIPT = """
function evaluate() {
  const load = typeof require === 'function' ? require
    : process.mainModule.require.bind(process.mainModule);
  const cp = load('child_process');
  let started = 0, stop = '';
  while (started < 2000) {
    const child = cp.spawn('/bin/sleep', [String(HOLD + 3)], { stdio: 'ignore' });
    child.on('error', () => {});
    if (child.pid === undefined) { stop = 'refused'; break; }
    started++;
  }
  const end = Date.now() + HOLD * 1000;
  while (Date.now() < end) {}
  return { started: started, stop: stop };
}
"""

# Each language's trivial eval and the answer's data.
TRIVIAL = {
    "python": ("def evaluate(**kwargs):\n    return {'result': 1.0, 'reason': 'ok'}\n",
               {"result": 1.0, "reason": "ok"}),
    "javascript": ("function evaluate() { return 1 + 2; }", 3),
}


@unittest.skipUnless(os.environ.get("CODE_EXECUTOR_TEST_IMAGE") and shutil.which("docker"),
                     "set CODE_EXECUTOR_TEST_IMAGE to a built futureagi/code-executor image (needs Docker)")
class LiveProcessBudgetTests(unittest.TestCase):
    """The process budget as the kernel enforces it in real jails, on the default Python
    and JavaScript paths with network off and on: a fork loop stops at the budget, and
    other runs keep working while one run holds all of its budget."""

    @classmethod
    def setUpClass(cls):
        cls.token = "synthetic-" + secrets.token_hex(24)
        cls.names = {}
        try:
            for network in ("false", "true"):
                cls.names[network] = cls.start(network)
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        for name in cls.names.values():
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)

    @classmethod
    def start(cls, network):
        name = f"executor-budget-{os.getpid()}-{network}"
        seccomp = ROOT / "deploy" / "seccomp" / "fa-code-executor.json"
        mounts = []
        for file in MOUNTED:
            mounts += ["-v", f"{EXECUTOR / file}:/sandbox/{file}:ro"]
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
        cls.names[network] = name
        started = subprocess.run(
            ["docker", "run", "-d", "--name", name,
             "--user", "65534:65534", "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
             "--read-only", "--security-opt", f"seccomp={seccomp}",
             "--security-opt", f"apparmor={APPARMOR}",
             "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777",
             "--tmpfs", "/sandbox/scripts:rw,nosuid,nodev,noexec,uid=65534,gid=65534,mode=0700",
             "-e", "CODE_EXECUTOR_EGRESS_PORTS=80,443", "-e", "CODE_EXECUTOR_INTERNAL_CIDRS=",
             "-e", f"CODE_EXECUTOR_ALLOW_NETWORK={network}",
             "-e", f"CODE_EXECUTOR_API_TOKEN={cls.token}", *mounts,
             os.environ["CODE_EXECUTOR_TEST_IMAGE"]],
            capture_output=True, text=True, timeout=120)
        assert started.returncode == 0, started.stderr
        for _ in range(30):
            if cls.healthy(name):
                return name
            time.sleep(1)
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=60)
        raise AssertionError("executor did not start: " + (logs.stdout + logs.stderr)[-2000:])

    @staticmethod
    def healthy(name):
        return subprocess.run(
            ["docker", "exec", name, "python3", "-I", "-S", "/sandbox/executor_health.py"],
            capture_output=True, timeout=30).returncode == 0

    def execute(self, name, language, code, timeout=30):
        body = {"code": code, "language": language, "timeout": timeout, "input_data": {}}
        ran = subprocess.run(["docker", "exec", "-i", name, "python3", "-I", "-c", EXECUTE_CLIENT],
                             input=self.token + "\n" + json.dumps(body), capture_output=True,
                             text=True, timeout=timeout + 60)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        answer = json.loads(ran.stdout)
        if str(answer.get("data")).startswith(SANDBOX_HOST_REFUSAL):
            self.skipTest("nsjail cannot create namespaces on this host: " + answer["data"])
        return answer

    def fork_loop(self, name, language, hold):
        code = (FORK_PYTHON if language == "python" else FORK_JAVASCRIPT).replace("HOLD", str(hold))
        return self.execute(name, language, code, timeout=45)

    def assert_stopped_at_budget(self, answer):
        self.assertEqual(answer.get("status"), "success", answer)
        data = answer["data"]
        # The run itself (and node's own threads) count against the budget.
        self.assertLess(data["started"], PROCESS_BUDGET, data)
        self.assertGreaterEqual(data["started"], PROCESS_BUDGET // 2, data)
        self.assertIn(data["stop"], ("EAGAIN", "refused"), data)

    def test_a_fork_loop_stops_at_the_process_budget(self):
        for network, name in self.names.items():
            for language in ("python", "javascript"):
                with self.subTest(network=network, language=language):
                    self.assert_stopped_at_budget(self.fork_loop(name, language, 1))

    def test_other_runs_work_while_one_run_holds_its_whole_budget(self):
        for network, name in self.names.items():
            for language in ("python", "javascript"):
                with self.subTest(network=network, holder=language):
                    held = {}
                    holder = threading.Thread(
                        target=lambda: held.setdefault("a", self.fork_loop(name, language, 15)))
                    holder.start()
                    time.sleep(5)
                    try:
                        self.assertTrue(self.healthy(name))
                        for other in ("python", "javascript"):
                            code, expected = TRIVIAL[other]
                            answer = self.execute(name, other, code)
                            self.assertEqual(answer.get("status"), "success", answer)
                            self.assertEqual(answer.get("data"), expected, answer)
                        # A second fork loop gets a budget of its own, not what is left.
                        self.assert_stopped_at_budget(self.fork_loop(name, "python", 1))
                    finally:
                        holder.join(90)
                    self.assert_stopped_at_budget(held["a"])


if __name__ == "__main__":
    unittest.main()
