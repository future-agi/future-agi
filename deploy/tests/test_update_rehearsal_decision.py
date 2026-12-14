"""When Update CI runs its two Real rehearsals (stdlib only)."""

import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/update-rehearsal-decision.sh"
WORKFLOW = ROOT / ".github/workflows/update-ci.yml"
QUIET = {"LABELLED": "false", "TOOLING_CHANGED": "false", "BUILT_CHANGED": "false"}


def decide(event, **env):
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={"PATH": "/usr/bin:/bin", "EVENT_NAME": event, **env},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return result.returncode
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


BOTH = {"upgrade": "true", "abc": "true"}
NEITHER = {"upgrade": "false", "abc": "false"}


class RehearsalDecisionTest(unittest.TestCase):
    def test_scheduled_and_dispatched_runs_always_rehearse(self):
        # The nightly is the gate that keeps these rehearsals mandatory.
        self.assertEqual(decide("schedule"), BOTH)
        self.assertEqual(decide("workflow_dispatch"), BOTH)

    def test_a_main_push_and_a_merge_group_never_rehearse(self):
        # Update CI has no merge_group trigger; the script still says neither.
        loud = {
            "LABELLED": "true",
            "TOOLING_CHANGED": "true",
            "BUILT_CHANGED": "true",
            "BASE_REF": "main",
        }
        self.assertEqual(decide("push", **loud), NEITHER)
        self.assertEqual(decide("merge_group", **loud), NEITHER)
        self.assertEqual(decide("push", BASE_REF="dev"), BOTH)

    def test_an_ordinary_pull_request_does_not_rehearse(self):
        self.assertEqual(decide("pull_request", BASE_REF="dev", **QUIET), NEITHER)
        self.assertEqual(
            decide("pull_request", BASE_REF="feat/stacked", **QUIET), NEITHER
        )

    def test_a_release_a_label_or_a_tooling_change_runs_both(self):
        self.assertEqual(decide("pull_request", BASE_REF="main", **QUIET), BOTH)
        self.assertEqual(
            decide("pull_request", BASE_REF="dev", **{**QUIET, "LABELLED": "true"}),
            BOTH,
        )
        self.assertEqual(
            decide(
                "pull_request", BASE_REF="dev", **{**QUIET, "TOOLING_CHANGED": "true"}
            ),
            BOTH,
        )

    def test_a_build_change_runs_the_upgrade_from_the_latest_release_only(self):
        self.assertEqual(
            decide(
                "pull_request", BASE_REF="dev", **{**QUIET, "BUILT_CHANGED": "true"}
            ),
            {"upgrade": "true", "abc": "false"},
        )

    def test_a_rollup_runs_neither_unless_labelled(self):
        # Nothing reads a rollup's Update CI; each member rehearsed on its own
        # pull request, and the push to dev rehearses the combined state.
        for extra in (
            {},
            {"TOOLING_CHANGED": "true"},
            {"BUILT_CHANGED": "true"},
            {"TOOLING_CHANGED": "true", "BUILT_CHANGED": "true"},
        ):
            self.assertEqual(
                decide("pull_request", BASE_REF="dev", ROLLUP="true", **{**QUIET, **extra}),
                NEITHER,
                extra,
            )
            self.assertEqual(
                decide(
                    "pull_request",
                    BASE_REF="dev",
                    ROLLUP="true",
                    **{**QUIET, **extra, "LABELLED": "true"},
                ),
                BOTH,
                extra,
            )
        # Unset, empty or false decides as before; anything else fails.
        loud = {**QUIET, "TOOLING_CHANGED": "true"}
        for value in (None, "", "false"):
            env = {} if value is None else {"ROLLUP": value}
            self.assertEqual(decide("pull_request", BASE_REF="dev", **env, **loud), BOTH, value)
        for value in ("TRUE", "1", "yes"):
            self.assertEqual(
                decide("pull_request", BASE_REF="dev", ROLLUP=value, **loud), 1, value
            )
        # Never outside a pull request.
        self.assertEqual(decide("push", BASE_REF="dev", ROLLUP="true"), BOTH)
        self.assertEqual(decide("schedule", ROLLUP="true"), BOTH)

    def test_the_workflow_marks_a_rollup_as_the_train_does(self):
        # admin-pr-approval.yml's test: the train App authored it, and only
        # that App may write chore/devflow-train-* branches. Never a title.
        changes = WORKFLOW.read_text().split("\n  changes:\n", 1)[1]
        self.assertIn(
            "          ROLLUP: ${{ github.event_name == 'pull_request' && github.event.pull_request.user.type == 'Bot' && github.event.pull_request.user.login == 'futureagi-devflow-train[bot]' && startsWith(github.head_ref, 'chore/devflow-train-') }}\n",
            changes.split("\n  safety:\n", 1)[0],
        )
        approval = (ROOT / ".github/workflows/admin-pr-approval.yml").read_text()
        self.assertIn(
            "github.event.pull_request.user.type == 'Bot' && github.event.pull_request.user.login == 'futureagi-devflow-train[bot]'",
            approval,
        )

    def test_a_pull_request_with_an_unknown_input_fails_instead_of_skipping(self):
        # The job then fails, and the workflow runs both rehearsals.
        for name in QUIET:
            for value in ("", "yes"):
                self.assertEqual(
                    decide("pull_request", BASE_REF="dev", **{**QUIET, name: value}),
                    1,
                    name,
                )
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            check=False,
            timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)


