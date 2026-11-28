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

Files are parsed, never run.
"""

from __future__ import annotations

import re
import unittest
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "futureagi"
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
        # The ingest budget is derived from it: unchanged.
        self.assertEqual(pairs.get("GOMEMLIMIT"), '"512MiB"')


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
        self.assertIn("FI_TRAJECTORY_GC_DELETES_ENABLED", names)

    def test_the_read_flag_is_spelt_as_settings_reads_it(self):
        self.assertIn("FI_TRAJECTORY_STORE_READ_ENABLED", read_literals())

    def test_a_misspelt_name_is_caught(self):
        # The check itself: a name no product code quotes is reported.
        self.assertEqual(
            sorted(_names("FI_TRAJECTORY_STORE_READ_ENDABLED") - read_literals()),
            ["FI_TRAJECTORY_STORE_READ_ENDABLED"],
        )


if __name__ == "__main__":
    unittest.main()
