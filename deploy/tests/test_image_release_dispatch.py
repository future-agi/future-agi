"""release-images.yml repository_dispatch payloads must stay under GitHub's
client_payload size limit (65535 characters)."""

from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "release-images.yml"
HAVE_YAML = importlib.util.find_spec("yaml") is not None  # CI installs PyYAML

PAYLOAD_LIMIT = 65535
# Generous allowance for version, release_url and JSON framing.
OTHER_FIELDS_ALLOWANCE = 2000


def dispatch_script(job: str) -> str:
    import yaml

    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    runs = [step["run"] for step in jobs[job]["steps"] if "run" in step]
    dispatches = [run for run in runs if "/dispatches" in run]
    assert len(dispatches) == 1, f"{job}: expected one dispatch step"
    return dispatches[0]


@unittest.skipUnless(HAVE_YAML, "PyYAML not installed")
class ReleaseDispatchPayloadTests(unittest.TestCase):
    def test_ee_payload_has_no_release_body(self) -> None:
        script = dispatch_script("dispatch-ee")
        self.assertNotIn("release_body", script)
        self.assertNotIn("body_b64", script)
        self.assertIn("client_payload[version]", script)
        self.assertIn("client_payload[release_url]", script)

    def test_docs_payload_caps_release_body(self) -> None:
        script = dispatch_script("dispatch-docs")
        self.assertIn("client_payload[version]", script)
        self.assertIn("client_payload[release_url]", script)

        cap = re.search(r"^\s*max_body_b64=(\d+)\s*$", script, re.MULTILINE)
        self.assertIsNotNone(cap, "docs dispatch must define a body size cap")
        assert cap is not None
        self.assertLess(int(cap.group(1)) + OTHER_FIELDS_ALLOWANCE, PAYLOAD_LIMIT)

        # The body field is only sent behind the cap check.
        guarded = re.search(
            r'if \[ "\$\{#body_b64\}" -le "\$\{max_body_b64\}" \]; then\n'
            r"\s*args\+=\(-F \"client_payload\[release_body_b64\]=",
            script,
        )
        self.assertIsNotNone(guarded, "release_body_b64 must be behind the cap")
        unguarded = [
            line
            for line in script.splitlines()
            if "release_body_b64" in line and "args+=" not in line
        ]
        self.assertEqual(unguarded, [])


if __name__ == "__main__":
    unittest.main()
