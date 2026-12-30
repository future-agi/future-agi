"""The code executor image, run hardened, answers Python and JavaScript evals from nsjail.

futureagi/code-executor:v1.59.1 answered every eval with "Launching child process
failed" under the hardened service definition. Its jails passed
``-T /tmp:size=16777216``, and nsjail 3.4's -T takes a mount point only, so it
tried to create "/tmp:size=16777216" on the read-only root. They also mounted a
fresh procfs, which the kernel refuses over Docker's masked /proc paths.

This builds the image from this checkout (Dockerfile.base, then Dockerfile)
with the default docker build driver. The build may fetch the digest-pinned
Python base that Dockerfile.base names; the test never runs docker pull or push
and tags only local fa-local-test/ names. It runs the image the way the chart's
securityContext does:

* read-only root, uid/gid 65534, every capability dropped but NET_ADMIN (the
  init launcher's only file capability), the repo's seccomp profile
  deploy/seccomp/fa-code-executor.json, Docker's default masked /proc paths
  (not privileged), tmpfs /tmp and /sandbox/scripts, and an API token;
* the fa-code-executor AppArmor profile when the host has it loaded, or the
  already-loaded profile FA_EXECUTOR_HARDENED_APPARMOR names (for example
  fa-code-executor-relaxed, or a host profile with the same two rules,
  flags=(unconfined) and userns). Loaded profiles are read from
  /sys/kernel/security/apparmor/policy/profiles; nothing is loaded or changed.

Then one Python and one JavaScript eval go through POST /execute. Each must
answer its expected value, from inside a jail: the Python eval reads its own
hostname (nsjail's UTS namespace names it NSJAIL) and whether /proc/self exists
(each run gets an empty /proc); the JavaScript eval runs without ``require``
(which is undefined inside ``new Function``) and checks ``process.pid === 1``
(nsjail's PID namespace) and ``process.cwd() === "/tmp"``. With a token set the
server never uses the fallback.

Opt-in (builds an image, needs Docker); .github/workflows/code-executor-image-ci.yml
runs it on the image it has built:

    FA_EXECUTOR_HARDENED_IMAGE_TEST=1 python -m unittest deploy/tests/test_code_executor_hardened_image.py -v

FA_EXECUTOR_HARDENED_IMAGE=<ref> runs an existing local image instead of building.
On a host where unprivileged user namespaces are restricted
(kernel.apparmor_restrict_unprivileged_userns=1) and the container runs under
Docker's docker-default profile, no jail can start whatever the image does; the
test skips there and names the host setting, unless
FA_EXECUTOR_HARDENED_IGNORE_HOST=1.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXECUTOR = ROOT / "futureagi" / "code-executor"
SECCOMP = ROOT / "deploy" / "seccomp" / "fa-code-executor.json"
PROFILE = "fa-code-executor"
PROFILES_DIR = Path("/sys/kernel/security/apparmor/policy/profiles")
USERNS_RESTRICT = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
LOCAL_TAG = "fa-local-test/code-executor"

ENABLED = os.environ.get("FA_EXECUTOR_HARDENED_IMAGE_TEST") == "1" or bool(
    os.environ.get("FA_EXECUTOR_HARDENED_IMAGE")
)

PYTHON_EVAL = (
    "import os, socket\n"
    "def evaluate(**kwargs):\n"
    "    return {'sum': 6 * 7, 'host': socket.gethostname(),\n"
    "            'proc_self': os.path.exists('/proc/self')}\n"
)
JAVASCRIPT_EVAL = (
    "function evaluate() {\n"
    "  return {sum: 6 * 7, pid: process.pid, cwd: process.cwd()};\n"
    "}\n"
)


def loaded_profiles() -> set[str] | None:
    """Names of the AppArmor profiles the kernel has loaded, or None when unreadable."""
    try:
        return {
            (entry / "name").read_text(encoding="utf-8").strip()
            for entry in PROFILES_DIR.iterdir()
            if (entry / "name").is_file()
        }
    except OSError:
        return None


def apparmor_profile() -> str:
    """The loaded AppArmor profile to run under: FA_EXECUTOR_HARDENED_APPARMOR when set,
    else fa-code-executor. Empty when it is not loaded (Docker's default then)."""
    named = os.environ.get("FA_EXECUTOR_HARDENED_APPARMOR")
    profiles = loaded_profiles()
    if named:
        # An unreadable list is no proof either way: docker run refuses an unloaded name.
        if profiles is not None and named not in profiles:
            raise AssertionError(f"AppArmor profile {named} is not loaded on this host")
        return named
    return PROFILE if profiles and PROFILE in profiles else ""


def host_blocker(profile: str) -> str:
    """The host setting that stops every jail here, or an empty string."""
    try:
        restricted = USERNS_RESTRICT.read_text(encoding="utf-8").strip() == "1"
    except OSError:
        restricted = False
    if restricted and not profile:
        return (
            "NEEDS-HOST-SETTING: kernel.apparmor_restrict_unprivileged_userns=1 and the "
            f"{PROFILE} AppArmor profile is not loaded, so nsjail cannot create its "
            "namespaces under Docker's default profile on this host"
        )
    return ""


def docker(*args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and done.returncode != 0:
        raise AssertionError(f"docker {args[0]} failed: {done.stderr[-2000:]}")
    return done


def build_image(built: list[str]) -> str:
    """This checkout's executor image, built on its own base with the default driver.
    Each local tag goes into ``built`` before its build starts, for removal."""
    base = f"{LOCAL_TAG}-base:{os.getpid()}"
    image = f"{LOCAL_TAG}:{os.getpid()}"
    built.append(base)
    docker("build", "-f", str(EXECUTOR / "Dockerfile.base"), "-t", base, str(EXECUTOR), timeout=3600)
    built.insert(0, image)
    docker(
        "build", "--build-arg", f"CODE_EXECUTOR_BASE={base}", "-f", str(EXECUTOR / "Dockerfile"),
        "-t", image, str(EXECUTOR), timeout=1800,
    )
    return image


@unittest.skipUnless(ENABLED, "set FA_EXECUTOR_HARDENED_IMAGE_TEST=1 (builds the image; needs Docker)")
@unittest.skipUnless(shutil.which("docker"), "docker CLI unavailable")
class HardenedExecutorImageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.profile = apparmor_profile()
        blocker = host_blocker(cls.profile)
        if blocker and os.environ.get("FA_EXECUTOR_HARDENED_IGNORE_HOST") != "1":
            raise unittest.SkipTest(blocker)
        # unittest skips tearDownClass when setUpClass raises; class cleanups still run.
        cls.built: list[str] = []
        cls.name = f"fa-executor-hardened-{os.getpid()}"
        cls.addClassCleanup(cls.remove)
        cls.image = os.environ.get("FA_EXECUTOR_HARDENED_IMAGE") or build_image(cls.built)
        cls.token = secrets.token_urlsafe(36)  # never printed
        options = [
            "--read-only", "--user", "65534:65534",
            "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
            "--security-opt", f"seccomp={SECCOMP}",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
            "--tmpfs", "/sandbox/scripts:rw,nosuid,nodev,noexec,size=64m,uid=65534,gid=65534,mode=0700",
            "--env", "CODE_EXECUTOR_API_TOKEN",
            "--publish", "127.0.0.1::8060",
        ]
        if cls.profile:
            options += ["--security-opt", f"apparmor={cls.profile}"]
        started = subprocess.run(
            ["docker", "run", "-d", "--name", cls.name, *options, cls.image],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "CODE_EXECUTOR_API_TOKEN": cls.token},
        )
        if started.returncode != 0:
            raise AssertionError(f"docker run failed: {started.stderr[-2000:]}")
        port = docker("port", cls.name, "8060/tcp").stdout.strip().splitlines()[0].rsplit(":", 1)[1]
        cls.url = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                if cls.request("GET", "/health").get("status") == "ok":
                    return
            except (OSError, ValueError):
                pass
            running = docker("inspect", "--format", "{{.State.Running}}", cls.name, check=False)
            if running.stdout.strip() != "true":
                break
            time.sleep(1)
        raise AssertionError("executor did not answer /health with status ok: " + cls.logs())

    @classmethod
    def remove(cls) -> None:
        docker("rm", "-f", cls.name, check=False)
        if cls.built:
            docker("rmi", *cls.built, check=False)

    @classmethod
    def request(cls, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            cls.url + path, data=data, method=method,
            headers={"Authorization": f"Bearer {cls.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as answer:
                return json.loads(answer.read())
        except urllib.error.HTTPError as error:
            try:
                return json.loads(error.read() or b"{}")
            except ValueError:
                return {"status": "error", "data": f"HTTP {error.code}"}

    @classmethod
    def logs(cls) -> str:
        done = docker("logs", cls.name, check=False)
        return (done.stdout + done.stderr)[-2000:]

    def run_eval(self, language: str, code: str) -> dict:
        answer = self.request("POST", "/execute", {"code": code, "language": language, "timeout": 30})
        self.assertEqual(answer.get("status"), "success", f"{answer}\n{self.logs()}")
        return answer["data"]

    def test_python_eval_runs_in_nsjail_and_answers(self) -> None:
        result = self.run_eval("python", PYTHON_EVAL)
        self.assertEqual(result.get("sum"), 42, result)
        # nsjail's UTS namespace and empty per-run /proc; the fallback has neither.
        self.assertEqual(result.get("host"), "NSJAIL", result)
        self.assertIs(result.get("proc_self"), False, result)

    def test_javascript_eval_runs_in_nsjail_and_answers(self) -> None:
        result = self.run_eval("javascript", JAVASCRIPT_EVAL)
        self.assertEqual(result.get("sum"), 42, result)
        # nsjail's PID namespace starts the jailed runtime at PID 1 (the fallback never does).
        self.assertEqual(result.get("pid"), 1, result)
        self.assertEqual(result.get("cwd"), "/tmp", result)


if __name__ == "__main__":
    unittest.main()
