"""Stdlib unit tests for e2e_warm_exec_daemon.py and e2e_warm_exec.py."""

from __future__ import annotations

import concurrent.futures
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import e2e_warm_exec_daemon as daemon  # noqa: E402


def _call_unix(socket_path: str, payload: dict, timeout_s: float = 10.0) -> dict:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        sock.connect(socket_path)
        daemon.send_frame(sock, payload)
        return daemon.recv_frame(sock, max_bytes=daemon.MAX_OUTPUT_BYTES * 2 + 65536)
    finally:
        sock.close()


class WarmExecDaemonTest(unittest.TestCase):
    def setUp(self):
        # Use /tmp directly so UNIX socket path stays well below macOS 104-byte limit.
        self.tmpdir = tempfile.mkdtemp(dir="/tmp", prefix="we_")
        self.sock_path = os.path.join(self.tmpdir, "w.sock")
        env = os.environ.copy()
        env["E2E_WARM_EXEC_REQUIRE_SINGLE_THREAD"] = "1"
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(BACKEND_DIR / "e2e_warm_exec_daemon.py"),
                "--socket",
                self.sock_path,
                "--no-django",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if os.path.exists(self.sock_path):
                try:
                    resp = _call_unix(self.sock_path, {"ping": True}, timeout_s=1.0)
                    if resp.get("ok"):
                        break
                except OSError:
                    pass
            if self.proc.poll() is not None:
                out, err = self.proc.communicate()
                self.fail(
                    f"daemon exited early rc={self.proc.returncode}: stdout={out!r} stderr={err!r}"
                )
            time.sleep(0.05)
        else:
            self.fail(f"daemon socket {self.sock_path} never became ready")

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5.0)
        for pipe in (self.proc.stdout, self.proc.stderr):
            if pipe is not None:
                pipe.close()
        for name in os.listdir(self.tmpdir):
            try:
                os.unlink(os.path.join(self.tmpdir, name))
            except OSError:
                pass
        try:
            os.rmdir(self.tmpdir)
        except OSError:
            pass

    def test_fork_isolates_env_argv_cwd_and_globals(self):
        r1 = _call_unix(
            self.sock_path,
            {
                "code": (
                    "import json, os, sys\n"
                    "os.environ['LEAK_TEST'] = 'from_child_1'\n"
                    "print(json.dumps({'name': __name__, 'file': __file__, 'argv': sys.argv, "
                    "'env': os.environ.get('SEED_KEY'), 'cwd': os.getcwd()}))\n"
                ),
                "filename": "/tmp/seed_one.py",
                "argv": ["--flag", "42"],
                "env": {"SEED_KEY": "alpha"},
                "cwd": self.tmpdir,
            },
        )
        self.assertEqual(r1["exit_code"], 0, r1["stderr"])
        self.assertFalse(r1["timed_out"])
        parsed1 = json.loads(r1["stdout"].strip())
        self.assertEqual(parsed1["name"], "__main__")
        self.assertEqual(parsed1["file"], "/tmp/seed_one.py")
        self.assertEqual(parsed1["argv"], ["/tmp/seed_one.py", "--flag", "42"])
        self.assertEqual(parsed1["env"], "alpha")
        self.assertEqual(
            os.path.realpath(parsed1["cwd"]), os.path.realpath(self.tmpdir)
        )

        # Child 2 must see neither child 1's env mutation nor its SEED_KEY.
        r2 = _call_unix(
            self.sock_path,
            {
                "code": (
                    "import json, os, sys\n"
                    "print(json.dumps({'leak': os.environ.get('LEAK_TEST'), "
                    "'seed': os.environ.get('SEED_KEY'), 'argv': sys.argv}))\n"
                ),
                "filename": "/tmp/seed_two.py",
            },
        )
        self.assertEqual(r2["exit_code"], 0, r2["stderr"])
        parsed2 = json.loads(r2["stdout"].strip())
        self.assertIsNone(parsed2["leak"])
        self.assertIsNone(parsed2["seed"])
        self.assertEqual(parsed2["argv"], ["/tmp/seed_two.py"])

    def test_exit_codes_stderr_os_exit_and_large_stdin(self):
        # Non-zero integer SystemExit
        r_int = _call_unix(self.sock_path, {"code": "import sys; sys.exit(7)"})
        self.assertEqual(r_int["exit_code"], 7)

        # String SystemExit writes message to stderr and exits 1 (matches python CLI)
        r_str = _call_unix(self.sock_path, {"code": "raise SystemExit('seed refused')"})
        self.assertEqual(r_str["exit_code"], 1)
        self.assertIn("seed refused", r_str["stderr"])

        # Unhandled exception writes traceback to stderr and exits 1
        r_exc = _call_unix(self.sock_path, {"code": "raise ValueError('bad input')"})
        self.assertEqual(r_exc["exit_code"], 1)
        self.assertIn("ValueError: bad input", r_exc["stderr"])

        # Direct os._exit(0) after flushing stdout (used by environment-seed.ts & evidence_epoch_seed.py)
        r_raw = _call_unix(
            self.sock_path,
            {
                "code": "import os, sys; print('ok-raw'); sys.stdout.flush(); os._exit(0)"
            },
        )
        self.assertEqual(r_raw["exit_code"], 0)
        self.assertEqual(r_raw["stdout"].strip(), "ok-raw")

        # Large (>128 KiB) stdin must stream without pipe deadlock
        big = "x" * (160 * 1024)
        r_stdin = _call_unix(
            self.sock_path,
            {
                "code": "import sys; data = sys.stdin.read(); print(len(data))",
                "stdin": big,
            },
        )
        self.assertEqual(r_stdin["exit_code"], 0, r_stdin["stderr"])
        self.assertEqual(int(r_stdin["stdout"].strip()), len(big))

    def test_timeout_kills_child_process_group_and_reaps(self):
        pid_file = os.path.join(self.tmpdir, "grandchild.pid")
        r = _call_unix(
            self.sock_path,
            {
                "code": (
                    "import subprocess, sys, time\n"
                    f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                    f"open({pid_file!r}, 'w').write(str(p.pid))\n"
                    "time.sleep(30)\n"
                ),
                "timeout_s": 0.4,
            },
            timeout_s=5.0,
        )
        self.assertTrue(r["timed_out"])
        self.assertEqual(r["exit_code"], 124)

        # Grandchild in the same session/process group must be dead.
        if os.path.exists(pid_file):
            grandchild_pid = int(Path(pid_file).read_text().strip())
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(grandchild_pid, 0)

        # Daemon remains alive and serves the next request cleanly.
        r_after = _call_unix(self.sock_path, {"code": "print('still-alive')"})
        self.assertEqual(r_after["exit_code"], 0)
        self.assertEqual(r_after["stdout"].strip(), "still-alive")

    def test_concurrent_requests_and_zero_zombies(self):
        def worker(idx: int) -> dict:
            return _call_unix(
                self.sock_path,
                {
                    "code": "import os; print(os.environ['IDX'])",
                    "env": {"IDX": str(idx)},
                },
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, range(8)))

        for idx, res in enumerate(results):
            self.assertEqual(res["exit_code"], 0, res["stderr"])
            self.assertEqual(res["stdout"].strip(), str(idx))

        # Verify no zombie children exist under the daemon PID.
        ps = subprocess.run(
            ["ps", "-eo", "ppid,stat"],
            capture_output=True,
            text=True,
            check=True,
        )
        zombies = [
            line
            for line in ps.stdout.splitlines()
            if line.strip().startswith(f"{self.proc.pid} ") and "Z" in line.split()[1]
        ]
        self.assertEqual(zombies, [], f"unexpected zombie children: {zombies}")

    def test_second_daemon_exits_cleanly_when_lock_held(self):
        second = subprocess.run(
            [
                sys.executable,
                str(BACKEND_DIR / "e2e_warm_exec_daemon.py"),
                "--socket",
                self.sock_path,
                "--no-django",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        # Original daemon still answers on the socket.
        ping = _call_unix(self.sock_path, {"ping": True})
        self.assertTrue(ping["ok"])
        self.assertEqual(ping["pid"], self.proc.pid)

    def test_slow_and_fast_children_run_concurrently_without_hol_blocking(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            slow_fut = pool.submit(
                lambda: (
                    _call_unix(
                        self.sock_path,
                        {
                            "code": "import time; time.sleep(1.2); print('slow')",
                            "timeout_s": 5.0,
                        },
                        timeout_s=10.0,
                    ),
                    time.monotonic(),
                )
            )
            time.sleep(0.15)
            fast_start = time.monotonic()
            fast_fut = pool.submit(
                lambda: (
                    _call_unix(
                        self.sock_path,
                        {"code": "print('fast')", "timeout_s": 5.0},
                        timeout_s=5.0,
                    ),
                    time.monotonic(),
                )
            )
            ping_fut = pool.submit(_call_unix, self.sock_path, {"ping": True}, 2.0)

            fast_res, fast_done = fast_fut.result(timeout=5.0)
            ping_res = ping_fut.result(timeout=2.0)
            slow_res, slow_done = slow_fut.result(timeout=10.0)

        self.assertEqual(fast_res["exit_code"], 0, fast_res["stderr"])
        self.assertEqual(fast_res["stdout"].strip(), "fast")
        self.assertTrue(ping_res["ok"])
        self.assertEqual(slow_res["exit_code"], 0, slow_res["stderr"])
        self.assertEqual(slow_res["stdout"].strip(), "slow")
        self.assertLess(
            fast_done,
            slow_done - 0.4,
            f"fast child was head-of-line blocked by slow child (fast={fast_done:.3f}, slow={slow_done:.3f})",
        )
        self.assertLess(fast_done - fast_start, 0.6)

    def test_kill_child_falls_back_to_pid_when_killpg_raises_esrch(self):
        with (
            mock.patch.object(os, "killpg", side_effect=ProcessLookupError) as killpg_m,
            mock.patch.object(os, "kill") as kill_m,
        ):
            daemon._kill_child(12345)
        killpg_m.assert_called_once_with(12345, signal.SIGKILL)
        kill_m.assert_called_once_with(12345, signal.SIGKILL)

    def test_bootstrap_pins_blas_and_omp_threads_before_django_setup(self):
        seen_env: dict[str, str | None] = {}
        fake_django = types.ModuleType("django")

        def _fake_setup() -> None:
            for var in (
                "OMP_NUM_THREADS",
                "OPENBLAS_NUM_THREADS",
                "MKL_NUM_THREADS",
                "NUMEXPR_NUM_THREADS",
                "E2E_DISABLE_DB_POOL",
            ):
                seen_env[var] = os.environ.get(var)

        fake_django.setup = _fake_setup
        fake_db = types.ModuleType("django.db")
        fake_db.connections = types.SimpleNamespace(close_all=lambda: None)

        env_patch = {
            "OMP_NUM_THREADS": "2",
            "OPENBLAS_NUM_THREADS": "",
        }
        orig_ready = daemon._DJANGO_READY
        try:
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch.dict(
                    sys.modules, {"django": fake_django, "django.db": fake_db}
                ),
            ):
                os.environ.pop("OPENBLAS_NUM_THREADS", None)
                os.environ.pop("MKL_NUM_THREADS", None)
                os.environ.pop("NUMEXPR_NUM_THREADS", None)
                daemon._bootstrap_django()
        finally:
            daemon._DJANGO_READY = orig_ready

        # setdefault preserves explicit caller value and pins unset ones to "1".
        self.assertEqual(seen_env["OMP_NUM_THREADS"], "2")
        self.assertEqual(seen_env["OPENBLAS_NUM_THREADS"], "1")
        self.assertEqual(seen_env["MKL_NUM_THREADS"], "1")
        self.assertEqual(seen_env["NUMEXPR_NUM_THREADS"], "1")
        self.assertEqual(seen_env["E2E_DISABLE_DB_POOL"], "1")


class WarmExecViewAndWiringTest(unittest.TestCase):
    def _import_view_with_fake_django(self, root_urlconf: str):
        fake_settings = types.SimpleNamespace(ROOT_URLCONF=root_urlconf)

        class FakeJsonResponse:
            def __init__(self, data, status=200):
                self.data = data
                self.status_code = status

        class FakeView:
            pass

        django_mod = types.ModuleType("django")
        conf_mod = types.ModuleType("django.conf")
        conf_mod.settings = fake_settings
        http_mod = types.ModuleType("django.http")
        http_mod.JsonResponse = FakeJsonResponse
        utils_mod = types.ModuleType("django.utils")
        decorators_mod = types.ModuleType("django.utils.decorators")
        decorators_mod.method_decorator = lambda *_a, **_kw: lambda cls: cls
        views_mod = types.ModuleType("django.views")
        views_mod.View = FakeView
        vdec_mod = types.ModuleType("django.views.decorators")
        csrf_mod = types.ModuleType("django.views.decorators.csrf")
        csrf_mod.csrf_exempt = lambda fn: fn

        fakes = {
            "django": django_mod,
            "django.conf": conf_mod,
            "django.http": http_mod,
            "django.utils": utils_mod,
            "django.utils.decorators": decorators_mod,
            "django.views": views_mod,
            "django.views.decorators": vdec_mod,
            "django.views.decorators.csrf": csrf_mod,
        }
        sys.modules.pop("e2e_warm_exec", None)
        with mock.patch.dict(sys.modules, fakes):
            import e2e_warm_exec as mod

            return mod

    def test_view_rejects_non_e2e_urlconf_and_invalid_bodies(self):
        mod = self._import_view_with_fake_django("tfc.urls")
        view = mod.E2EWarmExecView()
        resp = view.post(types.SimpleNamespace(body=b'{"code": "print(1)"}'))
        self.assertEqual(resp.status_code, 404)

        mod_e2e = self._import_view_with_fake_django("tfc.urls_e2e")
        view_e2e = mod_e2e.E2EWarmExecView()
        for bad in (
            b"{not json",
            b"[]",
            b"{}",
            b'{"code": ""}',
            b'{"code": "x", "timeout_s": true}',
            b'{"code": "x", "timeout_s": NaN}',
            b'{"code": "x", "timeout_s": Infinity}',
            b'{"code": "x", "timeout_s": -Infinity}',
            b'{"code": "x", "timeout_s": 0}',
            b'{"code": "x", "timeout_s": -5}',
        ):
            r = view_e2e.post(types.SimpleNamespace(body=bad))
            self.assertEqual(r.status_code, 400, bad)

        with mock.patch.object(
            mod_e2e,
            "call_daemon",
            return_value={
                "exit_code": 0,
                "stdout": "ok\n",
                "stderr": "",
                "timed_out": False,
            },
        ):
            ok = view_e2e.post(types.SimpleNamespace(body=b'{"code": "print(1)"}'))
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.data["stdout"], "ok\n")

        with mock.patch.object(
            mod_e2e, "call_daemon", side_effect=RuntimeError("boom")
        ):
            unavail = view_e2e.post(types.SimpleNamespace(body=b'{"code": "print(1)"}'))
        self.assertEqual(unavail.status_code, 503)

    def test_reap_spawned_daemons_clears_finished_processes(self):
        mod = self._import_view_with_fake_django("tfc.urls_e2e")
        exited = mock.Mock()
        exited.poll.return_value = 0
        running = mock.Mock()
        running.poll.return_value = None
        mod._SPAWNED_DAEMONS[:] = [exited, running]
        try:
            mod._reap_spawned_daemons()
            self.assertEqual(mod._SPAWNED_DAEMONS, [running])
            exited.poll.assert_called_once()
            running.poll.assert_called_once()
        finally:
            mod._SPAWNED_DAEMONS.clear()

    def test_dockerfile_urls_and_settings_pool_wiring(self):
        dockerfile = (BACKEND_DIR / "Dockerfile").read_text()
        self.assertIn(
            "COPY e2e/stack/backend/e2e_warm_exec_daemon.py /app/backend/tfc/views/e2e_warm_exec_daemon.py",
            dockerfile,
        )
        self.assertIn(
            "COPY e2e/stack/backend/e2e_warm_exec.py /app/backend/tfc/views/e2e_warm_exec.py",
            dockerfile,
        )

        standalone_compose = (
            BACKEND_DIR.parent / "docker-compose.standalone-e2e.yml"
        ).read_text()
        self.assertIn(
            "./e2e/stack/backend/e2e_warm_exec_daemon.py:/app/backend/tfc/views/e2e_warm_exec_daemon.py:ro",
            standalone_compose,
        )
        self.assertIn(
            "./e2e/stack/backend/e2e_warm_exec.py:/app/backend/tfc/views/e2e_warm_exec.py:ro",
            standalone_compose,
        )

        urls = (BACKEND_DIR / "urls_e2e.py").read_text()
        self.assertIn('find_spec("tfc.views.e2e_warm_exec")', urls)
        self.assertIn('path("e2e/warm-exec/", E2EWarmExecView.as_view())', urls)

        settings_src = (BACKEND_DIR / "settings_e2e.py").read_text()
        self.assertIn('os.environ.get("E2E_DISABLE_DB_POOL") != "1"', settings_src)
        self.assertIn('"CONN_MAX_AGE": 0', settings_src)
        self.assertIn('"min_size": 2', settings_src)
        self.assertIn('"max_size": 16', settings_src)
        self.assertIn('"timeout": 15', settings_src)


if __name__ == "__main__":
    unittest.main()
