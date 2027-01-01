"""Verify the Helm chart ships a post-upgrade hook Job for deferred backfills."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
CHART = REPO / "deploy" / "helm" / "futureagi"
UPGRADING = CHART / "UPGRADING.md"
# On pods that read API keys and credentials encrypted at rest.
LABEL = "futureagi.com/reads-sealed-keys"
COMMANDS = [
    "python manage.py reconcile_oss_upgrade_data --phase post-rollout",
    "python manage.py seal_org_api_keys --status --check",
]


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
                self.assertEqual(script_lines[-2:], COMMANDS)
                # Before them only the wait for the rollout, which leaves
                # without running a command when it does not pass.
                self.assertTrue(script_lines[0].startswith("if ! python -I - 780 "))
                self.assertEqual(script_lines[-4:-2], ["exit 0", "fi"])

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
        self.assertIn("bootstrap.waitForRollout", text)
        self.assertIn(LABEL, text)


# `python` in the Job's image: `manage.py` commands are written to a log; the
# script on stdin runs with a clock that never waits and a DNS that answers
# FAKE_DNS, one {name: [addresses]} for each check, the last one from then on.
FAKE_PYTHON = """\
import json, os, socket, sys, time

if sys.argv[1] == "manage.py":
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(" ".join(sys.argv[1:]) + "\\n")
    sys.exit(0)
answers = json.loads(os.environ["FAKE_DNS"])
clock = [0.0]


def sleep(seconds):
    clock[0] += seconds
    if len(answers) > 1:
        answers.pop(0)


def getaddrinfo(name, *args, **kwargs):
    if not answers[0].get(name):
        raise socket.gaierror("no such name")
    return [(2, 1, 6, "", (ip, 0)) for ip in answers[0][name] for _ in range(2)]


