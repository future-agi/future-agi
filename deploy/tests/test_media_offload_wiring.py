"""Span media offload is wired on the collector path in every shipped setup.

The collector offloads span media to the app's media route with its own
credential (FI_COLLECTOR_MEDIA_SECRET). It starts the offloader only when
FI_MEDIA_OFFLOAD_URL is set, and refuses to start on a URL without the secret,
so each setup has to carry both, and the app has to hold the same secret.

Static checks of the shipped files; the Helm checks render the chart when a
`helm` binary is on PATH (or HELM names one) and are skipped otherwise.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
import warnings
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SECRET = "FI_COLLECTOR_MEDIA_SECRET"
PUBLISHED = "local-dev-only-collector-media-secret-replace-me"
KEYS = (
    "FI_MEDIA_OFFLOAD_URL",
    "FI_MEDIA_OFFLOAD_TIMEOUT",
    "FI_MEDIA_OFFLOAD_BUDGET",
    SECRET,
)


class Loader(yaml.SafeLoader):
    """Compose's !reset and !override tags read as the plain value."""


Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def load(name: str) -> dict:
    return yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader=Loader)


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


class ComposeWiringTests(unittest.TestCase):
    def test_standalone_app_carries_the_url_the_secret_and_the_limits(self):
        env = load("docker-compose.yml")["services"]["app"]["environment"]
        self.assertEqual(
            env["FI_MEDIA_OFFLOAD_URL"],
            "${FI_MEDIA_OFFLOAD_URL:-http://127.0.0.1:8000}",
        )
        self.assertEqual(env[SECRET], f"${{{SECRET}:-{PUBLISHED}}}")
        self.assertIn("FI_MEDIA_OFFLOAD_TIMEOUT", env)
        self.assertIn("FI_MEDIA_OFFLOAD_BUDGET", env)

    def test_distributed_collector_posts_to_the_backend_with_the_backend_secret(self):
        compose = load("docker-compose.distributed.yml")
        collector = compose["services"]["fi-collector"]["environment"]
        self.assertEqual(
            collector["FI_MEDIA_OFFLOAD_URL"],
            "${FI_MEDIA_OFFLOAD_URL:-http://backend:80}",
        )
        self.assertEqual(collector[SECRET], f"${{{SECRET}:-{PUBLISHED}}}")
        backend = compose["x-backend-env"]
        self.assertEqual(backend[SECRET], collector[SECRET])
        self.assertIn(
            backend[SECRET], [compose["services"]["backend"]["environment"][SECRET]]
        )
        # Port 80 is what the backend container listens on (the host port maps to it).
        self.assertIn(":80", compose["services"]["backend"]["ports"][0])

    def test_the_limits_default_to_the_collectors_own(self):
        code = read("fi-collector/pkg/mediaoffload/httpstore.go") + read(
            "fi-collector/pkg/mediaoffload/mediaoffload.go"
        )
        self.assertRegex(code, r"timeout := 10 \* time\.Second")
        self.assertRegex(code, r"DefaultBudget\s*=\s*5 \* time\.Second")
        for name in ("docker-compose.yml", "docker-compose.distributed.yml"):
            text = read(name)
            self.assertIn("FI_MEDIA_OFFLOAD_TIMEOUT:-10s}", text, name)
            self.assertIn("FI_MEDIA_OFFLOAD_BUDGET:-5s}", text, name)

    def test_production_refuses_to_start_without_the_secret(self):
        overlay = load("deploy/docker-compose.production.yml")
        required = f"${{{SECRET}:?must be set for production}}"
        self.assertEqual(overlay["x-production-backend-env"][SECRET], required)
        self.assertEqual(
            overlay["services"]["fi-collector"]["environment"][SECRET], required
        )


class InstallerTests(unittest.TestCase):
    def test_the_installers_generate_the_secret_in_place_of_the_published_default(self):
        self.assertRegex(
            read("bin/lib/secrets.sh"), rf"fill_secret {SECRET} gen_secret {PUBLISHED}"
        )
        ps1 = read("bin/lib/secrets.ps1")
        self.assertIn(f"Set-EnvValue '{SECRET}'", ps1)
        self.assertIn(PUBLISHED, ps1)

    def test_production_setup_generates_and_adds_the_secret(self):
        setup = read("deploy/setup.sh")
        names = re.search(r"SECRET_NAMES=\(([^)]*)\)", setup).group(1).split()
        self.assertIn(SECRET, names)
        self.assertIn(f"setting_missing {SECRET}", setup)
        self.assertIn(f"{SECRET}=${{{SECRET}:-$(openssl rand -hex 32)}}", setup)


