"""The trajectory store's deployment settings stay dormant and spelled right.

- Standalone runs its one collector with the seen store in memory
  (FI_TRAJECTORY_SEEN_REDIS=off in supervisord.conf), out of the small
  allkeys-lru Redis it shares with billing streams, quotas and locks.
- Both compose files default FI_TRAJECTORY_DEDUP_MODE to off with a ``:-``
  default, and .env.example offers no trajectory key.
- Every FI_TRAJECTORY_*, FI_BILL_DEDUPED_BYTES and FI_REDIS_TLS name in the
  Helm chart, the compose files, supervisord.conf, deploy/env-reference.toml
  and the rollout runbook is a literal the collector (Go) or the backend
  (Python) reads: a misspelt name would be ignored silently.
- The retired standalone attribute compaction (FI_COMPACT_SPAN_ATTRS) is set
  nowhere.
- The Helm chart ships the store dormant: by default the read flag is not
  rendered (the backend reads unset as readers off), readMode auto, true and
  false render as set, and any dedup mode other than off is refused, as this
  release's collector refuses it at startup. The seen store's own Redis
  (fiCollector.trajectory.seenRedis) renders nothing with dedup off, and its
  password is only ever secret-backed.

Files are parsed, never run. Where helm is installed the chart is also
rendered with helm template (no cluster).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "futureagi"
HELM = shutil.which("helm")
# validate.yaml's refusal of dedup on this release.
DEDUP_REFUSED = (
    "this release's collector refuses any dedup mode other than off at startup"
)
READERS_OFF = "needs backend.trajectoryStore.readMode auto or true"
COMPOSE = (ROOT / "docker-compose.yml", ROOT / "docker-compose.distributed.yml")
SUPERVISORD = ROOT / "deploy" / "standalone" / "supervisord.conf"
RUNBOOK = ROOT / "futureagi" / "docs" / "CH25_MIGRATION.md"
NAMES = r"FI_TRAJECTORY_[A-Z0-9_]+|FI_BILL_DEDUPED_BYTES|FI_REDIS_TLS"
NAME = re.compile(rf"\b({NAMES})\b")
QUOTED = re.compile(rf"[\"']({NAMES})[\"']")
# Names a reader must know: the collector config (Go) and Django settings.
SKIP_DIRS = {
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "vendor",
    "tests",
    "migrations",
}


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = ["--set-string", "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00"]


def _sources(root: Path, suffix: str, *, skip_test_files: bool):
    for path in root.rglob(f"*{suffix}"):
        if SKIP_DIRS & set(path.relative_to(root).parts):
            continue
        if skip_test_files and (
            path.name.endswith("_test.go") or path.name.startswith("test_")
        ):
            continue
        yield path


@lru_cache(maxsize=1)
def read_literals() -> frozenset[str]:
    """Every trajectory env name quoted as a string literal in product code."""
    found: set[str] = set()
    for path in _sources(ROOT / "fi-collector", ".go", skip_test_files=True):
        found.update(QUOTED.findall(path.read_text(errors="ignore")))
    for path in _sources(ROOT / "futureagi", ".py", skip_test_files=True):
        found.update(QUOTED.findall(path.read_text(errors="ignore")))
    return frozenset(found)


def _names(text: str) -> set[str]:
    return set(NAME.findall(text))


def _collector_env(compose: Path) -> dict:
    services = yaml.safe_load(compose.read_text())["services"]
    service = services.get("fi-collector") or services["app"]
    return service["environment"]


class StandaloneSeenStore(unittest.TestCase):
    def test_standalone_collector_keeps_the_seen_store_in_memory(self):
        conf = SUPERVISORD.read_text()
        collector = conf.split("[program:collector]", 1)[1].split("\n[", 1)[0]
        (environment,) = [
            line for line in collector.splitlines() if line.startswith("environment=")
        ]
        pairs = dict(
            item.split("=", 1)
            for item in environment.removeprefix("environment=").split(",")
        )
        self.assertEqual(pairs.get("FI_TRAJECTORY_SEEN_REDIS"), '"off"')
        # The ingest budget is derived from it: unchanged (docker-compose.yml
        # defaults FI_COLLECTOR_GOMEMLIMIT to 512MiB).
        self.assertEqual(pairs.get("GOMEMLIMIT"), '"%(ENV_FI_COLLECTOR_GOMEMLIMIT)s"')


class ComposeDefaults(unittest.TestCase):
    def test_dedup_mode_defaults_off_in_both_compose_files(self):
        for compose in COMPOSE:
            with self.subTest(compose=compose.name):
                env = _collector_env(compose)
                self.assertEqual(
                    env.get("FI_TRAJECTORY_DEDUP_MODE"),
                    "${FI_TRAJECTORY_DEDUP_MODE:-off}",
                )

    def test_env_example_offers_no_trajectory_key(self):
        text = (ROOT / ".env.example").read_text()
        self.assertEqual(sorted(_names(text)), [])

    def test_no_standalone_attribute_compaction(self):
        files = [*COMPOSE, SUPERVISORD, *CHART.rglob("*.yaml"), *CHART.rglob("*.tpl")]
        files += [ROOT / "deploy" / "standalone" / "bin" / "start"]
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertNotIn("FI_COMPACT_SPAN_ATTRS", path.read_text())


class NamesAreRead(unittest.TestCase):
    def _check(self, path: Path, text: str | None = None):
        names = _names(path.read_text() if text is None else text)
        unread = sorted(names - read_literals())
        self.assertEqual(
            unread, [], f"{path.relative_to(ROOT)} names settings nothing reads"
        )
        return names

    def test_helm_chart_names_are_read(self):
        names = set()
        for path in [*CHART.glob("templates/**/*"), CHART / "values.yaml"]:
            if path.is_file():
                names |= self._check(path)
        self.assertIn("FI_TRAJECTORY_DEDUP_MODE", names)
        self.assertIn("FI_TRAJECTORY_STORE_READ_ENABLED", names)

    def test_compose_supervisord_and_reference_names_are_read(self):
        for path in (*COMPOSE, SUPERVISORD, ROOT / "deploy" / "env-reference.toml"):
            with self.subTest(path=path.name):
                self._check(path)

    def test_runbook_names_are_read(self):
        text = RUNBOOK.read_text()
        section = text.split("## Trajectory store rollout", 1)[1].split("\n## ", 1)[0]
        names = self._check(RUNBOOK, section)
        self.assertIn("FI_TRAJECTORY_CANARY_PROJECTS", names)

    def test_the_read_flag_is_spelt_as_settings_reads_it(self):
        self.assertIn("FI_TRAJECTORY_STORE_READ_ENABLED", read_literals())

    def test_a_misspelt_name_is_caught(self):
        # The check itself: a name no product code quotes is reported.
        self.assertEqual(
            sorted(_names("FI_TRAJECTORY_STORE_READ_ENDABLED") - read_literals()),
            ["FI_TRAJECTORY_STORE_READ_ENDABLED"],
        )

    def test_the_seen_redis_password_is_only_secret_backed(self):
        # fiCollector.trajectory.seenRedis takes no plain password: the chart
        # renders FI_TRAJECTORY_SEEN_REDIS_PASSWORD only from its Secret.
        # validate.yaml only names it to refuse it in extraEnv (rendered
        # below in test_seen_redis_password_is_refused_as_a_plain_value).
        name = "FI_TRAJECTORY_SEEN_REDIS_PASSWORD"
        lines = [
            line
            for path in CHART.glob("templates/**/*")
            if path.is_file() and path.name != "validate.yaml"
            for line in path.read_text().splitlines()
            if name in line
        ]
        self.assertTrue(any("futureagi.secretEnv" in line for line in lines), lines)
        # Every other line naming it is the extraEnv override guard.
        others = [
            line
            for line in lines
            if "futureagi.secretEnv" not in line
            and f'hasKey $overrides "{name}"' not in line
        ]
        self.assertEqual(others, [])
        # The guard renders it only with dedup on, an address and a Secret.
        (guard,) = [line for line in lines if "hasKey $overrides" in line]
        for condition in ("$trajectoryOn", '"address"', '"existingSecret"'):
            self.assertIn(condition, guard)
        values = yaml.safe_load((CHART / "values.yaml").read_text())
        seen_redis = values["fiCollector"]["trajectory"]["seenRedis"]
        self.assertNotIn("password", seen_redis)


def _helm_template(*args: str) -> subprocess.CompletedProcess:
    """helm template over examples/bundled.yaml, as hack/check.sh renders."""
    return subprocess.run(
        [
            HELM,
            "template",
            "futureagi",
            str(CHART),
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            *RENDER_ONLY_PEPPER,
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )


def _container_envs(manifests: str) -> list[dict]:
    """The env of every workload container, init containers included."""
    envs = []
    for doc in yaml.safe_load_all(manifests):
        if not doc or doc.get("kind") not in ("Deployment", "StatefulSet", "Job"):
            continue
        pod = doc["spec"]["template"]["spec"]
        for container in pod.get("initContainers", []) + pod["containers"]:
            envs.append({e["name"]: e.get("value") for e in container.get("env", [])})
    return envs


@unittest.skipUnless(HELM, "helm is required to render the chart")
class ChartRendersTheStoreDormant(unittest.TestCase):
    def _render(self, *args: str) -> list[dict]:
        result = _helm_template(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return _container_envs(result.stdout)

    def _read_flags(self, *args: str) -> set:
        """FI_TRAJECTORY_STORE_READ_ENABLED on every Python process (API,
        workers, bootstrap job); None where it is not rendered."""
        pythons = [
            env for env in self._render(*args) if "DJANGO_SETTINGS_MODULE" in env
        ]
        self.assertTrue(pythons, "no Python container rendered")
        return {env.get("FI_TRAJECTORY_STORE_READ_ENABLED") for env in pythons}

    def _refused(self, *args: str) -> str:
        result = _helm_template(*args)
        self.assertNotEqual(result.returncode, 0, "the chart rendered dedup on")
        return result.stdout + result.stderr

    def test_default_renders_no_read_flag(self):
        # Unset: the backend reads it as readers off.
        self.assertEqual(self._read_flags(), {None})

    def test_read_mode_auto_renders_auto(self):
        # auto opts in to the 040 schema probe; unset means readers off.
        self.assertEqual(
            self._read_flags("--set-string", "backend.trajectoryStore.readMode=auto"),
            {"auto"},
        )

    def test_read_mode_false_renders_false(self):
        for flag in ("--set-string", "--set"):  # a string and a YAML boolean
            with self.subTest(flag=flag):
                self.assertEqual(
                    self._read_flags(flag, "backend.trajectoryStore.readMode=false"),
                    {"false"},
                )

    def test_read_mode_true_renders_true(self):
        self.assertEqual(
            self._read_flags("--set", "backend.trajectoryStore.readMode=true"),
            {"true"},
        )

    def test_dedup_off_renders_no_dedup_variable(self):
        for args in (
            ("--set-string", "fiCollector.trajectory.dedupMode=off"),
            ("--set", "fiCollector.trajectory.dedupMode=false"),  # YAML boolean
        ):
            with self.subTest(args=args):
                for env in self._render(*args):
                    self.assertNotIn("FI_TRAJECTORY_DEDUP_MODE", env)

    def test_dedup_is_refused_in_this_release(self):
        # Every other dedup requirement met (readers on, canary projects):
        # only this release's refusal remains.
        for args, mode in (
            (("--set-string", "fiCollector.trajectory.dedupMode=on"), "on"),
            (("--set", "fiCollector.trajectory.dedupMode=true"), "on"),
            (
                (
                    "--set",
                    "fiCollector.trajectory.dedupMode=canary",
                    "--set",
                    "fiCollector.trajectory.canaryProjects=11111111-1111-4111-8111-111111111111",
                ),
                "canary",
            ),
        ):
            with self.subTest(mode=mode, args=args):
                output = self._refused(
                    "--set-string", "backend.trajectoryStore.readMode=auto", *args
                )
                self.assertIn(
                    f"fiCollector.trajectory.dedupMode={mode}: {DEDUP_REFUSED}", output
                )
                self.assertIn("dedup arrives with the next release", output)
                self.assertNotIn(READERS_OFF, output)

    def test_seen_redis_renders_nothing_with_dedup_off(self):
        # The seen store's own Redis is read only with dedup on, which this
        # release refuses: its address, TLS flag and Secret render nothing.
        envs = self._render(
            "--set-string",
            "fiCollector.trajectory.seenRedis.address=seen-redis:6379",
            "--set",
            "fiCollector.trajectory.seenRedis.tls=true",
            "--set-string",
            "fiCollector.trajectory.seenRedis.existingSecret=seen-redis-auth",
        )
        for env in envs:
            self.assertEqual(
                sorted(n for n in env if n.startswith("FI_TRAJECTORY_SEEN_REDIS_")),
                [],
            )

    def test_seen_redis_password_is_refused_as_a_plain_value(self):
        # Only seenRedis.existingSecret may carry the password: extraEnv and
        # user info in the address are refused, with a scheme, without one
        # and scheme-relative.
        for args, message in (
            (
                (
                    "--set-string",
                    "fiCollector.extraEnv.FI_TRAJECTORY_SEEN_REDIS_PASSWORD=x",
                ),
                "fiCollector.extraEnv.FI_TRAJECTORY_SEEN_REDIS_PASSWORD would render",
            ),
            (
                (
                    "--set-string",
                    "fiCollector.trajectory.seenRedis.address=redis://:x@r:6379",
                ),
                "fiCollector.trajectory.seenRedis.address carries a user or password",
            ),
            (
                (
                    "--set-string",
                    "fiCollector.trajectory.seenRedis.address=user@r:6379",
                ),
                "fiCollector.trajectory.seenRedis.address carries a user or password",
            ),
            (
                (
                    "--set-string",
                    "fiCollector.trajectory.seenRedis.address=//u:x@r:6379",
                ),
                "fiCollector.trajectory.seenRedis.address carries a user or password",
            ),
        ):
            with self.subTest(args=args):
                self.assertIn(message, self._refused(*args))
        # An address without user info renders (nothing, with dedup off).
        self._render(
            "--set-string",
            "fiCollector.trajectory.seenRedis.address=rediss://r:6380/2?x@y",
        )

    def test_readers_left_unset_count_as_off(self):
        # The default readMode (empty) is readers off: dedup would also need
        # readMode auto or true, on top of this release's refusal.
        output = self._refused("--set-string", "fiCollector.trajectory.dedupMode=on")
        self.assertIn(f"fiCollector.trajectory.dedupMode=on: {DEDUP_REFUSED}", output)
        self.assertIn(f"fiCollector.trajectory.dedupMode=on {READERS_OFF}", output)


if __name__ == "__main__":
    unittest.main()
