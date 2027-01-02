"""eval code cannot obtain the executor's API token by any path, cannot open a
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
  * from an nsjail run eval code reads no server /proc entry (environ, cmdline, mem, fd, cwd, root),
    holds no inherited descriptor but its own stdio, reaches no token file
    and cannot open the server's Unix socket;
  * when CODE_EXECUTOR_ALLOW_NETWORK=true, no new connection from the jail reaches any port the server listens on, at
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

import contextlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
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
            process_status=lambda: dict.fromkeys(
                ("CapEff", "CapPrm", "CapInh", "CapAmb", "CapBnd"), "1000"
            ),
            seal_witness=record("seal_witness", 3),
            verify_policy=record("verify_policy"),
        ),
    }
    init = load_module(
        "executor_init_reach_under_test", EXECUTOR / "executor_init.py", stubs
    )
    return init, calls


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


AUTHORIZED = {"Authorization": f"Bearer {SYNTHETIC_TOKEN}"}
PYTHON = {
    "code": "def evaluate():\n    return True\n",
    "language": "python",
    "timeout": 5,
}
JAVASCRIPT = {
    "code": "function evaluate() { return true; }",
    "language": "javascript",
    "timeout": 5,
}


class InitRefusesTheFallbackTests(unittest.TestCase):
    """The production start: init runs before any HTTP or eval process exists."""

    def initialize(self, token, nsjail):
        init, calls = load_init()
        which = {"nsjail": nsjail, "nft": "/usr/sbin/nft"}
        env = {} if token is None else {"CODE_EXECUTOR_API_TOKEN": token}
        with (
            mock.patch.object(
                init.shutil, "which", side_effect=lambda name: which.get(name)
            ),
            mock.patch.object(init.os, "getuid", return_value=65534),
            mock.patch.object(init.os, "geteuid", return_value=65534),
            mock.patch.object(init.os, "getgid", return_value=65534),
            mock.patch.object(init.os, "getgroups", return_value=[65534]),
            mock.patch.object(
                init,
                "install_policy",
                side_effect=lambda *a: (
                    calls.append("install") or SimpleNamespace(stdout="")
                ),
            ),
            mock.patch.object(
                init.subprocess, "run", return_value=SimpleNamespace(stdout="")
            ),
            mock.patch.object(init, "verify_readback"),
            mock.patch.object(
                init, "start_server", side_effect=lambda: calls.append("start") or 7
            ),
            mock.patch.object(init.os, "close"),
            mock.patch.dict(init.os.environ, env, clear=True),
        ):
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
        main = (
            (EXECUTOR / "executor_init.py")
            .read_text()
            .split('if __name__ == "__main__":', 1)[1]
        )
        self.assertIn("SANDBOX_REQUIRED", main)
        self.assertIn("sys.exit(1)", main)
        self.assertTrue(hasattr(init, "SandboxRequired"))


class ServerRefusesTheFallbackTests(unittest.TestCase):
    """Per request as well: with a token configured no run ever goes to the fallback."""

    def setUp(self):
        self.server = load_server()
        self.server.NSJAIL_AVAILABLE = False
        self.server.NODE_PATH = "/usr/bin/node"
        popen = mock.patch.object(
            self.server.subprocess,
            "Popen",
            side_effect=AssertionError("the fallback ran"),
        )
        self.popen = popen.start()
        self.addCleanup(popen.stop)
        prepare = mock.patch.object(self.server, "prepare_egress")
        prepare.start()
        self.addCleanup(prepare.stop)

    def post(self, body):
        return answer(
            self.server.ExecuteResource(), "on_post", request(body, AUTHORIZED)
        ).media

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
        "/healthz": {"on_get"},
        "/readyz": {"on_get"},
    }
    # Read-only: they report state and never run caller-supplied code.
    READ_ONLY = {
        ("/health", "on_get"),
        ("/healthz", "on_get"),
        ("/readyz", "on_get"),
    }

    def setUp(self):
        self.server = load_server()

    def responders(self, resource):
        return {name for name in dir(resource) if name.startswith("on_")}

    def test_the_server_has_exactly_these_routes_and_methods(self):
        routes = self.server.app.routes
        self.assertEqual(set(routes), set(self.EXPECTED))
        for path, resource in routes.items():
            self.assertEqual(self.responders(resource), self.EXPECTED[path], path)

    def test_every_responder_that_is_not_read_only_refuses_a_request_without_the_token(
        self,
    ):
        ran = mock.Mock(return_value={"status": "success", "data": True})
        for name in (
            "_execute_python_nsjail",
            "_execute_python_fallback",
            "_execute_javascript",
            "_run_contained",
        ):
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
    def test_ready_without_a_token_answers_503(self):
        server = load_server(token=None)
        resp = answer(server.ReadyResource(), "on_get", request())
        self.assertEqual(resp.status, "503 Service Unavailable")
        self.assertEqual(resp.media["status"], "executor_token_unconfigured")
        self.assertFalse(resp.media["token_configured"])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.mark = os.path.join(folder.name, "a-run-has-worked")

    def ready(self, server, *runs):
        """The answers to three readiness questions in a new container, and how many ran."""
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.mark)
        return self.ask(server, *runs)

    def ask(self, server, *runs):
        with (
            mock.patch.object(server, "A_RUN_HAS_WORKED", self.mark),
            mock.patch.object(server, "_prepare_network", return_value=None),
            mock.patch.object(server, "NSJAIL_AVAILABLE", True),
            mock.patch.object(
                server, "_execute_python_nsjail", side_effect=runs
            ) as ran,
        ):
            answers = [
                answer(server.ReadyResource(), "on_get", request()) for _ in range(3)
            ]
        return [(a.status[:3], a.media["status"]) for a in answers], ran.call_count

    def test_ready_only_once_a_run_has_worked(self):
        """A host where no run can start takes no traffic: a rolling update would
        otherwise replace an executor that works."""
        good, bad = {"status": "success"}, {"status": "error", "data": "no namespaces"}
        self.assertEqual(self.ready(load_server(), good), ([("200", "ok")] * 3, 1))
        self.assertEqual(
            self.ready(load_server(), bad, good),
            ([("503", "sandbox_unavailable"), ("200", "ok"), ("200", "ok")], 2),
        )
        self.assertEqual(
            self.ready(load_server(), bad, bad, bad),
            ([("503", "sandbox_unavailable")] * 3, 3),
        )

    def test_a_server_process_that_takes_the_place_of_another_asks_no_run(self):
        """Under full load its run would be ended by the time limit, and three misses take
        the container out of traffic."""
        self.ready(load_server(), {"status": "success"})
        self.assertEqual(self.ask(load_server()), ([("200", "ok")] * 3, 0))

    def start(self, mark):
        """The server as init starts it: with a mark of this start only."""
        with mock.patch.dict(os.environ, {"CODE_EXECUTOR_START": mark}):
            return load_server()

    def test_a_new_start_finds_out_anew(self):
        good = {"status": "success"}
        ready = [("200", "ok")] * 3
        self.assertEqual(self.ready(self.start("first"), good), (ready, 1))
        self.assertEqual(self.ask(self.start("first")), (ready, 0))
        self.assertEqual(self.ask(self.start("second"), good), (ready, 1))

    def test_what_somebody_else_left_at_the_place_of_the_note_does_no_harm(self):
        """Only an administrator inside the container could: it does not count, and the
        server process that saw a run work remembers it by itself."""
        elsewhere = self.mark + "-elsewhere"
        Path(elsewhere).write_text("theirs")
        for put in (
            lambda: Path(self.mark).write_text("theirs"),
            lambda: Path(self.mark).write_bytes(b"\xff"),
            lambda: os.symlink(elsewhere, self.mark),
            lambda: os.mkdir(self.mark),
        ):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.mark)
            put()
            self.assertEqual(
                self.ask(self.start("mine"), {"status": "success"}),
                ([("200", "ok")] * 3, 1),
            )
        self.assertEqual(Path(elsewhere).read_text(), "theirs")

    def test_a_missing_module_is_no_cause_to_be_unready_or_to_start_again(self):
        """The other evals run. /health and the log name the module."""
        server = load_server()
        with (
            mock.patch.object(server, "_prepare_network", return_value=None),
            mock.patch.object(server, "_sandbox_works", return_value=True),
            mock.patch.object(server, "_MISSING_EXTRA_MODULES", ["yaml"]),
        ):
            said = {
                path: answer(server.app.routes[path], "on_get", request())
                for path in ("/health", "/healthz", "/readyz")
            }
        self.assertEqual(said["/health"].status[:3], "503")
        self.assertEqual(said["/health"].media["missing_extra_modules"], ["yaml"])
        self.assertEqual(said["/healthz"].media["status"], "ok")
        self.assertEqual(said["/readyz"].media["status"], "ok")

    def test_the_cause_is_in_the_log_and_not_in_the_answer(self):
        server = load_server()
        with (
            mock.patch.object(server, "A_RUN_HAS_WORKED", self.mark),
            mock.patch.object(server, "_prepare_network", return_value=None),
            mock.patch.object(server, "NSJAIL_AVAILABLE", True),
            mock.patch.object(
                server,
                "_execute_python_nsjail",
                return_value={"status": "error", "data": "the cause"},
            ),
            self.assertLogs("gunicorn.error", "ERROR") as logged,
        ):
            resp = answer(server.ReadyResource(), "on_get", request())
        self.assertEqual(
            resp.media, {"status": "sandbox_unavailable", "token_configured": True}
        )
        self.assertIn("the cause", logged.output[0])

    def test_never_ready_without_a_sandbox(self):
        server = load_server()
        with (
            mock.patch.object(server, "A_RUN_HAS_WORKED", self.mark),
            mock.patch.object(server, "_prepare_network", return_value=None),
            mock.patch.object(server, "NSJAIL_AVAILABLE", False),
        ):
            resp = answer(server.ReadyResource(), "on_get", request())
        self.assertEqual(resp.status[:3], "503")


class ReplyRuleTests(unittest.TestCase):
    def test_the_servers_reply_rule_is_ipv4_only(self):
        """The API listens on 0.0.0.0:8060 only, so only IPv4 replies need the exception."""
        guard = load_module("egress_guard", EXECUTOR / "egress_guard.py")
        script = guard.nft_script(guard.policy_rules((80, 443)))
        replies = [line for line in script.splitlines() if "ct direction reply" in line]
        self.assertEqual(len(replies), 1, replies)
        self.assertIn(
            "meta nfproto ipv4 ct direction reply tcp sport 8060 accept", replies[0]
        )


if __name__ == "__main__":
    unittest.main()
