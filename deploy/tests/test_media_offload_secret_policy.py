"""The collector media secret is generated on every path, refused when weak, and optional in Helm.

Static checks of the shipped files, plus Helm renders when a `helm` binary is on PATH (or HELM
names one). The value the compose files start from is compared in code only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from deploy.tests.test_media_offload_wiring import (  # noqa: E402
    HELM,
    HELM_SKIP_REASON,
    ROOT,
    SECRET,
    container_env,
    load,
    read,
    render,
)
from deploy.update.install import SETUP_SECRET_NAMES  # noqa: E402

GATE = ROOT / "scripts/check_update_safety.py"
GENERATORS = ROOT / "deploy/update/env-generators.json"
GO_DURATION = re.compile(r"^(\d+(\.\d+)?(ns|us|µs|ms|s|m|h))+$")


def go_seconds(text: str) -> float:
    units = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0}
    return sum(
        float(n) * units[u] for n, u in re.findall(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)", text)
    )


class UpdatePathTests(unittest.TestCase):
    def test_bin_update_has_a_generator_for_the_secret_on_every_install(self):
        doc = json.loads(GENERATORS.read_text(encoding="utf-8"))
        rows = [g for g in doc["generators"] if SECRET in g["variables"]]
        self.assertEqual(len(rows), 1, "one generator entry for the secret")
        row = rows[0]
        self.assertEqual(row["availability"], "every_install")
        self.assertEqual(row["path"], "bin/lib/secrets.sh")
        self.assertEqual(row["entrypoint"], "write_secrets")

    def test_the_update_safety_gate_finds_the_generator(self):
        spec = importlib.util.spec_from_file_location("update_safety_gate_media", GATE)
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        self.assertIn(SECRET, gate.check_generators(ROOT, gate.document(GENERATORS)))

    def test_the_generator_replaces_the_starting_value(self):
        self.assertRegex(read("bin/lib/secrets.sh"), rf"fill_secret {SECRET} gen_secret \S+")


class GateListTests(unittest.TestCase):
    def test_setup_secret_names_hold_the_secret(self):
        self.assertIn(SECRET, SETUP_SECRET_NAMES)

    def test_setup_sh_and_the_installer_agree_on_the_secret(self):
        names = re.search(r"^SECRET_NAMES=\(([^)]*)\)", read("deploy/setup.sh"), re.M).group(1).split()
        self.assertEqual(SECRET in names, SECRET in SETUP_SECRET_NAMES)

    def test_the_installer_warning_list_names_the_secret(self):
        block = re.search(r"^INSTALL_SECRETS=\(([^)]*)\)", read("bin/lib/secrets.sh"), re.M).group(1)
        self.assertIn(SECRET, block.split())


class ProductionComposeTests(unittest.TestCase):
    def _merged(self, service: str) -> dict:
        base = load("docker-compose.distributed.yml")["services"][service]
        overlay = load("deploy/docker-compose.production.yml")["services"].get(service, {})
        return {**(base.get("environment") or {}), **(overlay.get("environment") or {})}

    def test_the_ingest_collector_carries_the_url_and_the_secret(self):
        env = self._merged("fi-collector")
        self.assertIn("FI_MEDIA_OFFLOAD_URL", env)
        self.assertIn(SECRET, env)

    def test_the_catalog_consumer_that_shares_the_image_posts_no_media(self):
        # fi-property-catalog-consumer runs the collector image to read Kafka; it ingests no spans.
        env = self._merged("fi-property-catalog-consumer")
        self.assertNotIn("FI_MEDIA_OFFLOAD_URL", env)
        self.assertNotIn(SECRET, env)


class DurationTests(unittest.TestCase):
    def test_compose_defaults_are_go_durations_within_a_minute(self):
        for name in ("docker-compose.yml", "docker-compose.distributed.yml"):
            text = read(name)
            for var in ("FI_MEDIA_OFFLOAD_TIMEOUT", "FI_MEDIA_OFFLOAD_BUDGET"):
                found = re.findall(rf"{var}:\s*\$\{{{var}:-([^}}]*)\}}", text)
                self.assertTrue(found, f"{name} sets {var}")
                for value in found:
                    self.assertRegex(value, GO_DURATION, f"{name} {var}")
                    self.assertTrue(0 < go_seconds(value) <= 60, f"{name} {var}")

    def test_env_reference_defaults_name_durations_within_a_minute(self):
        import tomllib

        data = tomllib.loads(read("deploy/env-reference.toml"))
        rows = {
            key: row
            for part in data["part"]
            for sec in part.get("section", [])
            for row in sec.get("row", [])
            for key in row["keys"]
        }
        for var in ("FI_MEDIA_OFFLOAD_TIMEOUT", "FI_MEDIA_OFFLOAD_BUDGET"):
            default = re.search(r"\d+(?:\.\d+)?(?:ns|us|µs|ms|s|m|h)", rows[var]["default"])
            self.assertIsNotNone(default, var)
            self.assertTrue(0 < go_seconds(default.group(0)) <= 60, var)


class HelmTemplateTests(unittest.TestCase):
    def test_the_collector_reference_is_optional_in_the_template(self):
        tpl = read("deploy/helm/futureagi/templates/_env.tpl")
        line = next(
            ln for ln in tpl.splitlines()
            if "futureagi.secretEnv" in ln and '"name" "FI_COLLECTOR_MEDIA_SECRET"' in ln
        )
        self.assertIn('"optional" true', line)


@unittest.skipUnless(HELM, HELM_SKIP_REASON)
class HelmRenderTests(unittest.TestCase):
    def _ref(self, docs, workload):
        return container_env(docs, workload)[SECRET]["valueFrom"]["secretKeyRef"]

    def test_with_an_existing_secret_both_references_are_optional(self):
        docs = render("--set", "secrets.existingSecret=operator-secret")
        for workload in ("r-futureagi-backend", "r-futureagi-fi-collector"):
            ref = self._ref(docs, workload)
            self.assertEqual(ref["name"], "operator-secret", workload)
            self.assertIs(ref.get("optional"), True, workload)

    def test_with_the_chart_secret_the_collector_still_reads_the_credential(self):
        docs = render()
        ref = self._ref(docs, "r-futureagi-fi-collector")
        self.assertEqual(ref["key"], SECRET)
        self.assertIsNotNone(container_env(docs, "r-futureagi-fi-collector").get("FI_MEDIA_OFFLOAD_URL"))

    def test_rendered_durations_parse_as_go_durations_within_a_minute(self):
        env = container_env(render(), "r-futureagi-fi-collector")
        for var in ("FI_MEDIA_OFFLOAD_TIMEOUT", "FI_MEDIA_OFFLOAD_BUDGET"):
            if var in env and "value" in env[var]:
                self.assertRegex(env[var]["value"], GO_DURATION, var)
                self.assertTrue(0 < go_seconds(env[var]["value"]) <= 60, var)


if __name__ == "__main__":
    unittest.main()
