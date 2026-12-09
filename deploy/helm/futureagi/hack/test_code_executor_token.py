"""CODE_EXECUTOR_API_TOKEN reaches the code executor and every backend pod on every install path.

The executor refuses every request without a token of at least 32 characters, and the backend
must send the same value. The chart generates it into its own Secret; with secrets.existingSecret
(Argo CD, External Secrets, an operator's Secret) the operator supplies it. With the executor on:
- every reference to it is required, so a Secret without it stops the pods instead of starting a
  tokenless executor that answers every code eval 503;
- an ExternalSecret for the app group that maps keys one by one must map this one;
- the recipes (values, README, UPGRADING, NOTES and the examples) name it.
Offline renders only, synthetic settings; nothing prints a rendered value.
"""

import json
import os
from pathlib import Path
import subprocess
import unittest

import yaml

CHART = Path(__file__).resolve().parent.parent
KEY = "CODE_EXECUTOR_API_TOKEN"
SECRET = "synthetic-app-secret"


def render(*, existing=True, enabled=True, json_settings=()):
    command = [
        os.environ.get("HELM", "helm"), "template", "token-test", str(CHART),
        "--namespace", "token-test", "-f", str(CHART / "examples/bundled.yaml"),
        "--set", f"secrets.existingSecret={SECRET if existing else ''}",
        "--set", "secrets.allowGeneratedKeysWithoutCluster=true",
        "--set", f"codeExecutor.enabled={'true' if enabled else 'false'}",
    ]
    for scope, value in json_settings:
        command.extend(["--set-json", f"{scope}={json.dumps(value)}"])
    return subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)


def token_refs(documents):
    """(workload/container, secretKeyRef) for every env entry named CODE_EXECUTOR_API_TOKEN."""
    refs = []
    for doc in documents:
        spec = doc.get("spec", {})
        pod = spec if doc.get("kind") == "Pod" else spec.get("jobTemplate", {}).get("spec", spec)
        pod = pod.get("template", {}).get("spec", pod) if doc.get("kind") != "Pod" else pod
        for container in pod.get("containers", []) + pod.get("initContainers", []):
            for env in container.get("env", []):
                if env.get("name") == KEY:
                    refs.append((f"{doc['kind']}/{doc['metadata']['name']}/{container['name']}",
                                 env.get("valueFrom", {}).get("secretKeyRef")))
    return refs


class CodeExecutorTokenTests(unittest.TestCase):
    def documents(self, result):
        self.assertEqual(result.returncode, 0, "synthetic chart render failed: " + result.stderr[-600:])
        return [doc for doc in yaml.safe_load_all(result.stdout) if doc]

    def test_with_the_executor_on_every_reference_is_required(self):
        for existing in (True, False):
            with self.subTest(existing_secret=existing):
                refs = token_refs(self.documents(render(existing=existing)))
                workloads = {where.split("/")[1] for where, _ in refs}
                self.assertTrue(any("code-executor" in name for name in workloads), workloads)
                self.assertTrue(any("backend" in name for name in workloads), workloads)
                for where, ref in refs:
                    self.assertIsNotNone(ref, where)
                    self.assertEqual(ref["key"], KEY, where)
                    if existing:
                        self.assertEqual(ref["name"], SECRET, where)
                    self.assertFalse(ref.get("optional", False), f"{where}: the token reference is optional")

    def test_the_chart_secret_carries_a_generated_token(self):
        docs = self.documents(render(existing=False))
        secrets = [d for d in docs if d["kind"] == "Secret" and KEY in (d.get("data") or {})]
        self.assertEqual(len(secrets), 1, "no chart Secret holds the token")

    def test_with_the_executor_off_nothing_requires_the_token(self):
        for where, ref in token_refs(self.documents(render(enabled=False))):
            self.assertTrue(ref.get("optional", False), f"{where}: requires a token for a disabled executor")

    def external_secrets(self, app):
        return [
            ("externalSecrets", {"enabled": True, "secretStoreRef": {"name": "synthetic-store",
                                                                    "kind": "ClusterSecretStore"},
                                 "secrets": {"app": app}}),
        ]

    def test_an_app_external_secret_that_maps_keys_one_by_one_must_map_the_token(self):
        data = {name: {"key": "futureagi/app", "property": name.lower()} for name in (
            "SECRET_KEY", "INTEGRATION_ENCRYPTION_KEY", "FI_API_SECRET_PEPPER", "AGENTCC_INTERNAL_API_KEY",
            "AGENTCC_ADMIN_TOKEN", "PROPERTY_CATALOG_API_PASSWORD", "PROPERTY_CATALOG_CONSUMER_PASSWORD",
            "AGENTCC_WEBHOOK_SECRET")}
        refused = render(json_settings=self.external_secrets({"data": data}))
        self.assertNotEqual(refused.returncode, 0, "an app ExternalSecret without the token rendered")
        self.assertIn(KEY, refused.stderr)
        self.assertIn("codeExecutor.enabled", refused.stderr)
        mapped = dict(data, **{KEY: {"key": "futureagi/app", "property": "code_executor_api_token"}})
        self.documents(render(json_settings=self.external_secrets({"data": mapped})))
        self.documents(render(json_settings=self.external_secrets(
            {"dataFrom": [{"extract": {"key": "futureagi/app"}}]})))
        self.documents(render(enabled=False, json_settings=self.external_secrets({"data": data})))

    def test_the_recipes_name_the_token(self):
        values = (CHART / "values.yaml").read_text()
        existing = next(line for line in values.splitlines() if "Existing Secret with the application keys" in line)
        self.assertIn(KEY, existing)
        for path in ("README.md", "UPGRADING.md", "templates/NOTES.txt", "examples/external-secrets.yaml",
                     "examples/gitops/argocd-application.yaml"):
            with self.subTest(path=path):
                self.assertIn(KEY, (CHART / path).read_text())


if __name__ == "__main__":
    unittest.main()