time.sleep, time.monotonic = sleep, lambda: clock[0]
socket.getaddrinfo = getaddrinfo
code = sys.stdin.read()
sys.argv = sys.argv[2:]
exec(compile(code, "wait_for_rollout.py", "exec"), {"__name__": "__main__"})
"""


@unittest.skipIf(shutil.which("helm") is None, "helm binary not installed")
class RolloutGateTests(unittest.TestCase):
    """The post-upgrade Job encrypts nothing while a pod of an earlier release,
    which cannot read encrypted API keys, is still there."""

    BUNDLED = ("-f", str(CHART / "examples" / "bundled.yaml"))

    def deployments(self, docs):
        return {
            d["metadata"]["labels"]["app.kubernetes.io/component"]: d["spec"]
            for d in docs
            if d["kind"] == "Deployment"
        }

    def services(self, docs):
        return {
            d["metadata"]["name"]: d["spec"]
            for d in docs
            if d["kind"] == "Service" and "-rollout-" in d["metadata"]["name"]
        }

    def script(self, docs):
        [job] = _post_upgrade_jobs(docs)
        return job["spec"]["template"]["spec"]["containers"][0]["args"][0]

    def waited_for(self, docs):
        """(the Service of this release's pods, {component: Service of its pods})."""
        words = shlex.split(self.script(docs).splitlines()[0])
        start = words.index("-") + 2
        end = next(i for i, word in enumerate(words) if word.startswith("<<"))
        return words[start], dict(w.split("=", 1) for w in words[start + 1 : end])

    def value_sets(self):
        queues = (
            "worker.queues[0].name=default",
            "worker.queues[1].name=a_very_long_queue_name_one",
            "worker.queues[2].name=a_very_long_queue_name_two",
        )
        sets = [arg for value in queues for arg in ("--set", value)]
        long_name = ("--set", "fullnameOverride=" + "f" * 40)
        yield "default", self.BUNDLED
        yield "queues", (*self.BUNDLED, *sets)
        yield "long names", (*self.BUNDLED, *sets, *long_name)
        yield (
            "everything",
            (
                "-f",
                str(CHART / "examples" / "external.yaml"),
                "-f",
                str(CHART / "ci" / "all-components.yaml"),
            ),
        )
        yield (
            "without some workers",
            (
                *self.BUNDLED,
                "--set",
                "worker.exactAggregation.enabled=false",
                "--set",
                "worker.allQueues.replicas=0",
            ),
        )

    def test_the_job_waits_for_every_component_that_reads_the_keys(self) -> None:
        key, value = LABEL, "true"
        for name, args in self.value_sets():
            with self.subTest(values=name):
                docs = _render(*args)
                labelled = {}
                for component, spec in self.deployments(docs).items():
                    self.assertNotIn(key, spec["selector"]["matchLabels"])
                    labels = spec["template"]["metadata"]["labels"]
                    reads = component in ("backend", "fi-collector") or (
                        component.split("-")[0] == "worker"
                    )
                    self.assertEqual(labels.get(key), value if reads else None)
                    if reads and spec.get("replicas") != 0:
                        labelled[component] = labels
                current, waited = self.waited_for(docs)
                self.assertEqual(set(waited), set(labelled))
                services = self.services(docs)
                self.assertEqual(set(services), {current, *waited.values()})
                self.assertEqual(len(services), len(waited) + 1)
                for service, spec in services.items():
                    self.assertLessEqual(len(service), 63)
                    self.assertEqual(spec["clusterIP"], "None")
                    self.assertIs(spec["publishNotReadyAddresses"], True)
                    self.assertIsInstance(spec["ports"][0]["targetPort"], int)
                self.assertEqual(services[current]["selector"][key], value)
                for component, labels in labelled.items():
                    self.assertLessEqual(
                        services[current]["selector"].items(), labels.items()
                    )
                    selector = services[waited[component]]["selector"]
                    self.assertNotIn(key, selector)
                    self.assertEqual(
                        selector,
                        self.deployments(docs)[component]["selector"]["matchLabels"],
                    )

    def test_the_wait_can_be_switched_off(self) -> None:
        docs = _render(*self.BUNDLED, "--set", "bootstrap.waitForRollout=false")
        self.assertEqual(self.services(docs), {})
        self.assertEqual(self.script(docs).splitlines(), COMMANDS)

    def test_the_wait_ends_before_the_jobs_deadline(self) -> None:
        for deadline, seconds in ((3600, 3300), (400, 100), (120, 60)):
            with self.subTest(deadline=deadline):
                docs = _render(
                    *self.BUNDLED,
                    "--set",
                    f"bootstrap.activeDeadlineSeconds={deadline}",
                )
                first = self.script(docs).splitlines()[0]
                self.assertTrue(first.startswith(f"if ! python -I - {seconds} "))

    def run_job(self, answers):
        """(exit code, output, manage.py commands) of the Job's own script."""
        docs = _render(*self.BUNDLED)
        current, waited = self.waited_for(docs)
        names = {"current": current, **waited}
        dns = [{names[key]: ips for key, ips in answer.items()} for answer in answers]
        with tempfile.TemporaryDirectory() as directory:
            shim, log = Path(directory, "python"), Path(directory, "log")
            shim.write_text(f"#!{sys.executable} -I\n{FAKE_PYTHON}")
            shim.chmod(0o755)
            log.touch()
            result = subprocess.run(
                ["sh", "-eu", "-c", self.script(docs)],
                env={
                    "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}",
                    "FAKE_DNS": json.dumps(dns),
                    "FAKE_LOG": str(log),
                },
                capture_output=True,
                text=True,
                timeout=120,
            )
            return result, log.read_text().splitlines()

    def answer(self, **changed):
        """Every component on one pod of this release, but for `changed`."""
        docs = _render(*self.BUNDLED)
        _, waited = self.waited_for(docs)
        answer = {name: [f"10.0.0.{i}"] for i, name in enumerate(sorted(waited), 1)}
        answer["current"] = [ip for ips in answer.values() for ip in ips]
        answer.update({key.replace("_", "-"): ips for key, ips in changed.items()})
        return answer

    COMMANDS_RUN = [command.removeprefix("python ") for command in COMMANDS]

    def test_it_encrypts_once_every_pod_runs_this_release(self) -> None:
        rolled_out = self.answer()
        for name, answers in {
            "at once": [rolled_out],
            "after the earlier pods left": [
                self.answer(backend=["10.0.0.1", "10.9.9.9"]),
                self.answer(fi_collector=["10.9.9.8"]),
                self.answer(worker=[]),
                rolled_out,
            ],
        }.items():
            with self.subTest(case=name):
                result, commands = self.run_job(answers)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(commands, self.COMMANDS_RUN)
                self.assertIn("Every pod runs this release.", result.stdout)

    def test_with_an_earlier_pod_left_it_encrypts_nothing_and_succeeds(self) -> None:
        for component, answer in {
            "backend": self.answer(backend=["10.0.0.1", "10.9.9.9"]),
            "fi-collector": self.answer(fi_collector=["10.9.9.8"]),
            "worker-sql-workbench": self.answer(worker_sql_workbench=[]),
            # Nothing of this release resolves.
            "worker": self.answer(current=[]),
        }.items():
            with self.subTest(component=component):
                result, commands = self.run_job([answer])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(commands, [])
                self.assertIn("Still not rolled out: ", result.stdout)
                self.assertIn(component, result.stdout)
                self.assertIn("WARNING: ", result.stdout)


if __name__ == "__main__":
    unittest.main()
