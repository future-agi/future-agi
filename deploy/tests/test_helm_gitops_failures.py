"""Failure-reporting regressions with external systems replaced, not qualification."""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack, redirect_stdout, suppress
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from types import ModuleType
from unittest import mock

from deploy.tests.helm_gitops import acceptance, browser

REFLECTOR_WARNING = "W1208 12:34:56.123456      42 reflector.go:561] watch ended"


class GitOpsFailureTests(unittest.TestCase):
    def fixture(self):
        temporary = tempfile.TemporaryDirectory(prefix="gitops-failure-test-")
        self.addCleanup(temporary.cleanup)
        fixture = acceptance.Fixture("argo", "test", Path(temporary.name) / "evidence")

        def remove_work():
            with suppress(FileNotFoundError):
                shutil.rmtree(fixture.work)

        self.addCleanup(remove_work)
        return fixture

    def no_external_steps(
        self, fixture: acceptance.Fixture, *, start: Callable[[], None] | None = None
    ) -> ExitStack:
        fixture.artifacts = {"a": {"marker": "a"}}
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(fixture, "start", side_effect=start))
        for name in (
            "select",
            "successful",
            "witnesses",
            "browser",
            "permissions",
            "pinned_digest_ignores_moved_tag",
            "missing_digest",
            "failed_bootstrap",
            "untrusted_source",
            "image_only_rollback",
        ):
            stack.enter_context(mock.patch.object(fixture, name))
        return stack

    def controller_install_steps(
        self,
        fixture: acceptance.Fixture,
        *wait_errors: str | TimeoutExpired,
        manifest: bytes = b"fixture manifest",
        apply_error: str = "",
    ) -> mock.Mock:
        stack = self.no_external_steps(fixture, start=fixture.install_controller)
        fixture.cluster_attempted = True
        fixture.controller_ref = "registry.example.invalid/chart"
        pin = acceptance.PINS[fixture.controller]
        digest = acceptance.sha(b"fixture manifest")
        stack.enter_context(mock.patch.dict(pin, sha256=digest))
        request = acceptance.urllib.request
        stack.enter_context(
            mock.patch.object(request, "urlopen", return_value=io.BytesIO(manifest))
        )
        outcomes = iter(wait_errors)
        manifest_path = str(fixture.work / f"{fixture.controller}-install.yaml")

        def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
            if "wait" in argv or "rollout" in argv:
                error = next(outcomes)
                if isinstance(error, TimeoutExpired):
                    raise error
                return CompletedProcess(argv, int(bool(error)), "", error)
            if apply_error and "apply" in argv and manifest_path in argv:
                return CompletedProcess(argv, 1, "", apply_error)
            stdout = '{"items": []}' if argv[0] == "kubectl" and "get" in argv else ""
            if argv[3:7] == ["-n", "argocd", "get", "pods"]:
                stdout = '{"items": [{"metadata": {"name": "argocd-server-fixture"}}]}'
            return CompletedProcess(argv, 0, stdout, "")

        commands = mock.Mock(side_effect=run)
        stack.enter_context(mock.patch.object(acceptance.subprocess, "run", commands))
        return commands

    def test_argo_install_waits_for_each_resource_until_ready(self) -> None:
        condition = "timed out waiting for the condition"
        deployment_timeout = (
            "Warning: fixture notice\n"
            f"error: {condition} on deployments/argocd-redis\n"
            f"{condition} on deployments/argocd-server\n"
        )
        deployment = ["wait", "--all", "--for=condition=Available", "deployments"]
        statefulset = ["rollout", "status", "statefulset/argocd-application-controller"]
        for outcomes, expected in (
            (("", ""), [(deployment, 600), (statefulset, 600)]),
            (
                (deployment_timeout, "", ""),
                [(deployment, 600), (deployment, 300), (statefulset, 600)],
            ),
            (
                (f"{REFLECTOR_WARNING}\nerror: {condition}", "", ""),
                [(deployment, 600), (deployment, 300), (statefulset, 600)],
            ),
            (
                ("", f"error: {condition}", ""),
                [(deployment, 600), (statefulset, 600), (statefulset, 300)],
            ),
        ):
            with self.subTest(outcomes=outcomes):
                fixture = self.fixture()
                commands = self.controller_install_steps(fixture, *outcomes)
                with redirect_stdout(io.StringIO()):
                    self.assertTrue(fixture.exercise())
                calls = commands.call_args_list
                self.assertEqual(
                    [
                        (call.args[0][3:], call.kwargs["timeout"])
                        for call in calls
                        if "wait" in call.args[0] or "rollout" in call.args[0]
                    ],
                    [
                        (["-n", "argocd", *args, f"--timeout={seconds}s"], seconds + 30)
                        for args, seconds in expected
                    ],
                )
                manifest = str(fixture.work / "argo-install.yaml")
                self.assertEqual(sum(manifest in call.args[0] for call in calls), 1)

    def test_argo_readiness_timeout_is_reported_before_teardown(self) -> None:
        condition = "error: timed out waiting for the condition"
        redis = f"{condition} on deployments/argocd-redis"
        for outcomes, resource, detail in (
            ((condition, f"{REFLECTOR_WARNING}\n{redis}"), "deployments", redis),
            (
                ("", condition, condition),
                "statefulset/argocd-application-controller",
                condition,
            ),
            ((TimeoutExpired("kubectl", 630),), "deployments", "command timed out"),
        ):
            with self.subTest(outcomes=outcomes):
                fixture = self.fixture()
                commands = self.controller_install_steps(fixture, *outcomes)
                console = io.StringIO()
                with redirect_stdout(console):
                    self.assertFalse(fixture.exercise())
                summary = json.loads((fixture.output / "summary.json").read_text())
                self.assertEqual(summary["status"], "failed")
                self.assertEqual(summary["failure_category"], "infra_timeout")
                self.assertIn(resource, summary["error"])
                self.assertIn(detail, summary["error"])
                self.assertIn("FAIL infra_timeout:", console.getvalue())
                inventory = fixture.output / "controller-argocd-pods.json"
                pods = json.loads(inventory.read_text())["items"]
                names = [pod["metadata"]["name"] for pod in pods]
                self.assertIn("argocd-server-fixture", names)
                calls = [call.args[0] for call in commands.call_args_list]
                delete = ["kind", "delete", "cluster", "--name", fixture.cluster]
                before_delete = calls[: calls.index(delete)]
                kubectl = ["kubectl", "--context", fixture.context, "-n", "argocd"]
                for kind in ("pods", "events"):
                    self.assertIn([*kubectl, "get", kind, "-o", "json"], before_delete)
                waits = [cmd for cmd in calls if "wait" in cmd or "rollout" in cmd]
                self.assertEqual(len(waits), len(outcomes))
                fixture.select.assert_not_called()

    def test_other_install_errors_stop_at_first_wait(self) -> None:
        condition = "timed out waiting for the condition on deployments/controller"
        for controller, stderr in (
            ("argo", f"{condition}\nError from server (Forbidden)"),
            ("flux", condition),
        ):
            with self.subTest(controller=controller):
                fixture = self.fixture()
                fixture.controller = controller
                commands = self.controller_install_steps(fixture, stderr)
                with redirect_stdout(io.StringIO()):
                    self.assertFalse(fixture.exercise())
                summary = json.loads((fixture.output / "summary.json").read_text())
                self.assertIsNone(summary["failure_category"])
                self.assertIn(stderr.splitlines()[-1], summary["error"])
                waits = [c for c in commands.call_args_list if "wait" in c.args[0]]
                self.assertEqual(len(waits), 1)
                fixture.select.assert_not_called()

    def test_manifest_failures_stop_install_before_readiness(self) -> None:
        apply_error = "manifest apply refused"
        for manifest, error, applies in (
            (b"unexpected manifest", "controller manifest checksum mismatch", 0),
            (b"fixture manifest", apply_error, 1),
        ):
            with self.subTest(error=error):
                fixture = self.fixture()
                commands = self.controller_install_steps(
                    fixture, manifest=manifest, apply_error=apply_error
                )
                with redirect_stdout(io.StringIO()):
                    self.assertFalse(fixture.exercise())
                summary = json.loads((fixture.output / "summary.json").read_text())
                self.assertEqual(summary["status"], "failed")
                self.assertIn(error, summary["error"])
                self.assertIsNone(summary["failure_category"])
                acceptance.urllib.request.urlopen.assert_called_once()
                calls = [call.args[0] for call in commands.call_args_list]
                path = str(fixture.work / "argo-install.yaml")
                count = sum("apply" in cmd and path in cmd for cmd in calls)
                self.assertEqual(count, applies)
                waits = [cmd for cmd in calls if "wait" in cmd or "rollout" in cmd]
                self.assertEqual(waits, [])

    def test_application_timeout_keeps_its_own_error(self) -> None:
        fixture = self.fixture()
        fixture.artifacts["a"] = {"marker": "a", "digest": "requested-digest"}
        application = {"status": {"health": {"status": "Progressing"}}}
        console = io.StringIO()
        with (
            mock.patch.object(fixture, "start"),
            mock.patch.object(fixture, "select"),
            mock.patch.object(fixture, "get", return_value=application) as read,
            mock.patch.object(acceptance.time, "monotonic", side_effect=[0, 0, 1501]),
            mock.patch.object(acceptance.time, "sleep"),
            redirect_stdout(console),
        ):
            self.assertFalse(fixture.exercise())
        read.assert_called_once_with("application", "futureagi", "argocd")
        summary = json.loads((fixture.output / "summary.json").read_text())
        self.assertEqual(summary["status"], "failed")
        self.assertIn(
            "Argo current digest healthy a exceeded 1500 seconds", summary["error"]
        )
        self.assertIn("Progressing", summary["error"])
        self.assertIsNone(summary["failure_category"])
        self.assertNotIn("infra_timeout", console.getvalue())

    def test_controller_failure_collects_only_targeted_details(self):
        def status(name, ready):
            return {
                "name": name,
                "ready": ready,
                "restartCount": 0 if ready else 3,
                "image": "fixture/image:tag",
                "imageID": "fixture-image-id",
                "state": {"running": {}}
                if ready
                else {"waiting": {"reason": "CrashLoopBackOff"}},
            }

        def pod(name, ready, regular, init):
            return {
                "metadata": {"name": name},
                "spec": {
                    "containers": [
                        {"name": s["name"], "image": s["image"]} for s in regular
                    ],
                    "initContainers": [
                        {"name": s["name"], "image": s["image"]} for s in init
                    ],
                },
                "status": {
                    "phase": "Running",
                    "conditions": [{"type": "Ready", "status": str(ready)}],
                    "containerStatuses": regular,
                    "initContainerStatuses": init,
                },
            }

        pods = {
            "items": [
                pod(
                    "repo-server-pod",
                    False,
                    [status("server", False), status("sidecar", True)],
                    [],
                ),
                pod(
                    "redis-pod",
                    False,
                    [status("redis", False)],
                    [status("secret-init", False)],
                ),
                pod("healthy-pod", True, [status("healthy", True)], []),
            ]
        }
        for controller, namespace in (("argo", "argocd"), ("flux", "flux-system")):
            with self.subTest(controller=controller):
                fixture = self.fixture()
                fixture.controller = controller
                fixture.cluster_attempted = True
                self.no_external_steps(fixture)
                fixture.start.side_effect = RuntimeError("controller wait failed")
                commands = []

                def run(argv, commands=commands, namespace=namespace, **kwargs):
                    output = ""
                    if argv[0] == "kubectl":
                        args = argv[3:]
                        commands.append(args)
                        if "get" in args:
                            items = {"items": []}
                            if namespace in args:
                                if "pods" in args:
                                    items = pods
                                elif "events" in args:
                                    items = {
                                        "items": [
                                            {
                                                "reason": "FailedScheduling",
                                                "type": "Warning",
                                            }
                                        ]
                                    }
                            output = json.dumps(items)
                        elif "describe" in args:
                            output = "Events:\n  Warning  Readiness probe failed secret-canary\n"
                        elif "logs" in args:
                            output = "permission denied secret-canary\n"
                    return CompletedProcess(argv, 0, output, "")

                with (
                    mock.patch.object(fixture, "run", side_effect=run),
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertFalse(fixture.exercise())
                summary = json.loads((fixture.output / "summary.json").read_text())
                self.assertEqual(summary["error"], "controller wait failed")
                scoped = [cmd for cmd in commands if namespace in cmd]
                for kind in ("pods", "events"):
                    self.assertTrue(
                        any(
                            "get" in cmd and kind in cmd and "json" in cmd
                            for cmd in scoped
                        ),
                        f"missing {namespace} {kind} inventory: {commands}",
                    )
                details = [cmd for cmd in scoped if "describe" in cmd or "logs" in cmd]
                for name, container in (
                    ("repo-server-pod", "server"),
                    ("redis-pod", "secret-init"),
                ):
                    targeted = [
                        cmd
                        for cmd in details
                        if any(arg.split("/")[-1] == name for arg in cmd)
                    ]
                    self.assertTrue(any("describe" in cmd for cmd in targeted), name)
                    self.assertTrue(
                        any(
                            "logs" in cmd
                            and container in cmd
                            and "--tail 200" in " ".join(cmd).replace("=", " ")
                            for cmd in targeted
                        ),
                        (name, container),
                    )
                self.assertFalse(
                    any(
                        token in " ".join(cmd)
                        for cmd in details
                        for token in ("healthy-pod", "sidecar")
                    )
                )
                evidence = "\n".join(
                    p.read_text() for p in fixture.output.rglob("*") if p.is_file()
                )
                for marker in (
                    "CrashLoopBackOff",
                    "FailedScheduling",
                    "readiness probe failed",
                    "permission denied",
                ):
                    self.assertIn(marker, evidence)
                self.assertNotIn("secret-canary", evidence)

    def capture_inventories(self, pods, events, *, fixture=None, log_output=""):
        if fixture is None:
            fixture = self.fixture()

        def kubectl(*args, **kwargs):
            output = ""
            if args[2] == "get":
                output = json.dumps({"pods": pods, "events": events}[args[3]])
            elif args[2] == "logs":
                output = log_output
            return CompletedProcess(args, 0, output, "")

        with mock.patch.object(fixture, "kubectl", side_effect=kubectl) as commands:
            acceptance.capture_controller(fixture)
        return fixture.output, [call.args for call in commands.call_args_list]

    def test_capture_exception_preserves_original_error_and_deletes_cluster(self):
        fixture = self.fixture()
        fixture.cluster_attempted = True
        original = "controller wait failed"

        def run(argv, **kwargs):
            return CompletedProcess(argv, 0, "{}" if argv[0] == "kubectl" else "", "")

        with (
            mock.patch.object(fixture, "start", side_effect=RuntimeError(original)),
            mock.patch.object(
                acceptance,
                "capture_controller",
                side_effect=AttributeError("capture failed"),
            ),
            mock.patch.object(fixture, "run", side_effect=run) as commands,
            redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(fixture.exercise())
        self.assertEqual(
            json.loads((fixture.output / "summary.json").read_text())["error"], original
        )
        self.assertEqual(
            json.loads((fixture.output / "controller-capture-error.json").read_text()),
            "AttributeError",
        )
        self.assertIn(
            ["kind", "delete", "cluster", "--name", fixture.cluster],
            [call.args[0] for call in commands.call_args_list],
        )

    def test_messages_keep_signals_but_not_canaries(self):
        container = {
            "name": "server",
            "state": {"waiting": {"message": "denied secret-canary"}},
            "lastState": {"terminated": {"message": "OOMKilled secret-canary"}},
        }
        output, _ = self.capture_inventories(
            {
                "items": [
                    {
                        "metadata": {"name": "pod"},
                        "status": {"containerStatuses": [container]},
                    }
                ]
            },
            {"items": [{"message": "FailedScheduling secret-canary"}]},
        )
        event = json.loads((output / "controller-argocd-events.json").read_text())[
            "items"
        ][0]
        self.assertIn("FailedScheduling", event["signals"])
        pod = json.loads((output / "controller-argocd-pods.json").read_text())["items"][
            0
        ]
        status = pod["status"]["containerStatuses"][0]
        self.assertIn("denied", status["state"]["waiting"]["signals"])
        self.assertIn("OOMKilled", status["lastState"]["terminated"]["signals"])
        for artifact in output.rglob("*"):
            if artifact.is_file():
                self.assertNotIn("secret-canary", artifact.read_text(), str(artifact))

    def test_reason_canaries_never_reach_artifacts(self):
        status = {
            "conditions": [
                {"type": "Ready", "status": "False", "reason": "condition-canary"}
            ],
            "containerStatuses": [
                {
                    "name": "app",
                    "state": {"waiting": {"reason": "state-canary"}},
                    "lastState": {"terminated": {"reason": "previous-canary"}},
                }
            ],
        }
        output, _ = self.capture_inventories(
            {"items": [{"metadata": {"name": "pod"}, "status": status}]},
            {"items": [{"reason": "event-canary"}, {"reason": "FailedScheduling"}]},
        )
        evidence = "\n".join(p.read_text() for p in output.rglob("*") if p.is_file())
        self.assertIn("FailedScheduling", evidence)
        for source in ("event", "condition", "state", "previous"):
            with self.subTest(source=source):
                self.assertNotIn(f"{source}-canary", evidence)

    def unready_pods(self, *pairs):
        return {
            "items": [
                {
                    "metadata": {"name": pod},
                    "spec": {"containers": [{"name": container}]},
                }
                for pod, container in pairs
            ]
        }

    def assert_log_artifacts(self, output, pairs):
        # Identify the logs by their content, not by a particular filename encoding.
        documents = [json.loads(p.read_text()) for p in output.rglob("*.json")]
        logs = [
            json.dumps(doc)
            for doc in documents
            if "connection refused" in json.dumps(doc)
        ]
        self.assertEqual(len(logs), len(pairs))
        for pod, container in pairs:
            self.assertEqual(
                sum(
                    json.dumps(pod) in log and json.dumps(container) in log
                    for log in logs
                ),
                1,
                (pod, container),
            )

    def test_ambiguous_pod_container_pairs_keep_separate_logs(self):
        pairs = [("api-server", "side-car"), ("api", "server-side-car")]
        output, _ = self.capture_inventories(
            self.unready_pods(*pairs), {}, log_output="connection refused"
        )
        self.assert_log_artifacts(output, pairs)

    def test_long_valid_names_save_logs_and_do_not_interrupt_later_pods(self):
        pod = ".".join(["p" * 63] * 3 + ["p" * 61])
        self.assertEqual(len(pod), 253)
        pairs = [(pod, "c" * 63), ("next-pod", "later-container")]
        output, _ = self.capture_inventories(
            self.unready_pods(*pairs), {}, log_output="connection refused"
        )
        self.assert_log_artifacts(output, pairs)
        for path in output.rglob("*.json"):
            self.assertLessEqual(
                len(os.fsencode(path.name)), os.pathconf(path.parent, "PC_NAME_MAX")
            )

    def test_one_failed_save_does_not_abort_remaining_capture(self):
        fixture = self.fixture()
        save = fixture.save
        failures = []

        def fail_events(name, data):
            if name == "controller-argocd-events.json":
                failures.append(name)
                raise OSError("injected write failure")
            save(name, data)

        pairs = [("later-pod", "app")]
        with mock.patch.object(fixture, "save", side_effect=fail_events):
            output, _ = self.capture_inventories(
                self.unready_pods(*pairs),
                {},
                fixture=fixture,
                log_output="connection refused",
            )
        self.assertTrue(failures)
        self.assert_log_artifacts(output, pairs)
        inventory = json.loads((output / "controller-argocd-pods.json").read_text())
        self.assertEqual(
            [item["metadata"]["name"] for item in inventory["items"]], ["later-pod"]
        )

    def test_secret_event_does_not_save_object_name(self):
        output, _ = self.capture_inventories(
            {},
            {
                "items": [
                    {
                        "involvedObject": {
                            "kind": "Secret",
                            "name": "db-password-canary",
                        }
                    },
                    {"involvedObject": {"kind": "Pod", "name": "repo-server"}},
                ]
            },
        )
        path = output / "controller-argocd-events.json"
        events = json.loads(path.read_text())["items"]
        self.assertNotIn("db-password-canary", path.read_text())
        self.assertEqual(events[0]["involvedObject"], {"kind": "Secret"})
        self.assertEqual(events[1]["involvedObject"]["name"], "repo-server")

    def test_only_unsuccessfully_terminated_init_container_gets_logs(self):
        statuses = [
            {"name": name, "ready": False, "state": {"terminated": {"exitCode": code}}}
            for name, code in (("succeeded", 0), ("failed", 1))
        ]
        _, commands = self.capture_inventories(
            {
                "items": [
                    {
                        "metadata": {"name": "pod"},
                        "spec": {
                            "initContainers": [{"name": s["name"]} for s in statuses]
                        },
                        "status": {"initContainerStatuses": statuses},
                    }
                ]
            },
            {},
        )
        self.assertEqual(
            [cmd[cmd.index("-c") + 1] for cmd in commands if "logs" in cmd], ["failed"]
        )

    def test_429_signal_requires_whole_token(self):
        output, _ = self.capture_inventories(
            {},
            {
                "items": [
                    {"message": "2026-11-30T08:35:12.14290Z"},
                    {"message": "HTTP 429"},
                ]
            },
        )
        timestamp, rate_limit = json.loads(
            (output / "controller-argocd-events.json").read_text()
        )["items"]
        self.assertNotIn("429", timestamp["signals"])
        self.assertIn("429", rate_limit["signals"])

    def test_first_timeout_skips_subsequent_queries(self):
        fixture = self.fixture()
        with mock.patch.object(
            fixture, "kubectl", side_effect=TimeoutExpired("kubectl", 20)
        ) as commands:
            acceptance.capture_controller(fixture)
        self.assertEqual(len(commands.call_args_list), 1)
        self.assertIn("pods", commands.call_args.args)
        errors = json.loads(
            (fixture.output / "controller-argocd-errors.json").read_text()
        )
        self.assertTrue(
            any(
                "pods" in e["command"] and e["error"] == "TimeoutExpired"
                for e in errors
            )
        )
        self.assertTrue(
            any(
                "events" in e["command"] and e["error"] == "skipped after timeout"
                for e in errors
            )
        )

    def test_null_and_non_mapping_fields_preserve_partial_evidence(self):
        output, _ = self.capture_inventories(
            {
                "items": [
                    None,
                    {
                        "metadata": {"name": "odd-pod"},
                        "spec": None,
                        "status": {
                            "conditions": None,
                            "containerStatuses": [
                                False,
                                {
                                    "name": "app",
                                    "state": {"waiting": None},
                                    "lastState": None,
                                },
                            ],
                        },
                    },
                ]
            },
            {
                "items": [
                    False,
                    {"reason": "Scheduled", "involvedObject": None, "message": None},
                ]
            },
        )
        pods = json.loads((output / "controller-argocd-pods.json").read_text())["items"]
        self.assertEqual(pods[0]["metadata"]["name"], "odd-pod")
        self.assertEqual(pods[0]["status"]["containerStatuses"][0]["name"], "app")
        events = json.loads((output / "controller-argocd-events.json").read_text())[
            "items"
        ]
        self.assertIn("Scheduled", [e.get("reason") for e in events])

    def test_non_mapping_inventory_does_not_discard_other_inventory(self):
        output, _ = self.capture_inventories([], {"items": [{"reason": "Scheduled"}]})
        self.assertEqual(
            json.loads((output / "controller-argocd-pods.json").read_text())["items"],
            [],
        )
        self.assertEqual(
            json.loads((output / "controller-argocd-events.json").read_text())["items"][
                0
            ]["reason"],
            "Scheduled",
        )

    def test_empty_exception_messages_cannot_publish_passed_summary(self):
        for error in (AssertionError(), TimeoutError(), RuntimeError("failed")):
            with self.subTest(error=type(error).__name__):
                fixture = self.fixture()
                with (
                    mock.patch.object(fixture, "start", side_effect=error),
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertFalse(fixture.exercise())
                summary = json.loads((fixture.output / "summary.json").read_text())
                self.assertEqual(summary["status"], "failed")
                self.assertEqual(summary["error"], str(error))
                self.assertEqual(summary["checkpoints"], [])
                self.assertFalse(fixture.work.exists())

    def test_success_summary_matches_successful_return(self):
        fixture = self.fixture()
        self.no_external_steps(fixture)
        self.assertTrue(fixture.exercise())
        summary = json.loads((fixture.output / "summary.json").read_text())
        self.assertEqual(summary["status"], "passed")
        self.assertIsNone(summary["error"])
        self.assertFalse(fixture.work.exists())

    def test_cleanup_failure_cannot_publish_passed_summary(self):
        fixture = self.fixture()
        self.no_external_steps(fixture)
        with mock.patch.object(fixture, "cleanup", side_effect=RuntimeError()):
            self.assertFalse(fixture.exercise())
        summary = json.loads((fixture.output / "summary.json").read_text())
        self.assertEqual(summary["status"], "failed")
        self.assertIn("cleanup:", summary["error"])

    def test_timeout_redacts_console_and_summary_not_only_status_projection(self):
        fixture = self.fixture()
        secret = "synthetic-private-value"
        status = {
            "sync": {
                "status": "OutOfSync",
                "revision": "requested-digest",
                "comparedTo": {
                    "source": {"helm": {"valuesObject": {"password": secret}}}
                },
            },
            "history": [{"source": {"helm": {"values": secret}}}],
            "conditions": [
                {
                    "type": "Ready",
                    "status": "False",
                    "reason": "Failed",
                    "message": secret,
                }
            ],
        }
        console = io.StringIO()

        def wait():
            return fixture.wait(
                "controller readiness",
                lambda: {"status": status},
                lambda _: False,
                seconds=1,
            )

        with (
            mock.patch.object(fixture, "start", side_effect=wait),
            mock.patch.object(acceptance.time, "monotonic", side_effect=[0, 0, 2]),
            mock.patch.object(acceptance.time, "sleep"),
            redirect_stdout(console),
        ):
            self.assertFalse(fixture.exercise())
        summary = json.loads((fixture.output / "summary.json").read_text())
        self.assertEqual(summary["status"], "failed")
        for output in (console.getvalue(), json.dumps(summary)):
            self.assertNotIn(secret, output)
            self.assertNotIn("valuesObject", output)
            self.assertNotIn("history", output)
            self.assertIn("OutOfSync", output)
            self.assertIn("requested-digest", output)

    def test_timeout_does_not_echo_non_mapping_status(self):
        fixture = self.fixture()
        for document in (
            "synthetic-private-value",
            {"status": "synthetic-private-value"},
            None,
        ):
            with (
                self.subTest(document=document),
                mock.patch.object(acceptance.time, "monotonic", side_effect=[0, 0, 2]),
                mock.patch.object(acceptance.time, "sleep"),
            ):
                with self.assertRaises(acceptance.Refused) as caught:
                    fixture.wait(
                        "controller readiness",
                        lambda document=document: document,
                        lambda _: False,
                        seconds=1,
                    )
                self.assertNotIn("synthetic-private-value", str(caught.exception))
                self.assertTrue(str(caught.exception).endswith("last status={}"))


class BrowserFailureTests(unittest.TestCase):
    def run_failure(self, screenshot_error):
        temporary = tempfile.TemporaryDirectory(prefix="gitops-browser-failure-")
        self.addCleanup(temporary.cleanup)
        output = Path(temporary.name) / "browser.json"
        secret = "synthetic-private-value"
        page = mock.Mock()
        page.goto.side_effect = ValueError(secret)
        if screenshot_error:
            page.screenshot.side_effect = screenshot_error
        else:
            page.screenshot.side_effect = lambda *, path, **kwargs: Path(
                path
            ).write_bytes(b"synthetic image")
        browser_instance = mock.Mock()
        browser_instance.new_page.return_value = page
        manager = mock.MagicMock()
        manager.__enter__.return_value.chromium.launch.return_value = browser_instance
        # The CLI imports Playwright at its external boundary. Patch only that
        # dependency, scoped to this call; the failure handler itself is real.
        package = ModuleType("playwright")
        package.__path__ = []
        api = ModuleType("playwright.sync_api")
        api.expect = mock.Mock()
        api.sync_playwright = mock.Mock(return_value=manager)
        package.sync_api = api
        config = {
            "ui": "http://localhost:1",
            "api": "http://localhost:2",
            "output": str(output),
            "email": "review@example.test",
            "password": secret,
            "first_login": False,
        }
        with (
            mock.patch.dict(
                sys.modules, {"playwright": package, "playwright.sync_api": api}
            ),
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(config))),
        ):
            self.assertEqual(browser.main(), 1)
        result = json.loads(output.read_text())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_type"], "ValueError")
        self.assertEqual(result["stage"], "login form")
        self.assertNotIn(secret, json.dumps(result))
        self.assertTrue(result["frames"])
        browser_instance.close.assert_called_once_with()
        self.assertEqual(page.screenshot.call_count, 1)
        self.assertEqual(
            page.screenshot.call_args.kwargs["mask"], [page.locator.return_value]
        )
        return result, output

    def test_screenshot_failure_is_recorded_without_replacing_original_failure(self):
        result, output = self.run_failure(OSError("synthetic-private-value"))
        self.assertFalse(output.with_suffix(".png").exists())
        self.assertIn("screenshot", result)
        self.assertEqual(result["screenshot"]["status"], "failed")
        self.assertEqual(result["screenshot"]["error_type"], "OSError")
        self.assertTrue(result["screenshot"]["frames"])
        self.assertLessEqual(len(result["screenshot"]["frames"]), 6)

    def test_captured_failure_screenshot_does_not_turn_failure_into_success(self):
        result, output = self.run_failure(None)
        self.assertTrue(output.with_suffix(".png").is_file())
        self.assertEqual(result["screenshot"], {"status": "captured"})

    def test_error_details_keep_only_bounded_stack_locations(self):
        def fail(depth):
            if depth:
                return fail(depth - 1)
            raise RuntimeError("synthetic-private-value")

        try:
            fail(10)
        except RuntimeError as error:
            detail = browser.error_details(error)
        self.assertEqual(detail["error_type"], "RuntimeError")
        self.assertEqual(len(detail["frames"]), 6)
        self.assertNotIn("synthetic-private-value", json.dumps(detail))
        for frame in detail["frames"]:
            self.assertEqual(set(frame), {"file", "function", "line"})
            self.assertEqual(frame["file"], Path(__file__).name)
            self.assertIsInstance(frame["line"], int)
