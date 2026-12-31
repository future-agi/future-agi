"""An external GCS install that runs on one bucket upgrades with its values."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
CHART = REPO / "deploy" / "helm" / "futureagi"
WARNING = "WARNING  objectStorage.privateBucket is not set"

# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = [
    "--set-string",
    "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00",
]
ONE_BUCKET = ["--set-string", "objectStorage.privateBucket="]


def _helm(*command: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as empty:
        return subprocess.run(
            [
                "helm",
                *command,
                "futureagi",
                str(CHART),
                "--namespace",
                "futureagi",
                "-f",
                str(CHART / "examples" / "cloud" / "gke.yaml"),
                *RENDER_ONLY_PEPPER,
                *args,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            # Never the caller's own cluster.
            env={**os.environ, "KUBECONFIG": str(Path(empty) / "none")},
        )


def _backend_env(rendered: str) -> dict[str, object]:
    for doc in yaml.safe_load_all(rendered):
        if (
            doc
            and doc["kind"] == "Deployment"
            and doc["metadata"]["labels"]["app.kubernetes.io/component"] == "backend"
        ):
            [backend] = [
                container
                for container in doc["spec"]["template"]["spec"]["containers"]
                if container["name"] == "backend"
            ]
            return {entry["name"]: entry.get("value") for entry in backend["env"]}
    raise AssertionError("no backend Deployment rendered")


@unittest.skipIf(shutil.which("helm") is None, "helm binary not installed")
class HelmGcsSingleBucketTests(unittest.TestCase):
    def test_values_with_one_bucket_render_for_an_upgrade_and_without_a_cluster(
        self,
    ) -> None:
        for extra in ([], ["--is-upgrade"]):
            with self.subTest(extra=extra):
                result = _helm("template", args=[*ONE_BUCKET, *extra])

                self.assertEqual(result.returncode, 0, result.stderr)
                env = _backend_env(result.stdout)
                self.assertEqual(env["STORAGE_BACKEND"], "gcs")
                self.assertEqual(env["UPLOAD_BUCKET_NAME"], "futureagi-uploads-example")
                self.assertNotIn("PRIVATE_STORAGE_BUCKET", env)

    def test_the_upload_bucket_is_not_accepted_as_private_bucket(self) -> None:
        result = _helm(
            "template",
            args=[
                "--set-string",
                "objectStorage.privateBucket=futureagi-uploads-example",
            ],
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must differ from objectStorage.bucket", result.stderr)

    def test_the_notes_ask_for_the_private_bucket_while_it_is_unset(self) -> None:
        for args, warned in ((ONE_BUCKET, True), ([], False)):
            with self.subTest(args=args):
                result = _helm("install", "--dry-run=client", args=args)
                if "cluster unreachable" in result.stderr:
                    self.skipTest("this Helm needs a cluster for a dry run")

                self.assertEqual(result.returncode, 0, result.stderr)
                notes = result.stdout.partition("\nNOTES:\n")[2]
                self.assertEqual(WARNING in notes, warned)


if __name__ == "__main__":
    unittest.main()
