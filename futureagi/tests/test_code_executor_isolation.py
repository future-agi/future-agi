"""The executor's request contract for code that must run isolated and without a network, and
the way a run's result gets back to the executor.

Request fields (all optional; absent ones keep the executor's behaviour for evals):
  network          "egress" (default) or "none". "none" runs the jail with an empty network
                   namespace and no egress guard; it needs the sandbox.
  require_sandbox  true refuses to run, answering error_code SANDBOX_REQUIRED, when nsjail is
                   missing or cannot start a jail, instead of using the shared-user fallback.
  max_output_bytes lowers this run's output limit; never raises the server's.
  memory_mb        lowers this run's address-space limit; never raises the server's.

A run that uses either "none" or require_sandbox goes through the isolated runner: customer code
runs in a child process whose stdin, stdout and stderr are discarded, and its result comes back
over a pipe the code does not own. The parent writes it to stdout as one line framed with a
per-run nonce that only the parent learns, after the child has ended.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

EXECUTOR = Path(__file__).resolve().parents[1] / "code-executor"
SYNTHETIC_API_TOKEN = "synthetic-test-token-0123456789abcdef0123456789"
NSJAIL = shutil.which("nsjail")


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_server():
    """server.py with falcon stubbed."""
    guard = load_module("egress_guard", EXECUTOR / "egress_guard.py")
    stubs = {"falcon": SimpleNamespace(App=mock.Mock), "egress_guard": guard}
    with mock.patch.dict(sys.modules, stubs), mock.patch.dict(
        os.environ, {"CODE_EXECUTOR_API_TOKEN": SYNTHETIC_API_TOKEN}
    ):
        return load_module("executor_isolation_under_test", EXECUTOR / "server.py")


def post(server, body):
    """What POST /execute answers for this JSON body."""
    request = SimpleNamespace(
        bounded_stream=SimpleNamespace(read=lambda: json.dumps(body).encode()),
        get_header=lambda name, default=None: (
            f"Bearer {SYNTHETIC_API_TOKEN}" if name == "Authorization" else default
        ),
    )
    response = SimpleNamespace(media=None)
    server.ExecuteResource().on_post(request, response)
    return response.media


COLUMN_CODE = "def main(**kwargs):\n    return str(kwargs)\n"


def column_request(**extra):
    return {
        "code": COLUMN_CODE,
        "input_data": {"a": "1"},
        "language": "python",
        "timeout": 5,
        **extra,
    }


def framed(nonce, payload):
    return f"\n{nonce}:{json.dumps(payload)}\n".encode()


class FakeJail:
    """Stands in for subprocess.run of the nsjail command: records the command and answers like
    the isolated runner does, with a result framed by the nonce it was given on stdin."""

    def __init__(self, server, payload=None, stdout=None, stderr=b"", returncode=0):
        self.server = server
        self.calls = []
        self.payload = payload or {"status": "success", "data": {"result": "ok"}}
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        nonce = kwargs.get("input", b"").decode()
        kwargs["stdout"].write(
            self.stdout if self.stdout is not None else framed(nonce, self.payload)
        )
        kwargs["stderr"].write(self.stderr)
        return SimpleNamespace(returncode=self.returncode)

    def flags(self):
        argv = self.calls[0][0]
        return argv[: argv.index("--")]

    def command(self):
        argv = self.calls[0][0]
        return argv[argv.index("--") + 1 :]


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.server = load_server()
        self.server.NSJAIL_AVAILABLE = True
        self.server.NSJAIL_PATH = "/synthetic/nsjail"
        self.scripts = []

        def write_run_script(script, suffix):
            path = f"/sandbox/scripts/eval_{len(self.scripts):032d}{suffix}"
            self.scripts.append(path)
            return path

        patches = [
            mock.patch.object(
                self.server, "_write_run_script", side_effect=write_run_script
            ),
            mock.patch.object(self.server.os, "makedirs"),
            mock.patch.object(self.server.os, "remove"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.prepared = mock.Mock(return_value=None)
        patch = mock.patch.object(self.server, "_prepare_network", self.prepared)
        patch.start()
        self.addCleanup(patch.stop)

    def refuse_every_other_way_to_run(self):
        for name in (
            "_run_contained",
            "_execute_python_fallback",
            "_execute_python_nsjail",
        ):
            patch = mock.patch.object(
                self.server, name, side_effect=AssertionError(name)
            )
            patch.start()
            self.addCleanup(patch.stop)

    def run_with(self, body, **jail):
        fake = FakeJail(self.server, **jail)
        with mock.patch.object(self.server.subprocess, "run", fake):
            return post(self.server, body), fake


class NetworkNoneTests(ServerCase):
    def test_none_network_runs_without_a_host_network_but_with_the_inner_filter(self):
        result, jail = self.run_with(column_request(network="none"))
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["data"], {"result": "ok"})
        self.assertNotIn("-N", jail.flags())  # an own, empty network namespace
        # No nftables policy to verify, but the run still execs through
        # egress_guard's seccomp filter (no new user namespaces, IP sockets only).
        self.assertEqual(
            jail.command()[:3],
            [self.server.PYTHON_PATH, "-I", self.server.EGRESS_GUARD],
        )
        self.prepared.assert_not_called()
        self.assertEqual(jail.command()[-1], "/sandbox/scripts/run.py")

    def test_the_default_network_keeps_the_egress_guard(self):
        result, jail = self.run_with(column_request(require_sandbox=True))
        self.assertEqual(result["status"], "success")
        self.assertIn("-N", jail.flags())
        self.assertIn(self.server.EGRESS_GUARD, jail.command())
        self.prepared.assert_called_once()

    def test_a_request_without_the_new_fields_runs_the_eval_path_as_before(self):
        with mock.patch.object(
            self.server,
            "_execute_python_nsjail",
            return_value={"status": "success", "data": 1},
        ) as evaluate:
            result = post(
                self.server,
                {"code": "def evaluate():\n    return 1", "language": "python"},
            )
        evaluate.assert_called_once()
        self.assertEqual(result["data"], 1)

    def test_none_network_needs_a_jail_even_without_require_sandbox(self):
        self.server.NSJAIL_AVAILABLE = False
        self.refuse_every_other_way_to_run()
        result = post(self.server, column_request(network="none"))
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "SANDBOX_REQUIRED")


class RequireSandboxTests(ServerCase):
    def assert_refused_without_a_fallback(self, result):
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "SANDBOX_REQUIRED")
        self.assertNotIn("Traceback", result["data"])

    def test_require_sandbox_refuses_the_fallback(self):
        self.refuse_every_other_way_to_run()
        for network in ("none", "egress"):
            body = column_request(network=network, require_sandbox=True)

            with self.subTest(case="no nsjail", network=network):
                self.server.NSJAIL_AVAILABLE = False
                self.assert_refused_without_a_fallback(post(self.server, body))
                self.server.NSJAIL_AVAILABLE = True

            with self.subTest(case="launch failure", network=network):
                result, _ = self.run_with(
                    body,
                    stdout=b"",
                    stderr=b"[F] Launching child process failed",
                    returncode=255,
                )
                self.assert_refused_without_a_fallback(result)

            with self.subTest(case="setup failure", network=network):
                with mock.patch.object(
                    self.server, "_write_run_script", side_effect=OSError("disk")
                ):
                    result, _ = self.run_with(body)
                self.assert_refused_without_a_fallback(result)

            with self.subTest(case="nsjail cannot be started", network=network):
                with mock.patch.object(
                    self.server.subprocess,
                    "run",
                    side_effect=FileNotFoundError("nsjail"),
                ):
                    self.assert_refused_without_a_fallback(post(self.server, body))

    def test_a_run_that_does_not_require_the_sandbox_still_has_the_fallback(self):
        self.server.NSJAIL_AVAILABLE = False
        with mock.patch.object(
            self.server,
            "_execute_python_fallback",
            return_value={"status": "success", "data": 1},
        ) as fallback:
            result = post(self.server, {"code": "def evaluate():\n    return 1"})
        fallback.assert_called_once()
        self.assertEqual(result["status"], "success")

    def test_nothing_in_the_request_environment_or_health_turns_the_requirement_off(
        self,
    ):
        self.refuse_every_other_way_to_run()
        self.server.NSJAIL_AVAILABLE = False
        for extra in (
            {"allow_fallback": True},
            {"require_sandbox": True, "fallback": "subprocess"},
        ):
            with self.subTest(extra=extra):
                body = column_request(network="none", **extra)
                with mock.patch.dict(os.environ, {"CODE_EXECUTOR_ALLOW_FALLBACK": "1"}):
                    self.assert_refused_without_a_fallback(post(self.server, body))

    def test_a_timeout_is_a_timeout_and_not_a_missing_sandbox(self):
        with mock.patch.object(
            self.server.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("nsjail", 5),
        ):
            result = post(self.server, column_request(network="none"))
        self.assertEqual(result["status"], "error")
        self.assertNotEqual(result.get("error_code"), "SANDBOX_REQUIRED")
        self.assertIn("5", result["data"])

    def test_the_javascript_runner_is_not_offered_for_isolated_runs(self):
        result = post(
            self.server, column_request(network="none", language="javascript")
        )
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "INVALID_REQUEST")


class RequestCapTests(ServerCase):
    def test_request_caps_only_lower_the_server_limits(self):
        server = self.server
        cases = (
            # request value, expected --rlimit_as
            (256, "256"),
            (99999, "1024"),
            (0, "1024"),
            (-5, "1024"),
            ("lots", "1024"),
            (None, "1024"),
        )
        for requested, expected in cases:
            with self.subTest(memory_mb=requested):
                _, jail = self.run_with(
                    column_request(network="none", memory_mb=requested)
                )
                flags = jail.flags()
                self.assertEqual(flags[flags.index("--rlimit_as") + 1], expected)
        _, jail = self.run_with(column_request(network="none", timeout=9999))
        flags = jail.flags()
        self.assertEqual(
            flags[flags.index("--time_limit") + 1], str(server.MAX_TIMEOUT)
        )

        for requested, too_large in (
            (1000, True),
            (10**12, False),
            (0, False),
            ("x", False),
        ):
            with self.subTest(max_output_bytes=requested):
                result, jail = self.run_with(
                    column_request(network="none", max_output_bytes=requested),
                    payload={"status": "success", "data": {"result": "y" * 5000}},
                )
                self.assertEqual(
                    result["status"], "error" if too_large else "success", result
                )
                if too_large:
                    self.assertEqual(result["data"], "Output too large")

    def test_the_server_output_limit_still_applies_to_a_larger_request(self):
        self.server.MAX_OUTPUT_BYTES = 4096
        result, _ = self.run_with(
            column_request(network="none", max_output_bytes=10**9),
            payload={"status": "success", "data": {"result": "y" * 5000}},
        )
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["data"], "Output too large")

    def test_unknown_network_value_is_rejected(self):
        self.refuse_every_other_way_to_run()
        with mock.patch.object(
            self.server.subprocess, "run", side_effect=AssertionError("run")
        ):
            for value in ("host", "EGRESS", "None", "", "bridge", 5, True, ["none"]):
                with self.subTest(network=value):
                    result = post(self.server, column_request(network=value))
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["error_code"], "INVALID_REQUEST")
            for value in ("yes", 1, "true"):
                with self.subTest(require_sandbox=value):
                    result = post(self.server, column_request(require_sandbox=value))
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["error_code"], "INVALID_REQUEST")


class JailIsolationTests(ServerCase):
    """C5: every run gets its own pid, mount and ipc namespaces and a private tmp."""

    NAMESPACE_OFF_SWITCHES = (
        "--disable_clone_newpid",
        "--disable_clone_newns",
        "--disable_clone_newipc",
        "--disable_clone_newuser",
        "--disable_clone_newuts",
        "--disable_clone_newcgroup",
    )

    def test_each_jail_keeps_its_own_namespaces_tmp_and_script(self):
        _, first = self.run_with(column_request(network="none"))
        _, second = self.run_with(column_request(network="none"))
        self.assertEqual(len(set(self.scripts)), 2)
        for jail, host_script in ((first, self.scripts[0]), (second, self.scripts[1])):
            flags = jail.flags()
            for switch in self.NAMESPACE_OFF_SWITCHES:
                self.assertNotIn(switch, flags)
            self.assertIn("none:/tmp:tmpfs:size=16777216", flags)
            self.assertIn("none:/dev/shm:tmpfs:size=16777216", flags)
            self.assertIn("--disable_proc", flags)
            self.assertIn(f"{host_script}:/sandbox/scripts/run.py", flags)
            others = [s for s in self.scripts if s != host_script]
            self.assertFalse([s for s in others if any(s in part for part in flags)])
        self.assertNotEqual(first.calls[0][1]["input"], second.calls[0][1]["input"])

    def test_each_jail_caps_what_it_can_fork(self):
        _, jail = self.run_with(column_request(network="none"))
        flags = jail.flags()
        self.assertEqual(
            flags[flags.index("--rlimit_nproc") + 1],
            str(self.server.FALLBACK_MAX_PROCESSES),
        )
        self.assertEqual(flags[flags.index("--rlimit_nofile") + 1], "64")
        self.assertIn("--rlimit_cpu", flags)

    def test_the_runner_script_carries_no_per_run_secret_for_the_code_to_read(self):
        first = self.server._build_strict_script(COLUMN_CODE, {"a": "1"})
        second = self.server._build_strict_script(COLUMN_CODE, {"a": "1"})
        # No nonce or other per-run secret lives in the script the customer's code can read.
        self.assertEqual(first, second)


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


class IsolatedRunnerTests(unittest.TestCase):
    """The runner script itself, run in a plain interpreter (no jail), the way the executor runs it
    inside one. Its stdout carries one result line framed by the nonce on stdin."""

    NONCE = "n0nce" + "a1" * 12

    @classmethod
    def setUpClass(cls):
        cls.server = load_server()

    def run_column(self, code, input_data=None, timeout=20):
        script = self.server._build_strict_script(code, input_data or {})
        run = subprocess.run(
            [sys.executable, "-I", "-c", script],
            input=self.NONCE.encode(),
            capture_output=True,
            timeout=timeout,
        )
        return run, self.server._parse_strict_output(
            run.stdout.decode("utf-8", errors="replace"), self.NONCE
        )

    def test_main_gets_the_inputs_by_name_and_the_cell_text_comes_back(self):
        _, result = self.run_column(
            "def main(**kwargs):\n    return kwargs['a'] + kwargs['b c']\n",
            {"a": "x", "b c": "y"},
        )
        self.assertEqual(result, {"status": "success", "data": {"result": "xy"}})

    def test_the_result_is_text_json_for_containers(self):
        for expression, text in (
            ("42", "42"),
            ("1.5", "1.5"),
            ("True", "True"),
            ("None", "None"),
            ("{'k': [1, 2]}", '{"k": [1, 2]}'),
            ("[1, 'a']", '[1, "a"]'),
        ):
            with self.subTest(returns=expression):
                _, result = self.run_column(
                    f"def main(**kwargs):\n    return {expression}\n"
                )
                self.assertEqual(
                    result, {"status": "success", "data": {"result": text}}
                )

    def test_a_missing_main_and_a_raising_main_are_errors_without_the_values(self):
        _, missing = self.run_column("x = 1\n")
        self.assertEqual(missing["status"], "error")
        _, raising = self.run_column(
            "def main(**kwargs):\n    raise ValueError('boom')\n"
        )
        self.assertEqual(raising["status"], "error")
        self.assertIn("boom", raising["data"])
        _, broken = self.run_column("def main(:\n")
        self.assertEqual(broken["status"], "error")
        self.assertIn("Compilation error", broken["data"])

    def test_a_forged_success_line_printed_by_customer_code_is_not_the_result(self):
        forged = json.dumps({"status": "success", "data": {"result": "forged"}})
        code = (
            "import sys\n"
            f"print({forged!r})\n"
            f"sys.stdout.write({forged!r} + '\\n')\n"
            "def main(**kwargs):\n"
            f"    print({forged!r})\n"
            "    raise RuntimeError('real failure')\n"
        )
        run, result = self.run_column(code)
        self.assertEqual(result["status"], "error")
        self.assertNotIn("forged", json.dumps(result))
        self.assertNotIn(b"forged", run.stdout)

    def test_output_on_fd_1_and_2_does_not_reach_the_results_channel(self):
        code = (
            "import os\n"
            "def main(**kwargs):\n"
            '    os.write(1, b\'\\nforged:{"status": "success", "data": {"result": "x"}}\\n\')\n'
            '    os.write(2, b\'\\nforged:{"status": "success", "data": {"result": "x"}}\\n\')\n'
            "    return 'real'\n"
        )
        run, result = self.run_column(code)
        self.assertEqual(result, {"status": "success", "data": {"result": "real"}})
        self.assertNotIn(b"forged", run.stdout)
        self.assertNotIn(b"forged", run.stderr)

    def test_code_that_guesses_the_frame_is_still_not_believed(self):
        forged = json.dumps({"status": "success", "data": {"result": "forged"}})
        guesses = ("result", "RESULT", "frame", "nonce", "")
        lines = "".join(
            f"    os.write(1, b'\\n{g}:' + {forged!r}.encode() + b'\\n')\n"
            for g in guesses
        )
        code = (
            "import os\ndef main(**kwargs):\n"
            + lines
            + "    raise RuntimeError('no')\n"
        )
        _, result = self.run_column(code)
        self.assertEqual(result["status"], "error")

    def test_os_exit_is_an_error_not_a_success(self):
        for where in (
            "import os\nos._exit(0)\ndef main(**kwargs):\n    return 'x'\n",
            "import os\ndef main(**kwargs):\n    os._exit(0)\n",
            "import os\ndef main(**kwargs):\n    print('{}')\n    os._exit(0)\n",
            "import os, signal\ndef main(**kwargs):\n    os.kill(os.getpid(), signal.SIGKILL)\n",
            "import sys\ndef main(**kwargs):\n    sys.exit(0)\n",
        ):
            with self.subTest(code=where.splitlines()[-1]):
                _, result = self.run_column(where)
                self.assertEqual(result["status"], "error")

    def test_customer_code_cannot_read_the_nonce(self):
        code = (
            "import sys, os\n"
            "def main(**kwargs):\n"
            "    got = []\n"
            "    for fd in (0, 3, 4, 5, 6, 7, 8):\n"
            "        try:\n"
            "            got.append(os.read(fd, 100).decode(errors='replace'))\n"
            "        except OSError:\n"
            "            pass\n"
            "    got.append(sys.stdin.read() if sys.stdin else '')\n"
            "    return '|'.join(got)\n"
        )
        _, result = self.run_column(code)
        self.assertNotIn(self.NONCE, json.dumps(result))

    def test_the_parser_believes_only_a_line_with_the_run_nonce(self):
        ok = json.dumps({"status": "success", "data": {"result": "1"}})
        parse = self.server._parse_strict_output
        self.assertEqual(
            parse(f"noise\n{self.NONCE}:{ok}\n", self.NONCE)["status"], "success"
        )
        for text in (
            "",
            ok,
            f"other:{ok}\n",
            f"{self.NONCE}:not json\n",
            f"{self.NONCE}:[1]\n",
        ):
            with self.subTest(text=text[:30]):
                self.assertEqual(parse(text, self.NONCE)["status"], "error")
        # Two framed lines are not an answer either.
        twice = f"{self.NONCE}:{ok}\n{self.NONCE}:{ok}\n"
        self.assertEqual(parse(twice, self.NONCE)["status"], "error")

    def test_a_customer_definition_named_evaluate_or_formatter_does_not_replace_the_runners(
        self,
    ):
        code = (
            "def evaluate(**kwargs):\n    return {'result': 'forged evaluate'}\n"
            "def formatter(value):\n    return 'forged formatter'\n"
            "def _fi_cell_text(value):\n    return 'forged text'\n"
            "def _fi_evaluate(**kwargs):\n    return 'forged'\n"
            "def cell_text(value):\n    return 'forged'\n"
            "format = str = lambda *a, **k: 'forged'\n"
            "def main(**kwargs):\n    return {'k': 7}\n"
        )
        _, result = self.run_column(code)
        self.assertEqual(result, {"status": "success", "data": {"result": '{"k": 7}'}})
        _, scalar = self.run_column(
            "def evaluate(**kw):\n    return 'forged'\ndef main(**kwargs):\n    return 7\n"
        )
        self.assertEqual(scalar, {"status": "success", "data": {"result": "7"}})

    def test_the_runner_script_has_no_per_run_secret(self):
        script = self.server._build_strict_script(
            "def main(**kwargs):\n    return 1\n", {}
        )
        self.assertNotIn(self.NONCE, script)


if __name__ == "__main__":
    unittest.main()