class ProvenReleaseMetadataTest(unittest.TestCase):
    """PROVEN comes from scripts/update-rehearsal-proven.sh in the changes job."""

    def test_a_proven_pull_request_into_main_runs_neither(self):
        self.assertEqual(
            decide(
                "pull_request", BASE_REF="main", PROVEN="true", PROVEN_RUN="42", **QUIET
            ),
            NEITHER,
        )
        # The planner flags a Chart.yaml version bump as built; the proof
        # already covers what the rehearsals would build.
        loud = {**QUIET, "TOOLING_CHANGED": "true", "BUILT_CHANGED": "true"}
        self.assertEqual(
            decide("pull_request", BASE_REF="main", PROVEN="true", **loud), NEITHER
        )

    def test_the_label_still_runs_both_on_a_proven_pull_request(self):
        self.assertEqual(
            decide(
                "pull_request",
                BASE_REF="main",
                PROVEN="true",
                **{**QUIET, "LABELLED": "true"},
            ),
            BOTH,
        )

    def test_without_a_proof_a_pull_request_into_main_runs_both(self):
        # Older workflows do not pass PROVEN at all; an empty value is the same.
        self.assertEqual(decide("pull_request", BASE_REF="main", **QUIET), BOTH)
        for value in ("false", ""):
            self.assertEqual(
                decide("pull_request", BASE_REF="main", PROVEN=value, **QUIET),
                BOTH,
                value,
            )

    def test_an_unknown_proven_value_fails_instead_of_skipping(self):
        for base in ("main", "dev"):
            for value in ("bogus", "TRUE", "1", "true "):
                self.assertEqual(
                    decide("pull_request", BASE_REF=base, PROVEN=value, **QUIET),
                    1,
                    (base, value),
                )

    def test_proven_changes_nothing_outside_a_pull_request_into_main(self):
        self.assertEqual(
            decide("pull_request", BASE_REF="dev", PROVEN="true", **QUIET), NEITHER
        )
        self.assertEqual(
            decide(
                "pull_request",
                BASE_REF="dev",
                PROVEN="true",
                **{**QUIET, "TOOLING_CHANGED": "true"},
            ),
            BOTH,
        )
        self.assertEqual(
            decide(
                "pull_request",
                BASE_REF="dev",
                PROVEN="true",
                **{**QUIET, "BUILT_CHANGED": "true"},
            ),
            {"upgrade": "true", "abc": "false"},
        )
        for value in ("true", "bogus"):
            self.assertEqual(decide("schedule", PROVEN=value), BOTH, value)
            self.assertEqual(decide("workflow_dispatch", PROVEN=value), BOTH, value)
            self.assertEqual(decide("push", BASE_REF="dev", PROVEN=value), BOTH, value)
            self.assertEqual(
                decide("push", BASE_REF="main", PROVEN=value), NEITHER, value
            )
            self.assertEqual(
                decide("merge_group", BASE_REF="main", PROVEN=value), NEITHER, value
            )

    def test_the_proof_run_id_only_appears_in_the_reason_when_it_is_digits(self):
        def reason(run):
            result = subprocess.run(
                ["bash", str(SCRIPT)],
                env={
                    "PATH": "/usr/bin:/bin",
                    "EVENT_NAME": "pull_request",
                    "BASE_REF": "main",
                    "PROVEN": "true",
                    "PROVEN_RUN": run,
                    **QUIET,
                },
                capture_output=True,
                check=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.stdout, "upgrade=false\nabc=false\n")
            return result.stderr

        self.assertIn("proven by run 9876543210 for this tree", reason("9876543210"))
        for run in ("", "12a", "1 2", "-1", "1" * 21):
            text = reason(run)
            self.assertIn("proven by an earlier run for this tree", text, run)
            self.assertNotIn("proven by run", text, run)


class DraftPullRequestTest(unittest.TestCase):
    """DRAFT comes from the changes job's decide step. A draft pull request
    into any base but main runs neither Real rehearsal unless it has the
    label; marking it ready for review starts a run that decides again. The
    Real jobs' own conditions carry no draft term."""

    def test_a_draft_skips_what_tooling_or_a_build_change_would_run(self):
        for base in ("dev", "feat/stacked"):
            for name in ("TOOLING_CHANGED", "BUILT_CHANGED"):
                self.assertEqual(
                    decide(
                        "pull_request", BASE_REF=base, DRAFT="true", **{**QUIET, name: "true"}
                    ),
                    NEITHER,
                    (base, name),
                )
            self.assertEqual(
                decide(
                    "pull_request",
                    BASE_REF=base,
                    DRAFT="true",
                    **{**QUIET, "TOOLING_CHANGED": "true", "BUILT_CHANGED": "true"},
                ),
                NEITHER,
                base,
            )
            self.assertEqual(
                decide("pull_request", BASE_REF=base, DRAFT="true", **QUIET), NEITHER
            )

    def test_the_label_still_runs_both_on_a_draft(self):
        for extra in ({}, {"TOOLING_CHANGED": "true"}, {"BUILT_CHANGED": "true"}):
            self.assertEqual(
                decide(
                    "pull_request",
                    BASE_REF="dev",
                    DRAFT="true",
                    **{**QUIET, "LABELLED": "true", **extra},
                ),
                BOTH,
                extra,
            )

    def test_a_draft_into_main_is_judged_as_before(self):
        self.assertEqual(
            decide("pull_request", BASE_REF="main", DRAFT="true", **QUIET), BOTH
        )
        self.assertEqual(
            decide(
                "pull_request",
                BASE_REF="main",
                DRAFT="true",
                PROVEN="true",
                PROVEN_RUN="42",
                **QUIET,
            ),
            NEITHER,
        )
        self.assertEqual(
            decide(
                "pull_request",
                BASE_REF="main",
                DRAFT="true",
                PROVEN="true",
                **{**QUIET, "LABELLED": "true"},
            ),
            BOTH,
        )

    def test_not_a_draft_unset_or_empty_decides_as_before(self):
        for draft in ({}, {"DRAFT": "false"}, {"DRAFT": ""}):
            self.assertEqual(
                decide(
                    "pull_request",
                    BASE_REF="dev",
                    **draft,
                    **{**QUIET, "TOOLING_CHANGED": "true"},
                ),
                BOTH,
                draft,
            )
            self.assertEqual(
                decide(
                    "pull_request",
                    BASE_REF="dev",
                    **draft,
                    **{**QUIET, "BUILT_CHANGED": "true"},
                ),
                {"upgrade": "true", "abc": "false"},
                draft,
            )
            self.assertEqual(
                decide("pull_request", BASE_REF="dev", **draft, **QUIET), NEITHER, draft
            )

    def test_an_unknown_draft_value_fails_instead_of_skipping(self):
        for base in ("main", "dev"):
            for value in ("bogus", "TRUE", "1", "true ", "null"):
                self.assertEqual(
                    decide("pull_request", BASE_REF=base, DRAFT=value, **QUIET),
                    1,
                    (base, value),
                )

    def test_draft_changes_nothing_outside_a_pull_request(self):
        for value in ("true", "bogus"):
            self.assertEqual(decide("schedule", DRAFT=value), BOTH, value)
            self.assertEqual(decide("workflow_dispatch", DRAFT=value), BOTH, value)
            self.assertEqual(decide("push", BASE_REF="dev", DRAFT=value), BOTH, value)
            self.assertEqual(
                decide("push", BASE_REF="main", DRAFT=value), NEITHER, value
            )
            self.assertEqual(
                decide("merge_group", BASE_REF="dev", DRAFT=value), NEITHER, value
            )

    def test_the_reason_says_how_to_run_them(self):
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            env={
                "PATH": "/usr/bin:/bin",
                "EVENT_NAME": "pull_request",
                "BASE_REF": "dev",
                "DRAFT": "true",
                **{**QUIET, "TOOLING_CHANGED": "true"},
            },
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.stdout, "upgrade=false\nabc=false\n")
        self.assertIn(
            "(draft pull request; mark it ready for review to run the Real"
            " rehearsals, or add the update-rehearsal label)",
            result.stderr,
        )

    def test_the_workflow_passes_draft_and_starts_on_ready_for_review(self):
        text = WORKFLOW.read_text()
        changes = text.split("\n  changes:\n", 1)[1].split("\n  safety:\n", 1)[0]
        decide_step = changes.split("\n      - id: decide\n", 1)[1].split(
            "\n      - ", 1
        )[0]
        env = decide_step.split("        env:\n", 1)[1].split("        run: |\n", 1)[0]
        self.assertIn(
            "          DRAFT: ${{ github.event_name == 'pull_request' && github.event.pull_request.draft }}\n",
            env,
        )
        self.assertEqual(env.count("DRAFT"), 1)
        # Without ready_for_review, marking a draft ready would start no run,
        # and its skipped Real rehearsals would stand until the next push.
        triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        pull_request = triggers.split("  pull_request:\n", 1)[1].split("  push:\n", 1)[0]
        self.assertIn(
            "    types: [opened, synchronize, reopened, edited, labeled, ready_for_review]\n",
            pull_request,
        )
        # One mechanism: the Real jobs skip a draft through the decision only.
        for job in ("automatic-upgrade", "distributed-trials-upgrade", "automatic-a-b-c"):
            body = text.split("\n  " + job + ":\n", 1)[1]
            condition = next(
                line for line in body.splitlines() if line.strip().startswith("if: ")
            )
            self.assertNotIn("draft", condition, job)


class RehearsalWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text()
        self.changes = self.text.split("\n  changes:\n", 1)[1].split(
            "\n  safety:\n", 1
        )[0]

    def test_dev_pushes_share_one_uncancelled_group_and_main_stays_per_sha(self):
        # A real rehearsal takes about 3 h. Dev pushes coalesce into one group
        # (one running, one waiting), main pushes keep one group per SHA, and
        # only pull requests cancel an in-progress run.
        block = self.text.split("\nconcurrency:\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn(
            "github.event_name == 'push' && (github.ref == 'refs/heads/dev' && 'dev-push' || github.sha) || github.ref",
            block,
        )
        self.assertIn(
            "cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
            block,
        )

    def test_both_real_jobs_follow_the_decision_and_fail_closed_on_pull_requests(self):
        # A failed decision runs both rehearsals on a push to dev, a schedule or
        # a dispatch, never on a pull request.
        fail_open = "(needs.changes.result != 'success' && github.event_name != 'pull_request' && (github.event_name != 'push' || github.ref == 'refs/heads/dev'))"
        for job, output in (
            ("automatic-upgrade", "upgrade"),
            ("automatic-a-b-c", "abc"),
        ):
            body = self.text.split("\n  " + job + ":\n", 1)[1]
            condition = next(
                line.strip()
                for line in body.splitlines()
                if line.strip().startswith("if: ")
            )
            self.assertEqual(
                condition,
                "if: ${{ !cancelled() && !((github.event.action == 'edited' && !github.event.changes.base && (github.event.changes.body || github.event.changes.title)) || (github.event.action == 'labeled' && github.event.label.name != 'update-rehearsal')) && (needs.changes.outputs."
                + output
                + " == 'true' || "
                + fail_open
                + ") }}",
                job,
            )
            self.assertIn("    needs: changes\n", body.split("    steps:", 1)[0])
        self.assertIn(
            "      upgrade: ${{ steps.decide.outputs.upgrade }}\n", self.changes
        )
        self.assertIn("      abc: ${{ steps.decide.outputs.abc }}\n", self.changes)
        self.assertIn(
            'git show "$POLICY:scripts/update-rehearsal-decision.sh"', self.changes
        )

    def test_the_nightly_and_a_manual_run_still_exist(self):
        triggers = self.text.split("\npermissions:", 1)[0]
        self.assertIn("  schedule:\n", triggers)
        self.assertIn("  workflow_dispatch:\n", triggers)
        # Update CI is not a required check, so a merge group run would gate
        # nothing: the workflow does not start on one.
        self.assertNotIn("merge_group:", triggers)
        self.assertIn("  pull_request:\n", triggers)
        self.assertIn("  push:\n", triggers)

    def test_the_label_is_read_live_and_matched_exactly(self):
        self.assertIn(
            """--jq 'any(.labels[]; .name == "update-rehearsal")'""", self.changes
        )
        self.assertIn(
            "LABELLED: ${{ steps.labels.outputs.rehearsal == 'true' }}", self.changes
        )

    def test_documents_and_static_gate_registers_under_deploy_update_do_not_trigger(
        self,
    ):
        classify = runpy.run_path(str(ROOT / ".github/scripts/ci_scope.py"))[
            "rehearsal_inputs"
        ]
        # The registers that only scripts/check_update_safety.py reads: an
        # ordinary pull request edits them to record a review.
        for path in (
            b"deploy/update/review.json",
            b"deploy/update/clickhouse-change-reviews.json",
            b"deploy/update/clickhouse-sources.json",
            b"deploy/update/env-generators.json",
            b"deploy/update/README.md",
            b"futureagi/example.py",
        ):
            self.assertEqual(classify([path]), (False, False))
        # The JSON files the update tool or the qualifier reads (RUNTIME_JSON)
        # must rehearse; a JSON file not on that list, like a review record,
        # does not.
        for path in (
            b"deploy/update/release-policy.json",
            b"deploy/update/high-volume-tables.json",
            b"deploy/update/release-manifest.schema.json",
        ):
            self.assertEqual(classify([path]), (True, False), path)
        for path in (
            b"bin/update",
            b"deploy/tests/update_e2e/run.py",
            b"docker-compose.yml",
            b".github/workflows/update-ci.yml",
        ):
            self.assertEqual(classify([path]), (True, False), path)
        # Update CI reads these two from the base: a candidate's copy never
        # runs in its own rehearsal.
        for path in (
            b"scripts/update-rehearsal-decision.sh",
            b".github/scripts/ci_scope.py",
        ):
            self.assertEqual(classify([path]), (False, False), path)
        self.assertIn(
            'git show "$POLICY:scripts/update-rehearsal-decision.sh"', self.changes
        )
        self.assertIn('git show "$policy:$file"', self.changes)

    def test_what_the_images_build_and_boot_triggers_latest_stable_only(self):
        classify = runpy.run_path(str(ROOT / ".github/scripts/ci_scope.py"))[
            "rehearsal_inputs"
        ]
        self.assertIn("BUILT_CHANGED: ${{ steps.filter.outputs.built }}", self.changes)
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).split(
            b"\0"
        )
        undeclared = lambda path: False  # noqa: E731
        for path in [
            *(
                p
                for p in tracked
                if p.rsplit(b"/", 1)[-1].lower().startswith(b"dockerfile")
                or p.endswith(b"entrypoint.sh")
            ),
        ]:
            self.assertTrue(classify([path], undeclared)[1], path)
        # A migration only when it declares UPDATE_SAFETY (the static gate
        # demands that for every migration that is a risk to an upgrade).
        migration = b"futureagi/app/migrations/002.py"
        self.assertTrue(classify([migration], lambda path: True)[1])
        self.assertFalse(classify([migration], undeclared)[1])
        # Settings and the locked dependencies wait for the push to dev.
        for path in (
            b"futureagi/tfc/settings/settings.py",
            b"futureagi/tfc/settings/test.py",
            b"futureagi/uv.lock",
        ):
            self.assertEqual(classify([path], undeclared), (False, False), path)

    def test_a_migration_is_on_the_update_path_when_it_declares_update_safety(self):
        declared = runpy.run_path(str(ROOT / ".github/scripts/ci_scope.py"))[
            "update_safety_declared"
        ]
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
        grep = ["git", "grep", "-E", "^UPDATE_SAFETY[[:space:]]*[:=]", head, "--",
                "futureagi/**/migrations/*.py"]
        listed = subprocess.check_output([*grep[:2], "-l", *grep[2:]], cwd=ROOT, text=True).split()
        self.assertGreater(len(listed), 5)
        undeclared = subprocess.check_output(
            [*grep[:2], "-L", *grep[2:]], cwd=ROOT, text=True
        ).split()
        self.assertGreater(len(undeclared), 100)
        cwd = os.getcwd()
        os.chdir(ROOT)
        try:
            check = declared(head)
            for entry in listed:
                path = entry.split(":", 1)[1].encode()
                self.assertTrue(check(path), path)
            for entry in undeclared[:20]:
                path = entry.split(":", 1)[1].encode()
                self.assertFalse(check(path), path)
            # Unreadable (deleted, or no such commit object): it runs.
            self.assertTrue(check(b"futureagi/app/migrations/9999_gone.py"))
            self.assertTrue(declared("0" * 39 + "1")(b"futureagi/x/migrations/1.py"))
        finally:
            os.chdir(cwd)

    def job(self, name):
        body = self.text.split("\n  " + name + ":\n", 1)[1]
        return re.split(r"\n  [a-z0-9-]+:\n", body, maxsplit=1)[0]

    @staticmethod
    def step(body, first_line):
        return body.split("\n      - " + first_line + "\n", 1)[1].split(
            "\n      - ", 1
        )[0]

    def test_the_proof_check_comes_from_the_base_and_never_fails_the_job(self):
        self.assertIn("      actions: read\n", self.changes)
        self.assertIn("      issues: read\n", self.changes)
        self.assertNotIn("issues: write", self.changes)
        order = [
            self.changes.index("\n      - id: " + name + "\n")
            for name in ("labels", "proven", "decide")
        ]
        self.assertEqual(order, sorted(order))
        proven = self.step(self.changes, "id: proven")
        self.assertIn("        if: github.event_name == 'pull_request'\n", proven)
        self.assertIn("        continue-on-error: true\n", proven)
        self.assertIn('git show "$POLICY:scripts/update-rehearsal-proven.sh"', proven)
        self.assertIn(
            "          POLICY: ${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha || github.sha }}\n",
            proven,
        )
        self.assertIn("          CANDIDATE: ${{ github.sha }}\n", proven)
        self.assertIn(
            "          HEAD_REPO_ID: ${{ github.event.pull_request.head.repo.id }}\n",
            proven,
        )
        self.assertIn(
            "          LABELLED: ${{ steps.labels.outputs.rehearsal == 'true' }}\n",
            proven,
        )
        self.assertNotIn("FAGI_UPDATE_RELEASE_TOKEN", proven)
        decide = self.step(self.changes, "id: decide")
        self.assertIn(
            "          PROVEN: ${{ steps.proven.outputs.proven == 'true' }}\n", decide
        )
        self.assertIn(
            "          PROVEN_RUN: ${{ steps.proven.outputs.proven_run }}\n", decide
        )

    def run_proof_step(self, probe_out, probe_rc=0, with_probe=True):
        """Runs the proven step's shell in a scratch repository whose base holds
        a stand-in probe that prints probe_out and exits with probe_rc."""
        body = self.step(self.changes, "id: proven").split("        run: |\n", 1)[1]
        script = textwrap.dedent(body) + "\n"
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            repo, bin_dir = temp / "repo", temp / "bin"
            repo.mkdir()
            bin_dir.mkdir()
            env = {
                "PATH": str(bin_dir) + ":/usr/bin:/bin",
                "HOME": str(temp),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
            }
            # GitHub's runners have coreutils timeout; a developer machine may not.
            found = subprocess.run(
                ["sh", "-c", "command -v timeout"],
                env=env,
                capture_output=True,
                check=False,
            )
            if found.returncode:
                shim = bin_dir / "timeout"
                shim.write_text('#!/bin/sh\nshift\nexec "$@"\n')
                shim.chmod(0o755)

            def git(*args, data=None):
                return subprocess.run(
                    ["git", *args],
                    cwd=repo,
                    env=env,
                    input=data,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                ).stdout.strip()

            git("init", "-q")
            (repo / "scripts").mkdir()
            (repo / "scripts/update-rehearsal-proven.sh").write_text(
                'printf \'%s\\n\' "$BASE" > "$PROBE_SEEN"\n'
                'printf \'%s\' "$PROBE_OUT"\n'
                'exit "$PROBE_RC"\n'
            )
            git("add", "scripts")
            git("commit", "-q", "-m", "base")
            base = git("rev-parse", "HEAD")
            empty = git("commit-tree", git("mktree", data=""), "-m", "no probe")
            policy = base if with_probe else empty
            other = git("commit-tree", base + "^{tree}", "-p", base, "-m", "head")
            merge = git(
                "commit-tree", base + "^{tree}", "-p", base, "-p", other, "-m", "merge"
            )
            git("reset", "-q", "--soft", merge)
            output, seen = temp / "output", temp / "seen"
            output.write_text("")
            result = subprocess.run(
                ["bash", "-e", "-c", script],
                cwd=repo,
                env={
                    **env,
                    "POLICY": policy,
                    "RUNNER_TEMP": str(temp),
                    "GITHUB_OUTPUT": str(output),
                    "PROBE_OUT": probe_out,
                    "PROBE_RC": str(probe_rc),
                    "PROBE_SEEN": str(seen),
                },
                capture_output=True,
                check=False,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            if seen.exists():
                # The probe gets the merge's first parent as BASE.
                self.assertEqual(seen.read_text(), base + "\n")
            else:
                self.assertFalse(with_probe)
            return output.read_text()

    def test_the_proof_step_writes_its_own_two_lines_and_fails_closed(self):
        proven = "proven=true\nproven_run=42\n"
        unproven = "proven=false\nproven_run=\n"
        self.assertEqual(self.run_proof_step("proven=true\nproven_run=42\n"), proven)
        self.assertEqual(self.run_proof_step("proven_run=42\nproven=true"), proven)
        for out, rc in (
            ("proven=false\nproven_run=", 0),
            ("proven=true\nproven_run=", 0),
            ("proven=true\nproven_run=42\nupgrade=false", 0),
            ("proven=true\nproven_run=42", 1),
            ("proven=yes\nproven_run=42", 0),
            ("proven=true\nproven_run=42x", 0),
            ("proven=true", 0),
            ("", 0),
        ):
            self.assertEqual(self.run_proof_step(out, rc), unproven, (out, rc))
        self.assertEqual(
            self.run_proof_step("proven=true\nproven_run=42", with_probe=False),
            unproven,
        )

    def test_each_real_job_records_what_it_proved_only_on_success(self):
        # Each upgrade leg uploads its own marker, named for its scenario; the
        # file inside stays upgrade.json, the one member the probe accepts.
        for job, kind, name in (
            ("automatic-upgrade", "upgrade", "upgrade-${{ matrix.scenario }}"),
            ("automatic-a-b-c", "abc", "abc"),
        ):
            body = self.job(job)
            record = self.step(body, "name: Record the rehearsal this run proved")
            self.assertIn("        if: success()\n", record, job)
            self.assertIn(
                '"$RUNNER_TEMP/real-rehearsal-proof/' + kind + '.json"', record, job
            )
            self.assertNotIn("FAGI_UPDATE_RELEASE_TOKEN", record, job)
            # The last step of the job: it ends at the blank line before the next.
            retain = self.step(body, "name: Retain the proof marker")
            retain = retain.split("\n\n", 1)[0].rstrip("\n")
            self.assertEqual(
                retain,
                "        if: success()\n"
                "        uses: actions/upload-artifact@v4\n"
                "        with:\n"
                "          name: real-rehearsal-proof-" + name + "\n"
                "          path: ${{ runner.temp }}/real-rehearsal-proof/" + kind + ".json\n"
                "          if-no-files-found: error\n"
                "          retention-days: 30",
                job,
            )
            self.assertLess(
                body.index("- name: Retain bounded public CI result only\n"),
                body.index("- name: Record the rehearsal this run proved\n"),
            )
            self.assertLess(
                body.index("- name: Record the rehearsal this run proved\n"),
                body.index("- name: Retain the proof marker\n"),
            )
        self.assertEqual(self.text.count("name: real-rehearsal-proof-"), 3)

    UPGRADE_NAME = (
        "Real automatic latest-stable to PR and cold restore (${{ matrix.scenario }})"
    )

    def test_the_upgrade_job_runs_forward_and_restore_as_two_independent_legs(self):
        body = self.job("automatic-upgrade")
        head = body.split("    steps:\n", 1)[0]
        self.assertTrue(body.startswith("    name: " + self.UPGRADE_NAME + "\n"))
        # The matrix comes after the job's first if:, which stays as pinned
        # above, and it is the only matrix key. A failing leg does not cancel
        # the other.
        strategy = (
            "    strategy:\n"
            "      fail-fast: false\n"
            "      matrix:\n"
            "        scenario: [forward, restore]\n"
            "    runs-on: ubuntu-24.04\n"
        )
        self.assertIn(strategy, head)
        self.assertLess(head.index("\n    if: "), head.index("\n    strategy:\n"))
        self.assertEqual(head.count("strategy:"), 1)
        # Nothing passes between legs: no artifact download, cache, or job
        # that needs another leg.
        self.assertIn("    needs: changes\n", head)
        self.assertEqual(head.count("needs:"), 1)
        for text in ("download-artifact", "actions/cache", "needs.automatic-upgrade"):
            self.assertNotIn(text, body, text)
        self.assertIsNone(re.search(r"needs:.*automatic-upgrade", self.text))
        # Each leg runs only its own scenario.
        launch = self.step(
            body,
            "name: Build PR OCI images, transport only over loopback, qualify, then the scheduler scenario of this leg",
        )
        self.assertIn("          SCENARIO: ${{ matrix.scenario }}\n", launch)
        self.assertIn(
            'python -I deploy/tests/update_e2e/acceptance.py --mode upgrade --scenario "$SCENARIO" \\\n',
            launch,
        )
        # Each leg uploads under its own names: one result and one marker.
        self.assertIn(
            "          name: automatic-upgrade-result-${{ matrix.scenario }}\n", body
        )
        self.assertEqual(body.count("uses: actions/upload-artifact@v4\n"), 2)
        self.assertEqual(body.count("          name: "), 2)
        record = self.step(body, "name: Record the rehearsal this run proved")
        self.assertIn(
            "        env:\n          SCENARIO: ${{ matrix.scenario }}\n        run: |\n",
            record,
        )

    def test_the_upgrade_legs_match_what_the_proof_probe_reads(self):
        # scripts/update-rehearsal-proven.sh finds the legs by job name and
        # marker name and accepts one extra marker key, "scenario".
        probe = (ROOT / "scripts/update-rehearsal-proven.sh").read_text()
        job = re.search(r"^UPGRADE_JOB='([^']+)'$", probe, re.M).group(1)
        artifact = re.search(r"^UPGRADE_ARTIFACT=(\S+)$", probe, re.M).group(1)
        name_re = re.search(r"^upgrade_name_re='([^']+)'$", probe, re.M).group(1)
        scenario_re = re.search(r"^scenario_re='([^']+)'$", probe, re.M).group(1)
        self.assertIn('common("upgrade"; ["scenario"])', probe)
        self.assertIn(
            'keys - ["kind", "run_attempt", "run_id", "schema_version", "source", "tested_commit", "tested_tree"]',
            probe,
        )
        self.assertIn("fetch_marker \"$up_id\" \"$up_size\" upgrade.json", probe)
        body = self.job("automatic-upgrade")
        marker = re.search(r"\n          name: (real-rehearsal-proof-[^\n]+)\n", body).group(1)
        legs = re.search(r"\n        scenario: \[([a-z, ]+)\]\n", body).group(1).split(", ")
        self.assertEqual(legs, ["forward", "restore"])
        for scenario in legs:
            rendered = self.UPGRADE_NAME.replace("${{ matrix.scenario }}", scenario)
            self.assertEqual(rendered, job + " (" + scenario + ")")
            self.assertNotEqual(rendered, job)
            name = marker.replace("${{ matrix.scenario }}", scenario)
            self.assertEqual(name, artifact + "-" + scenario)
            self.assertIsNotNone(re.fullmatch(name_re.strip("^$"), name), name)
            self.assertIsNotNone(re.fullmatch(scenario_re.strip("^$"), scenario))
            proof = self.upgrade_marker(scenario)
            self.assertEqual(
                sorted(proof),
                [
                    "kind",
                    "run_attempt",
                    "run_id",
                    "scenario",
                    "schema_version",
                    "source",
                    "tested_commit",
                    "tested_tree",
                ],
            )
            self.assertEqual(proof["scenario"], scenario)
            self.assertEqual(sorted(proof["source"]), ["components", "fallback", "latest", "tag"])

    def upgrade_marker(self, scenario):
        """The marker the upgrade leg writes for `scenario` from a fixed input."""
        inputs = {
            "mode": "upgrade",
            "versions": ["v1.61.0", "v1.62.0"],
            "candidates": {
                "v1.61.0": {
                    "components": {
                        "standalone": {
                            "image": "docker.io/futureagi/standalone:v1.61.0",
                            "digest": "sha256:" + "a" * 64,
                        }
                    }
                },
                "v1.62.0": {},
            },
            "scenarios": [scenario],
        }
        with tempfile.TemporaryDirectory() as temp:
            out, marker = Path(temp), Path(temp) / "upgrade.json"
            (out / "inputs.json").write_text(json.dumps(inputs))
            result = self.write_marker(
                "automatic-upgrade",
                ["upgrade", str(out), str(marker), "d" * 40],
                extra={"SCENARIO": scenario},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(marker.read_text())

    def test_the_distributed_trials_record_what_they_proved_only_on_success(self):
        body = self.job("distributed-trials-upgrade")
        # The job's own pins stay as they were.
        self.assertIn("    needs: changes\n", body)
        self.assertIn(
            "    if: github.event_name == 'pull_request' && needs.changes.outputs.upgrade == 'true'\n",
            body,
        )
        self.assertIn("ref: ${{ github.event.pull_request.head.sha }}", body)
        self.assertIn("persist-credentials: false", body)
        record = self.step(body, "name: Record the trials this run proved")
        self.assertIn("        if: success()\n", record)
        self.assertIn("          STABLE: ${{ steps.stable.outputs.tag }}\n", record)
        self.assertIn(
            "          PR_HEAD: ${{ github.event.pull_request.head.sha }}\n", record
        )
        self.assertIn('"$RUNNER_TEMP/real-rehearsal-proof/distributed.json"', record)
        self.assertNotIn("FAGI_UPDATE_RELEASE_TOKEN", record)
        self.assertNotIn("secrets.", record)
        # The last step of the job.
        retain = self.step(body, "name: Retain the proof marker").rstrip("\n")
        self.assertEqual(
            retain,
            "        if: success()\n"
            "        uses: actions/upload-artifact@v4\n"
            "        with:\n"
            "          name: real-rehearsal-proof-distributed\n"
            "          path: ${{ runner.temp }}/real-rehearsal-proof/distributed.json\n"
            "          if-no-files-found: error\n"
            "          retention-days: 30",
        )
        self.assertLess(
            body.index(
                "- name: Install current stable, upgrade retained data and reapply the CDC bootstrap\n"
            ),
            body.index("- name: Record the trials this run proved\n"),
        )
        self.assertLess(
            body.index("- name: Record the trials this run proved\n"),
            body.index("- name: Retain the proof marker\n"),
        )

    def test_the_distributed_trials_start_from_the_upgrade_legs_source(self):
        # 6 Dec: the job read releases/latest itself, so it installed v1.64.0
        # before its images existed. It now asks the upgrade legs' resolver,
        # which checks every image and falls back to the release before it.
        body = self.job("distributed-trials-upgrade")
        self.assertNotIn("releases/latest", body)
        self.assertNotIn("gh api", body)
        # The resolver runs from the merge ref (the same commit as this file),
        # so a pull request whose head predates it still resolves.
        merge_ref = self.step(
            body, "name: Check out the merge ref for the shared resolver"
        )
        self.assertIn("          ref: ${{ github.sha }}\n", merge_ref)
        self.assertIn("          path: merge-ref\n", merge_ref)
        self.assertIn("          fetch-depth: 0\n", merge_ref)
        # Last line of the step: step() drops the trailing newline.
        self.assertTrue(
            merge_ref.rstrip("\n").endswith("          persist-credentials: false")
        )
        resolve = self.step(
            body, "name: Resolve the upgrade source the upgrade legs use"
        )
        self.assertIn("        id: stable\n", resolve)
        self.assertIn("          cd merge-ref\n", resolve)
        self.assertIn("          rm -rf merge-ref\n", resolve)
        self.assertIn(
            "          FAGI_UPDATE_RELEASE_TOKEN: ${{ github.token }}\n", resolve
        )
        self.assertIn(
            "docker context create colima-fagi-update"
            " --docker host=unix:///var/run/docker.sock\n",
            resolve,
        )
        self.assertIn(
            "python -I deploy/tests/update_e2e/acceptance.py --mode upgrade"
            ' --resolve-source --out "$out"\n',
            resolve,
        )
        self.assertIn('tag=$(cat "$out/source-tag")\n', resolve)
        # A fallback is named in the run summary, never quiet.
        self.assertIn('if [[ -f $out/upgrade-source.json ]]; then\n', resolve)
        self.assertIn('>> "$GITHUB_STEP_SUMMARY"\n', resolve)
        self.assertIn("[[ $tag =~ ^v[0-9]+\\.[0-9]+\\.[0-9]+$ ]]\n", resolve)
        self.assertIn('printf \'tag=%s\\n\' "$tag" >> "$GITHUB_OUTPUT"', resolve)
        # The fallback record is kept; it is not a proof marker.
        retain = self.step(body, "name: Retain the upgrade source record")
        self.assertIn("        if: always()\n", retain)
        self.assertIn("          name: distributed-trials-upgrade-source\n", retain)
        self.assertIn("/upgrade-source.json\n", retain)
        self.assertIn("/failure.json\n", retain)
        self.assertIn("          if-no-files-found: ignore\n", retain)
        # Order keeps pull request head code out of the resolver: the merge
        # ref is checked out first, the resolver runs inside it, and it is
        # removed before anything else runs.
        self.assertLess(
            body.index("- name: Check out the merge ref for the shared resolver\n"),
            body.index("- name: Resolve the upgrade source the upgrade legs use\n"),
        )
        cd = resolve.index("          cd merge-ref\n")
        run = resolve.index(" --resolve-source --out \"$out\"\n")
        rm = resolve.index("          rm -rf merge-ref\n")
        self.assertLess(cd, run)
        self.assertLess(run, rm)
        self.assertLess(rm, resolve.index('tag=$(cat "$out/source-tag")\n'))
        install = self.step(
            body,
            "name: Install current stable, upgrade retained data and reapply the"
            " CDC bootstrap",
        )
        self.assertIn("          STABLE: ${{ steps.stable.outputs.tag }}\n", install)
        self.assertLess(
            body.index("- name: Resolve the upgrade source the upgrade legs use\n"),
            body.index("- name: Install current stable, upgrade retained data"),
        )
        # The stable release is pulled, never built: only the upgrade to the
        # pull request head builds from source.
        script = (
            ROOT / "deploy/tests/update_e2e/distributed_trials_upgrade.sh"
        ).read_text()
        installs = [line for line in script.splitlines() if "./bin/install" in line]
        self.assertEqual(len(installs), 2, installs)
        self.assertIn("./bin/install --distributed -y", installs[0])
        self.assertNotIn("--from-source", installs[0])
        self.assertIn("--from-source", installs[1])
        self.assertLess(
            script.index("./bin/install --distributed -y"),
            script.index('git checkout --detach "$head"'),
        )

    def test_the_distributed_marker_records_the_stable_tag_and_the_head(self):
        step = "name: Record the trials this run proved"
        head = "f" * 40
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "distributed.json"
            args = ["distributed", str(marker)]
            result = self.write_marker(
                "distributed-trials-upgrade",
                args,
                step=step,
                extra={"STABLE": "v1.61.0", "PR_HEAD": head},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                marker.read_text(),
                json.dumps(
                    {
                        "schema_version": 1,
                        "kind": "distributed",
                        "run_id": 9876543210,
                        "run_attempt": 2,
                        "stable_tag": "v1.61.0",
                        "tested_head": head,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ),
            )
            marker.unlink()
            # A value out of its expected form, or a missing one, writes
            # nothing and fails.
            for extra in (
                {"STABLE": "v1.61", "PR_HEAD": head},
                {"STABLE": "v1.61.0-rc1", "PR_HEAD": head},
                {"STABLE": "1.61.0", "PR_HEAD": head},
                {"STABLE": "", "PR_HEAD": head},
                {"PR_HEAD": head},
                {"STABLE": "v1.61.0", "PR_HEAD": "f" * 39},
                {"STABLE": "v1.61.0", "PR_HEAD": "F" * 40},
                {"STABLE": "v1.61.0", "PR_HEAD": ""},
                {"STABLE": "v1.61.0"},
            ):
                result = self.write_marker(
                    "distributed-trials-upgrade", args, step=step, extra=extra
                )
                self.assertNotEqual(result.returncode, 0, extra)
                self.assertFalse(marker.exists(), extra)
            for extra in (
                {"GITHUB_RUN_ID": "0"},
                {"GITHUB_RUN_ID": "12a"},
                {"GITHUB_RUN_ATTEMPT": ""},
            ):
                result = self.write_marker(
                    "distributed-trials-upgrade",
                    args,
                    step=step,
                    extra={"STABLE": "v1.61.0", "PR_HEAD": head, **extra},
                )
                self.assertNotEqual(result.returncode, 0, extra)
                self.assertFalse(marker.exists(), extra)
            result = self.write_marker(
                "distributed-trials-upgrade",
                ["abc", str(marker)],
                step=step,
                extra={"STABLE": "v1.61.0", "PR_HEAD": head},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(marker.exists())

    def write_marker(
        self,
        job,
        args,
        sha="c" * 40,
        step="name: Record the rehearsal this run proved",
        extra=None,
    ):
        record = self.step(self.job(job), step)
        code = textwrap.dedent(record.split("<<'PY'\n", 1)[1].split("\n          PY", 1)[0])
        return subprocess.run(
            [sys.executable, "-I", "-", *args],
            input=code,
            env={
                "PATH": "/usr/bin:/bin",
                "GITHUB_RUN_ID": "9876543210",
                "GITHUB_RUN_ATTEMPT": "2",
                "GITHUB_SHA": sha,
                **(extra or {}),
            },
            capture_output=True,
            check=False,
            text=True,
            timeout=30,
        )

    def test_the_upgrade_marker_records_the_tree_and_the_source_images(self):
        tree = "d" * 40
        components = {
            "standalone": {
                "image": "docker.io/futureagi/standalone:v1.61.0",
                "digest": "sha256:" + "a" * 64,
                "platforms": ["linux/amd64"],
            },
            "serving_gpu": {
                "image": "docker.io/futureagi/serving:v1.61.0-gpu",
                "digest": "sha256:" + "b" * 64,
                "platforms": ["linux/amd64"],
            },
        }
        inputs = {
            "mode": "upgrade",
            "versions": ["v1.61.0", "v1.62.0"],
            "candidates": {"v1.61.0": {"components": components}, "v1.62.0": {}},
            "run_id": 9876543210,
            "scenarios": ["forward"],
        }
        pins = {
            name: {"image": pin["image"], "digest": pin["digest"]}
            for name, pin in components.items()
        }
        forward = {"SCENARIO": "forward"}

        def expected(latest, fallback, scenario="forward"):
            return json.dumps(
                {
                    "schema_version": 1,
                    "kind": "upgrade",
                    "run_id": 9876543210,
                    "run_attempt": 2,
                    "tested_commit": "c" * 40,
                    "tested_tree": tree,
                    "scenario": scenario,
                    "source": {
                        "tag": "v1.61.0",
                        "latest": latest,
                        "fallback": fallback,
                        "components": pins,
                    },
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            )

        with tempfile.TemporaryDirectory() as temp:
            out, marker = Path(temp), Path(temp) / "marker.json"
            (out / "inputs.json").write_text(json.dumps(inputs))
            args = ["upgrade", str(out), str(marker), tree]
            result = self.write_marker("automatic-upgrade", args, extra=forward)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(marker.read_text(), expected("v1.61.0", False))
            marker.unlink()
            # The restore leg records restore.
            (out / "inputs.json").write_text(json.dumps({**inputs, "scenarios": ["restore"]}))
            result = self.write_marker("automatic-upgrade", args, extra={"SCENARIO": "restore"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(marker.read_text(), expected("v1.61.0", False, "restore"))
            marker.unlink()
            (out / "inputs.json").write_text(json.dumps(inputs))
            (out / "upgrade-source.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "latest": "v1.62.0",
                        "source": "v1.61.0",
                        "reason": "latest_images_not_published",
                    }
                )
            )
            result = self.write_marker("automatic-upgrade", args, extra=forward)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(marker.read_text(), expected("v1.62.0", True))
            marker.unlink()
            (out / "upgrade-source.json").unlink()
            # A field out of its expected form writes nothing and fails.
            for name, value in (
                ("digest", "sha256:" + "A" * 64),
                ("digest", "sha256:" + "a" * 63),
                ("image", "docker.io/futureagi/standalone:v1.60.0"),
                ("image", "ghcr.io/futureagi/standalone:v1.61.0"),
            ):
                broken = json.loads(json.dumps(inputs))
                broken["candidates"]["v1.61.0"]["components"]["standalone"][name] = value
                (out / "inputs.json").write_text(json.dumps(broken))
                result = self.write_marker("automatic-upgrade", args, extra=forward)
                self.assertNotEqual(result.returncode, 0, value)
                self.assertFalse(marker.exists(), value)
            (out / "inputs.json").write_text(json.dumps(inputs))
            # A leg scenario that is missing, out of form, or not the one its
            # acceptance inputs selected writes nothing and fails.
            for extra in (
                {},
                {"SCENARIO": ""},
                {"SCENARIO": "both"},
                {"SCENARIO": "Forward"},
                {"SCENARIO": "forward\n"},
                {"SCENARIO": "restore"},
            ):
                result = self.write_marker("automatic-upgrade", args, extra=extra)
                self.assertNotEqual(result.returncode, 0, extra)
                self.assertFalse(marker.exists(), extra)
            for scenarios in (None, [], ["forward", "restore"], "forward", ["restore"]):
                selection = dict(inputs)
                if scenarios is None:
                    del selection["scenarios"]
                else:
                    selection["scenarios"] = scenarios
                (out / "inputs.json").write_text(json.dumps(selection))
                result = self.write_marker("automatic-upgrade", args, extra=forward)
                self.assertNotEqual(result.returncode, 0, scenarios)
                self.assertFalse(marker.exists(), scenarios)
            (out / "inputs.json").write_text(json.dumps(inputs))
            result = self.write_marker("automatic-upgrade", args, sha="c" * 39, extra=forward)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(marker.exists())
            (out / "inputs.json").unlink()
            result = self.write_marker("automatic-upgrade", args, extra=forward)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(marker.exists())

    def test_the_abc_marker_records_the_tree_and_no_source(self):
        tree = "e" * 40
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "abc.json"
            result = self.write_marker("automatic-a-b-c", ["abc", str(marker), tree])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(marker.read_text()),
                {
                    "schema_version": 1,
                    "kind": "abc",
                    "run_id": 9876543210,
                    "run_attempt": 2,
                    "tested_commit": "c" * 40,
                    "tested_tree": tree,
                    "source": None,
                },
            )
            marker.unlink()
            result = self.write_marker("automatic-a-b-c", ["abc", str(marker), "HEAD"])
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
