"""The connectors runtime is opt-in, and Django learns its URL when it is on.

Offline `helm template` controls with the chart's own fixtures. Requires PyYAML.

    HELM=helm python3 deploy/helm/futureagi/hack/test_connectors_runtime_url.py
"""

import json
import os
import subprocess
import unittest
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parent.parent
FIXTURES = ("examples/bundled.yaml",)
URL_ENV = "AGENTCC_CONNECTORS_RUNTIME_URL"
RUNTIME = "futureagi-agentcc-connectors"
# Present on every pod built from the chart's Python environment.
PYTHON_MARKER = "AGENTCC_INTERNAL_URL"
WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Pod"}


def helm_template(values, fixtures=FIXTURES):
    command = [
        os.environ.get("HELM", "helm"),
        "template",
        "futureagi",
        str(CHART),
        "--namespace",
        "futureagi",
        "--set",
        "secrets.allowGeneratedKeysWithoutCluster=true",
    ]
    for fixture in fixtures:
        command.extend(["-f", str(CHART / fixture)])
    for path, value in values.items():
        command.extend(["--set-json", f"{path}={json.dumps(value)}"])
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        env=dict(os.environ, KUBECONFIG=os.devnull),
    )


def render(test, values):
    run = helm_template(values)
    test.assertEqual(run.returncode, 0, "the chart refused a render this test expects: " + run.stderr[-500:])
    return [doc for doc in yaml.safe_load_all(run.stdout) if doc]


def pod_env(docs):
    """(workload, container) -> {env name: value}, for every container."""
    found = {}
    for doc in docs:
        kind = doc.get("kind")
        if kind not in WORKLOADS:
            continue
        if kind == "Pod":
            spec = doc.get("spec") or {}
        elif kind == "CronJob":
            spec = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        else:
            spec = doc["spec"]["template"]["spec"]
        for container in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            env = {e["name"]: e.get("value") for e in container.get("env") or []}
            found[(f"{kind}/{doc['metadata']['name']}", container["name"])] = env
    return found


class ConnectorsRuntimeUrlTests(unittest.TestCase):
    def test_off_by_default_renders_nothing_and_no_url(self):
        docs = render(self, {})
        names = {(d["kind"], d["metadata"]["name"]) for d in docs}
        self.assertFalse(any(RUNTIME in name for _, name in names), "the runtime rendered while off")
        for key, env in pod_env(docs).items():
            self.assertNotIn(URL_ENV, env, f"{key} carries the runtime URL while the runtime is off")

    def test_enabled_renders_runtime_and_gives_python_pods_the_url(self):
        docs = render(self, {"agentccConnectors.enabled": True})
        kinds = {(d["kind"], d["metadata"]["name"]) for d in docs}
        self.assertIn(("Deployment", RUNTIME), kinds)
        self.assertIn(("Service", RUNTIME), kinds)
        expected = f"http://{RUNTIME}.futureagi.svc:8090"
        python_pods = {k: e for k, e in pod_env(docs).items() if PYTHON_MARKER in e}
        self.assertTrue(
            any(workload == "Deployment/futureagi-backend" for workload, _ in python_pods),
            "the backend was not found",
        )
        for key, env in python_pods.items():
            self.assertEqual(env.get(URL_ENV), expected, f"{key} does not get the runtime URL")

    def test_user_extra_env_still_wins(self):
        docs = render(
            self,
            {
                "agentccConnectors.enabled": True,
                "config.extraEnv": {URL_ENV: "https://runtime.example.test"},
            },
        )
        for key, env in pod_env(docs).items():
            if PYTHON_MARKER in env:
                self.assertEqual(env.get(URL_ENV), "https://runtime.example.test", key)

    def test_unknown_key_under_the_block_is_refused(self):
        run = helm_template({"agentccConnectors.enabled": True, "agentccConnectors.bogus": 1})
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("bogus", run.stderr)


if __name__ == "__main__":
    unittest.main()
