import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("insights_release", Path(__file__).with_name("release-insights-agent.py"))
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)
# The shared dispatch/wait code looks its helpers up on this module object.
core = agent.core
SHA = "a" * 40
TOOLING = "c" * 40
DIGEST = "sha256:" + "b" * 64
VERSION = "v1.2.3"
TITLE = "insights-release v1.2.3 123-1"
RECEIPT = {"schema_version": 1, "version": VERSION, "source_sha": SHA, "tooling_sha": TOOLING,
           "image": agent.IMAGE + ":" + VERSION, "digest": DIGEST}
RELEASE = {"tag_name": "platform/" + VERSION, "draft": False,
           "prerelease": False, "body": json.dumps(RECEIPT)}


class ReleaseTests(unittest.TestCase):
    def release(self, **kwargs):
        return agent.release_agent(VERSION, retry_only=kwargs.get("retry_only", False),
                                   source_ref="main", request_id="123-1")

    def test_targets_the_agent_repo_not_the_worker(self):
        self.assertEqual(agent.REPO, "future-agi/omega-insights-agent")
        self.assertEqual(agent.IMAGE, "futureagi/omega-insights-agent")
        self.assertEqual(agent.AGENT.ref_env, "INSIGHTS_AGENT_RELEASE_REF")
        self.assertEqual(core.WORKER.repo, "future-agi/omega-error-feed-worker")
        with patch.object(core.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as run:
            core.api("releases/tags/x", target=agent.AGENT)
            self.assertEqual(run.call_args.args[0][2], "repos/future-agi/omega-insights-agent/releases/tags/x")

    def test_retry_reuses_receipt_without_dispatch(self):
        with patch.object(core, "api", return_value=RELEASE) as api:
            self.assertEqual(self.release(retry_only=True), RECEIPT)
            self.assertEqual(api.call_count, 1)
            self.assertIs(api.call_args.kwargs["target"], agent.AGENT)

    def test_retry_without_receipt_fails_without_building(self):
        with patch.object(core, "api", return_value=None) as api:
            with self.assertRaisesRegex(RuntimeError, "No verified Insights agent image"):
                self.release(retry_only=True)
            self.assertEqual(api.call_count, 1)

    def test_dispatch_waits_for_matching_run_not_unrelated_success(self):
        completed = {"id": 2, "display_title": TITLE,
                     "status": "completed", "conclusion": "success", "html_url": "run"}
        unrelated = {**completed, "display_title": "insights-release v1.2.3 999-1"}
        worker_run = {**completed, "display_title": "worker-release v1.2.3 123-1"}
        with patch.object(core, "api", side_effect=[None, {"sha": SHA}, None,
                          {"workflow_runs": [unrelated, worker_run]}, {"workflow_runs": [completed]},
                          RELEASE]) as api, \
                patch.object(core.time, "sleep") as sleep:
            self.assertEqual(self.release(), RECEIPT)
            dispatch = api.call_args_list[2]
            self.assertEqual(dispatch.args[0], "dispatches")
            self.assertEqual(dispatch.args[1]["event_type"], "platform-release")
            self.assertEqual(dispatch.args[1]["client_payload"],
                             {"version": VERSION, "source_sha": SHA, "request_id": "123-1"})
            sleep.assert_called_once_with(15)
            # Every lookup, the dispatch, the run poll and the receipt fetch go to the agent repo.
            for call in api.call_args_list:
                self.assertIs(call.kwargs.get("target"), agent.AGENT)

    def test_failed_or_cancelled_run_never_passes(self):
        for conclusion in ["failure", "cancelled", "timed_out"]:
            with self.subTest(conclusion=conclusion), patch.object(core, "api", side_effect=[
                None, {"sha": SHA}, None, {"workflow_runs": [{"id": 1,
                "display_title": TITLE, "status": "completed",
                "conclusion": conclusion, "html_url": "run"}]}]):
                with self.assertRaisesRegex(RuntimeError, "Insights agent build"):
                    self.release()

    def test_timeout_publishes_nothing(self):
        # The agent's own release job may take 35 minutes: wait as long as the worker does.
        with patch.object(core, "api", side_effect=[None, {"sha": SHA}, None]), \
                patch.object(core.time, "monotonic", side_effect=[0, 2401]):
            with self.assertRaisesRegex(TimeoutError, "not bumped"):
                self.release()

    def test_hostile_version_and_missing_source_rejected(self):
        with patch.object(core, "api", return_value=None) as api:
            for version in ["", "v1.2.3\ninjected=x", "v1.2.3-dev", "v1.2.3-rc.1", "$(echo bad)"]:
                with self.assertRaises(ValueError):
                    agent.release_agent(version, retry_only=False, source_ref="main", request_id="1-1")
            api.assert_not_called()
            with self.assertRaisesRegex(ValueError, "INSIGHTS_AGENT_RELEASE_REF"):
                agent.release_agent(VERSION, retry_only=False, source_ref="", request_id="1-1")
            self.assertEqual(api.call_count, 1)

    def test_receipt_must_match_version_source_image_digest_and_tooling(self):
        for key, value in [("version", "v9.0.0"), ("source_sha", "d" * 40),
                           ("image", "futureagi/omega-error-feed-worker:v1.2.3"), ("digest", "unknown"),
                           ("tooling_sha", "short"), ("schema_version", 2)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                agent.validate_receipt({**RELEASE, "body": json.dumps({**RECEIPT, key: value})}, VERSION, SHA)
        missing = {k: v for k, v in RECEIPT.items() if k != "tooling_sha"}
        with self.assertRaises(ValueError):
            agent.validate_receipt({**RELEASE, "body": json.dumps(missing)}, VERSION)
        for field in ["draft", "prerelease"]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                agent.validate_receipt({**RELEASE, field: True}, VERSION)
        with self.assertRaises(ValueError):
            agent.validate_receipt({**RELEASE, "tag_name": VERSION}, VERSION)
        self.assertEqual(agent.validate_receipt(RELEASE, VERSION, SHA), RECEIPT)

    def test_worker_receipt_does_not_need_tooling_sha(self):
        worker = {**RECEIPT, "image": core.IMAGE + ":" + VERSION}
        del worker["tooling_sha"]
        self.assertEqual(core.validate_receipt({**RELEASE, "body": json.dumps(worker)}, VERSION), worker)

    def test_only_explicit_404_means_absent(self):
        for status in [403, 429, 500]:
            with patch.object(core.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", f"(HTTP {status})")):
                with self.assertRaisesRegex(RuntimeError, "Insights agent GitHub API"):
                    core.api("releases/tags/test", missing_ok=True, target=agent.AGENT)
        with patch.object(core.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "(HTTP 404)")):
            self.assertIsNone(core.api("releases/tags/test", missing_ok=True, target=agent.AGENT))

    def test_main_reads_the_agent_variable_and_writes_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            # A tag push (not a dispatch retry), so the release ref is read from the agent's variable.
            env = {"VERSION": VERSION, "GITHUB_EVENT_NAME": "push",
                   "RELEASE_REQUEST_ID": "123-1", "GITHUB_OUTPUT": str(output),
                   "INSIGHTS_AGENT_RELEASE_REF": "release/agent-ref"}
            completed = {"id": 2, "display_title": TITLE,
                         "status": "completed", "conclusion": "success", "html_url": "run"}
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(core, "api", side_effect=[None, {"sha": SHA}, None,
                                 {"workflow_runs": [completed]}, RELEASE]) as api, \
                    patch.object(core.time, "sleep"), \
                    patch("sys.stdout", new_callable=io.StringIO):
                core.main(agent.AGENT)
            self.assertEqual(api.call_args_list[1].args[0], "commits/release%2Fagent-ref")
            self.assertEqual(output.read_text(), f"digest={DIGEST}\nsource_sha={SHA}\n")


class RegionTests(unittest.TestCase):
    """bump-deployment's per-region decision for the insightsAgent block."""

    def action(self, enabled, digest=DIGEST, source_sha=SHA, agent_type="!!map", image_type="!!map"):
        return agent.region_action(agent_type, image_type, enabled, digest, source_sha)

    def test_region_without_the_block_is_skipped(self):
        for enabled in ("null", "true", "false"):
            with self.subTest(enabled=enabled):
                self.assertEqual(self.action(enabled, agent_type="!!null", image_type="!!null"), "skip")
                self.assertEqual(self.action(enabled, "", "", agent_type="!!null", image_type="!!null"), "skip")

    def test_verified_image_is_pinned_enabled_or_not(self):
        for enabled in ("true", "false"):
            with self.subTest(enabled=enabled):
                self.assertEqual(self.action(enabled), "pin")

    def test_disabled_region_without_a_receipt_only_warns(self):
        # A failed or timed-out agent release leaves the outputs empty.
        self.assertEqual(self.action("false", "", ""), "warn")
        self.assertEqual(self.action("false", "", "", image_type="!!null"), "warn")

    def test_enabled_region_without_a_receipt_fails(self):
        # The gate is on (this runs only then) and the agent release failed or
        # timed out: the enabled region is never bumped past an unbuilt agent.
        with self.assertRaisesRegex(ValueError, "no verified agent image"):
            self.action("true", "", "")

    def test_enabled_region_with_a_malformed_image_block_still_fails(self):
        with self.assertRaisesRegex(ValueError, "not a mapping"):
            self.action("true", image_type="!!null")
        with self.assertRaisesRegex(ValueError, "not a mapping"):
            self.action("true", "", "", image_type="!!str")

    def test_malformed_inputs_fail_closed(self):
        for kwargs in ({"enabled": "null"}, {"enabled": ""}, {"enabled": "yes"}, {"enabled": "True"},
                       {"enabled": "false", "agent_type": "!!str"}, {"enabled": "false", "agent_type": ""},
                       {"enabled": "false", "digest": "sha256:short"},
                       {"enabled": "false", "source_sha": ""},
                       {"enabled": "false", "digest": ""}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                self.action(**kwargs)

    def test_cli_prints_the_action_and_refuses_with_a_nonzero_exit(self):
        cases = [
            (["!!map", "!!map", "true"], {"INSIGHTS_DIGEST": DIGEST, "INSIGHTS_SOURCE_SHA": SHA}, 0, "pin\n"),
            (["!!map", "!!map", "false"], {}, 0, "warn\n"),
            (["!!null", "!!null", "null"], {}, 0, "skip\n"),
            (["!!map", "!!map", "true"], {}, 1, ""),
            (["!!map", "!!null", "true"], {}, 1, ""),
            (["!!str", "!!map", "false"], {}, 1, ""),
            (["!!map", "!!map", "true"], {"INSIGHTS_DIGEST": "sha256:short", "INSIGHTS_SOURCE_SHA": SHA}, 1, ""),
            (["!!map", "!!map"], {}, 2, ""),
        ]
        for args, env, code, printed in cases:
            with self.subTest(args=args, env=env), patch.dict(os.environ, env, clear=True), \
                    patch("sys.stdout", new_callable=io.StringIO) as out, \
                    patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(agent.region_main(args), code)
                self.assertEqual(out.getvalue(), printed)


if __name__ == "__main__":
    unittest.main()
