"""Verify the Helm chart ships a post-upgrade hook Job for deferred backfills."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
CHART = REPO / "deploy" / "helm" / "futureagi"
UPGRADING = CHART / "UPGRADING.md"


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = [
    "--set-string",
    "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00",
]


def _render(*args: str) -> list[dict[str, Any]]:
    cmd = ["helm", "template", "futureagi", str(CHART), *RENDER_ONLY_PEPPER, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _post_upgrade_jobs(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        doc
        for doc in docs
        if doc.get("kind") == "Job"
        and doc["metadata"].get("labels", {}).get("app.kubernetes.io/component")
        == "post-upgrade"
    ]


@unittest.skipIf(shutil.which("helm") is None, "helm binary not installed")
class HelmPostUpgradeHookTests(unittest.TestCase):
    def test_post_upgrade_job_rendered_for_bundled_external_and_all_components(
        self,
    ) -> None:
        value_sets = [
            ("-f", str(CHART / "examples" / "bundled.yaml")),
            ("-f", str(CHART / "examples" / "external.yaml")),
            (
                "-f",
                str(CHART / "examples" / "external.yaml"),
                "-f",
                str(CHART / "examples" / "ingress.yaml"),
                "-f",
                str(CHART / "ci" / "all-components.yaml"),
            ),
        ]
        for args in value_sets:
            with self.subTest(args=args):
                docs = _render(*args)
                jobs = _post_upgrade_jobs(docs)
                self.assertEqual(len(jobs), 1)
                job = jobs[0]
                self.assertEqual(job["metadata"]["name"], "futureagi-post-upgrade")

                annotations = job["metadata"].get("annotations", {})
                self.assertEqual(annotations.get("helm.sh/hook"), "post-upgrade")
                self.assertEqual(annotations.get("helm.sh/hook-weight"), "0")
                self.assertEqual(
                    annotations.get("helm.sh/hook-delete-policy"),
                    "before-hook-creation",
                )
                self.assertEqual(annotations.get("argocd.argoproj.io/hook"), "PostSync")
                self.assertEqual(annotations.get("argocd.argoproj.io/sync-wave"), "1")
                all_post_hooks = [
                    d
                    for d in docs
                    if d.get("kind") == "Job"
                    and "post-upgrade"
                    in d["metadata"].get("annotations", {}).get("helm.sh/hook", "")
                ]
                self.assertEqual(
                    {
                        d["metadata"]["labels"]["app.kubernetes.io/component"]
                        for d in all_post_hooks
                    },
                    {"post-upgrade", "harness-backfill"},
                )

                bootstrap_job = next(
                    d
                    for d in docs
                    if d.get("kind") == "Job"
                    and d["metadata"]
                    .get("labels", {})
                    .get("app.kubernetes.io/component")
                    == "bootstrap"
                )
                pod_spec = job["spec"]["template"]["spec"]
                self.assertEqual(pod_spec.get("restartPolicy"), "Never")
                self.assertEqual(
                    pod_spec.get("serviceAccountName"),
                    bootstrap_job["spec"]["template"]["spec"].get("serviceAccountName"),
                )
                self.assertIs(pod_spec.get("automountServiceAccountToken"), False)

                container = pod_spec["containers"][0]
                self.assertEqual(container.get("command"), ["sh", "-eu", "-c"])
                args = container.get("args") or []
                self.assertEqual(len(args), 1)
                script_lines = [
                    line.strip() for line in args[0].splitlines() if line.strip()
                ]
                self.assertEqual(
                    script_lines,
                    [
                        "python manage.py reconcile_oss_upgrade_data --phase post-rollout",
                        "python manage.py seal_org_api_keys --status --check",
                    ],
                )

                env = {e["name"]: e.get("value") for e in container.get("env", [])}
                self.assertEqual(env.get("SERVICE_TYPE"), "bootstrap")
                self.assertEqual(env.get("STARTUP_DB_MUTATION_MODE"), "operator")
                self.assertEqual(env.get("NO_STARTUP_DB_MUTATIONS"), "false")
                self.assertEqual(env.get("REGISTER_TEMPORAL_SCHEDULES"), "false")
                self.assertEqual(env.get("FI_UPGRADE_RECONCILE_PHASE"), "post-rollout")

    def test_post_upgrade_job_connects_directly_when_pooler_and_replica_enabled(
        self,
    ) -> None:
        docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "ci" / "pooler.yaml"),
        )
        jobs = _post_upgrade_jobs(docs)
        self.assertEqual(len(jobs), 1)
        container = jobs[0]["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e.get("value") for e in container.get("env", [])}
        self.assertEqual(env.get("PGBOUNCER_HOST"), env.get("PG_HOST"))
        self.assertNotIn("PGBOUNCER_READ_HOST", env)

    def test_upgrading_guide_documents_post_rollout_hook_and_fallback(self) -> None:
        text = UPGRADING.read_text(encoding="utf-8")
        self.assertIn("reconcile_oss_upgrade_data --phase post-rollout", text)
        self.assertIn("FI_UPGRADE_RECONCILE_PHASE=post-rollout", text)
        self.assertIn("encrypt_monitor_webhooks", text)


if __name__ == "__main__":
    unittest.main()