class EnvReferenceTests(unittest.TestCase):
    def test_every_key_has_a_row_with_its_setups_and_text(self):
        import tomllib

        data = tomllib.loads(read("deploy/env-reference.toml"))
        rows = {
            key: row
            for part in data["part"]
            for sec in part.get("section", [])
            for row in sec.get("row", [])
            for key in row["keys"]
        }
        for key in KEYS:
            self.assertIn(key, rows, key)
            self.assertEqual(rows[key]["setups"], ["S", "D", "H"], key)
            self.assertTrue(rows[key]["text"].strip(), key)
        self.assertIn("10s", rows["FI_MEDIA_OFFLOAD_TIMEOUT"]["default"])
        self.assertIn("5s", rows["FI_MEDIA_OFFLOAD_BUDGET"]["default"])


HELM = os.environ.get("HELM") or shutil.which("helm")
HELM_SKIP_REASON = (
    "HELM RENDER TESTS NOT RUN: no helm binary on PATH and HELM is unset; "
    "install helm or set HELM so the chart wiring is checked"
)
if not HELM:
    warnings.warn(HELM_SKIP_REASON, stacklevel=1)
BUNDLED = [
    "--set",
    "secrets.allowGeneratedKeysWithoutCluster=true",
    *[
        arg
        for store in ("postgres", "clickhouse", "redis", "temporal", "objectStorage")
        for arg in ("--set", f"{store}.mode=bundled")
    ],
]


def render(*extra: str) -> list[dict]:
    out = subprocess.run(
        [HELM, "template", "r", str(ROOT / "deploy/helm/futureagi"), *BUNDLED, *extra],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [doc for doc in yaml.safe_load_all(out) if doc]


def container_env(docs: list[dict], workload: str) -> dict:
    for doc in docs:
        if (
            doc["kind"] in ("Deployment", "StatefulSet")
            and doc["metadata"]["name"] == workload
        ):
            container = doc["spec"]["template"]["spec"]["containers"][0]
            return {item["name"]: item for item in container.get("env") or []}
    raise AssertionError(f"no workload {workload}")


@unittest.skipUnless(HELM, HELM_SKIP_REASON)
class HelmWiringTests(unittest.TestCase):
    def test_the_chart_secret_holds_the_credential_and_both_workloads_read_it(self):
        docs = render()
        stored = [
            d for d in docs if d["kind"] == "Secret" and SECRET in (d.get("data") or {})
        ]
        self.assertEqual(len(stored), 1)
        name = stored[0]["metadata"]["name"]
        for workload in ("r-futureagi-backend", "r-futureagi-fi-collector"):
            ref = container_env(docs, workload)[SECRET]["valueFrom"]["secretKeyRef"]
            self.assertEqual((ref["name"], ref["key"]), (name, SECRET), workload)

    def test_the_collector_posts_to_the_backend_service(self):
        docs = render()
        url = container_env(docs, "r-futureagi-fi-collector")["FI_MEDIA_OFFLOAD_URL"][
            "value"
        ]
        service = next(
            d
            for d in docs
            if d["kind"] == "Service" and d["metadata"]["name"] == "r-futureagi-backend"
        )
        self.assertEqual(
            url,
            "http://r-futureagi-backend:{}".format(service["spec"]["ports"][0]["port"]),
        )

    def test_an_extra_env_url_wins(self):
        docs = render(
            "--set", "fiCollector.extraEnv.FI_MEDIA_OFFLOAD_URL=http://elsewhere:9"
        )
        self.assertEqual(
            container_env(docs, "r-futureagi-fi-collector")["FI_MEDIA_OFFLOAD_URL"][
                "value"
            ],
            "http://elsewhere:9",
        )


if __name__ == "__main__":
    unittest.main()
