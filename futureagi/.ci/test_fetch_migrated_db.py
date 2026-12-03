"""Shards may restore only a dump that a successful dev push of this repo saved."""

import contextlib
import hashlib
import io
import itertools
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import fetch_migrated_db as fetcher

NAME = "migrated-db-v3-" + "1" * 40
RECIPE = NAME + "-" + "2" * 16
API = "repos/owner/repo/actions"
LISTING = f"{API}/artifacts?name={NAME}&per_page=100"


def record(**members):
    files = {
        "dump.sql.gz": b"dump",
        "preseed": b"a" * 64 + b"\n",
        "recipe": RECIPE.encode() + b"\n",
        "checksums": b"sums\n",
        **members,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, data in files.items():
            if data is not None:
                archive.writestr(name, data)
    return buf.getvalue()


def run_row(run_id, **overrides):
    return {
        "id": run_id,
        "event": "push",
        "head_branch": "dev",
        "conclusion": "success",
        "path": ".github/workflows/backend-ci.yml",
        "repository": {"full_name": "owner/repo"},
        "head_repository": {"full_name": "owner/repo"},
        **overrides,
    }


def artifact(artifact_id, run_id, raw, day, **overrides):
    return {
        "id": artifact_id,
        "name": NAME,
        "expired": False,
        "created_at": f"2026-11-{day:02d}T00:00:00Z",
        "size_in_bytes": len(raw),
        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "workflow_run": {
            "id": run_id,
            "head_branch": "dev",
            "repository_id": 7,
            "head_repository_id": 7,
        },
        **overrides,
    }


class EligibleRunTest(unittest.TestCase):
    def test_only_a_successful_backend_ci_dev_push_of_this_repository(self):
        self.assertTrue(fetcher.eligible(run_row(1), "owner/repo"))
        for change in (
            {"event": "pull_request"},
            {"event": "workflow_dispatch"},
            {"head_branch": "main"},
            {"conclusion": "failure"},
            {"conclusion": None},
            {"path": ".github/workflows/other.yml"},
            {"head_repository": {"full_name": "fork/repo"}},
            {"head_repository": None},
            {"repository": {"full_name": "other/repo"}},
        ):
            self.assertFalse(
                fetcher.eligible(run_row(1, **change), "owner/repo"), change
            )

    def test_each_refusal_is_named_and_agrees_with_eligible(self):
        self.assertEqual(fetcher.rejected(run_row(1), "owner/repo"), [])
        fork = "fork or other repository"
        for change, reasons in (
            ({"event": "pull_request"}, ["not a push"]),
            ({"event": "workflow_dispatch"}, ["not a push"]),
            ({"head_branch": "main"}, ["not dev"]),
            ({"conclusion": "failure"}, ["run not successful"]),
            ({"conclusion": None}, ["run not successful"]),
            ({"path": ".github/workflows/other.yml"}, ["other workflow"]),
            ({"head_repository": {"full_name": "fork/repo"}}, [fork]),
            ({"head_repository": None}, [fork]),
            ({"repository": {"full_name": "other/repo"}}, ["other repository"]),
            (
                {"event": "pull_request", "head_branch": "main", "conclusion": None},
                ["not a push", "not dev", "run not successful"],
            ),
        ):
            run = run_row(1, **change)
            with self.subTest(change=change):
                self.assertEqual(fetcher.rejected(run, "owner/repo"), reasons)
                self.assertFalse(fetcher.eligible(run, "owner/repo"))
        # Every combination of these fields, good or bad: eligible() accepts
        # exactly the runs rejected() has no reason for, so the two cannot drift.
        variants = {
            "event": ["push", "pull_request", "merge_group", None],
            "head_branch": ["dev", "main", None],
            "conclusion": ["success", "failure", "cancelled", None],
            "path": [".github/workflows/backend-ci.yml", ".github/workflows/x.yml"],
            "head_repository": [
                {"full_name": "owner/repo"},
                {"full_name": "f/r"},
                None,
            ],
            "repository": [{"full_name": "owner/repo"}, {"full_name": "o/r"}, None],
        }
        for values in itertools.product(*variants.values()):
            run = run_row(1, **dict(zip(variants, values, strict=True)))
            with self.subTest(run=values):
                self.assertEqual(
                    fetcher.eligible(run, "owner/repo"),
                    fetcher.rejected(run, "owner/repo") == [],
                )
        # Another workflow's dumps: the same rule, with its own path.
        e2e = ".github/workflows/e2e-ci.yml"
        self.assertEqual(fetcher.rejected(run_row(1, path=e2e), "owner/repo", e2e), [])
        self.assertEqual(
            fetcher.rejected(run_row(1), "owner/repo", e2e), ["other workflow"]
        )


class UnpackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "migrated-db"

    def unpack(self, raw, digest=None):
        digest = digest or "sha256:" + hashlib.sha256(raw).hexdigest()
        return fetcher.unpack(raw, digest, NAME, self.target)

    def test_a_complete_record_is_extracted_and_returns_its_recipe(self):
        self.assertEqual(self.unpack(record()), RECIPE)
        self.assertEqual(
            sorted(p.name for p in self.target.iterdir()), sorted(fetcher.RECORD)
        )

    def test_a_tampered_or_odd_record_is_refused(self):
        for raw, digest, reason in (
            (record(), "sha256:" + "0" * 64, "digest"),
            (record(extra=b"x"), None, "unexpected files"),
            (record(preseed=None), None, "unexpected files"),
            (record(**{"../recipe": b"x", "recipe": None}), None, "unexpected files"),
            (record(recipe=b"migrated-db-v3-other-1\n"), None, "other migrate inputs"),
        ):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(fetcher.FetchError, reason):
                    fetcher.unpack(
                        raw,
                        digest or "sha256:" + hashlib.sha256(raw).hexdigest(),
                        NAME,
                        self.target.parent / reason.replace(" ", "-"),
                    )


class AnotherWorkflowTest(unittest.TestCase):
    """E2E saves its own dump, under its own name, from its own workflow."""

    E2E = ".github/workflows/e2e-ci.yml"
    E2E_NAME = "e2e-migrated-db-v1-" + "3" * 40

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "record"
        self.enterContext(mock.patch.dict("os.environ", GITHUB_REPOSITORY="owner/repo"))
        # The plan job runs these tests: keep misses out of its real summary.
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
        # A given name is used as it is: the backend's key tool is not asked.
        self.tool = self.enterContext(mock.patch.object(fetcher.subprocess, "run"))

    def serve(self, run):
        recipe = (self.E2E_NAME + "-pg160004\n").encode()
        responses = {
            f"{API}/artifacts?name={self.E2E_NAME}&per_page=100": {
                "artifacts": [
                    {
                        **artifact(31, 301, record(recipe=recipe), 3),
                        "name": self.E2E_NAME,
                    }
                ]
            },
            f"{API}/runs/301": run,
            f"{API}/artifacts/31/zip": record(recipe=recipe),
        }
        self.enterContext(
            mock.patch.object(
                fetcher,
                "api",
                lambda endpoint: (
                    responses[endpoint]
                    if isinstance(responses[endpoint], bytes)
                    else json.dumps(responses[endpoint]).encode()
                ),
            )
        )

    def test_a_dev_push_of_the_named_workflow_is_fetched_under_the_given_name(self):
        self.serve(run_row(301, path=self.E2E))
        recipe, _source = fetcher.fetch(
            self.target, workflow=self.E2E, name=self.E2E_NAME
        )
        self.assertEqual(recipe, self.E2E_NAME + "-pg160004")
        self.tool.assert_not_called()

    def test_a_run_of_any_other_workflow_is_not_eligible(self):
        self.assertTrue(
            fetcher.eligible(run_row(1, path=self.E2E), "owner/repo", self.E2E)
        )
        self.assertFalse(fetcher.eligible(run_row(1), "owner/repo", self.E2E))
        # A backend dev push saved it: not a dump the E2E control checked.
        self.serve(run_row(301))
        with self.assertRaises(fetcher.MissError) as caught:
            fetcher.fetch(self.target, workflow=self.E2E, name=self.E2E_NAME)
        # The report judges by, and names, the workflow that was asked for.
        report = caught.exception.summary
        self.assertIn(f"none eligible for `{self.E2E_NAME}`", report)
        self.assertIn(
            "| 31 | 301 | push | dev | - | success | other workflow |", report
        )
        self.assertIn(f"successful `{self.E2E}` dev push", report)

    def test_the_command_line_takes_both_and_keeps_the_backend_defaults(self):
        self.serve(run_row(301, path=self.E2E))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fetcher.cli(
                [str(self.target), "--workflow", self.E2E, "--name", self.E2E_NAME]
            )
        self.assertEqual(code, 0, out.getvalue())
        self.assertTrue((self.target / "dump.sql.gz").is_file())
        with mock.patch.object(fetcher, "main", return_value=1) as main:
            self.assertEqual(fetcher.cli(["somewhere"]), 1)
        main.assert_called_once_with("somewhere", fetcher.WORKFLOW, None)


class FetchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "migrated-db"
        self.enterContext(mock.patch.dict("os.environ", GITHUB_REPOSITORY="owner/repo"))
        # The plan job runs these tests: keep misses out of its real summary.
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
        self.enterContext(
            mock.patch.object(
                fetcher.subprocess,
                "run",
                return_value=mock.Mock(stdout=NAME + "\n"),
            )
        )

    def summary_file(self):
        path = self.target.parent / "summary.md"
        os.environ["GITHUB_STEP_SUMMARY"] = str(path)
        return path

    def main(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fetcher.main(self.target)
        return code, out.getvalue()

    def serve(self, responses):
        calls = []

        def api(endpoint):
            calls.append(endpoint)
            reply = responses[endpoint]
            return reply if isinstance(reply, bytes) else json.dumps(reply).encode()

        self.enterContext(mock.patch.object(fetcher, "api", api))
        return calls

    def test_the_newest_eligible_dev_push_wins_over_newer_forks_and_failures(self):
        good, newer = record(), record(**{"dump.sql.gz": b"newer"})
        calls = self.serve(
            {
                LISTING: {
                    "artifacts": [
                        artifact(10, 100, good, 1),
                        artifact(13, 103, newer, 4, expired=True),
                        artifact(12, 102, newer, 3),
                        artifact(11, 101, newer, 2),
                    ]
                },
                f"{API}/runs/102": run_row(102, event="pull_request"),
                f"{API}/runs/101": run_row(101, conclusion="failure"),
                f"{API}/runs/100": run_row(100),
                f"{API}/artifacts/10/zip": good,
            }
        )
        recipe, source = fetcher.fetch(self.target)
        self.assertEqual(recipe, RECIPE)
        self.assertIn("dev run `100`", source)
        self.assertEqual((self.target / "dump.sql.gz").read_bytes(), b"dump")
        self.assertNotIn(f"{API}/runs/103", calls)
        self.assertNotIn(f"{API}/artifacts/12/zip", calls)

    def test_other_names_forks_and_other_branches_are_dropped_before_any_lookup(self):
        good = record()
        fork = {
            "id": 109,
            "head_branch": "dev",
            "repository_id": 7,
            "head_repository_id": 8,
        }
        branch = {
            "id": 108,
            "head_branch": "feature",
            "repository_id": 7,
            "head_repository_id": 7,
        }
        crowd = [
            artifact(20 + i, 200 + i, good, 10 + i, workflow_run=fork)
            for i in range(fetcher.CANDIDATES)
        ]
        calls = self.serve(
            {
                LISTING: {
                    "artifacts": [
                        *crowd,
                        artifact(19, 108, good, 9, workflow_run=branch),
                        artifact(18, 107, good, 8, name=NAME + "0"),
                        artifact(10, 100, good, 1),
                    ]
                },
                f"{API}/runs/100": run_row(100),
                f"{API}/artifacts/10/zip": good,
            }
        )
        self.assertEqual(fetcher.fetch(self.target)[0], RECIPE)
        self.assertEqual(calls, [LISTING, f"{API}/runs/100", f"{API}/artifacts/10/zip"])

    def test_only_the_newest_candidates_are_looked_up_and_size_is_capped(self):
        good = record()
        older = [
            artifact(30 + i, 300 + i, good, 20 - i) for i in range(fetcher.CANDIDATES)
        ]
        responses = {LISTING: {"artifacts": [*older, artifact(10, 100, good, 1)]}}
        responses.update(
            {
                f"{API}/runs/{300 + i}": run_row(300 + i, conclusion="failure")
                for i in range(fetcher.CANDIDATES)
            }
        )
        calls = self.serve(responses)
        with self.assertRaisesRegex(fetcher.FetchError, "no dump") as caught:
            fetcher.fetch(self.target)
        self.assertNotIn(f"{API}/runs/100", calls)
        # Still reported, from the listing alone: no lookup is spent on it.
        report = caught.exception.summary
        self.assertIn(f"{fetcher.CANDIDATES + 1} candidate artifacts", report)
        self.assertIn(
            "| 30 | 300 | push | dev | - | failure | run not successful |", report
        )
        self.assertIn(
            "| 10 | 100 | - | dev | - | - | not looked up: older than the newest"
            f" {fetcher.CANDIDATES} |",
            report,
        )
        big = artifact(10, 100, good, 1, size_in_bytes=fetcher.MAX_BYTES + 1)
        self.serve({LISTING: {"artifacts": [big]}, f"{API}/runs/100": run_row(100)})
        with self.assertRaisesRegex(fetcher.FetchError, "too large"):
            fetcher.fetch(self.target)

    def test_no_eligible_dump_is_a_notice_and_never_a_failure_of_the_gate(self):
        self.serve(
            {
                LISTING: {"artifacts": [artifact(12, 102, record(), 3)]},
                f"{API}/runs/102": run_row(102, head_branch="feature"),
            }
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(fetcher.main(self.target), 1)
        self.assertEqual(
            out.getvalue(),
            f"::notice title=Database dump::no dump for `{NAME}`: 1 candidate"
            " artifact, none eligible; shards migrate from zero\n",
        )
        self.assertFalse(self.target.exists())

    def test_no_artifact_for_the_key_at_all_is_its_own_reason(self):
        calls = self.serve({LISTING: {"total_count": 0, "artifacts": []}})
        summary = self.summary_file()
        self.assertEqual(
            self.main(),
            (
                1,
                f"::notice title=Database dump::no dump for `{NAME}`: no artifact"
                " for this key; shards migrate from zero\n",
            ),
        )
        self.assertEqual(calls, [LISTING])
        self.assertEqual(
            summary.read_text(),
            f"### Database dump: no artifact for `{NAME}`\n\n"
            "No `.github/workflows/backend-ci.yml` dev push has saved a dump under"
            " these migrate inputs, or it was deleted. Shards migrate from zero.\n\n",
        )
        self.assertFalse(self.target.exists())

    def test_candidates_found_but_none_eligible_each_say_why(self):
        raw = record()
        fork = {
            "id": 99,
            "head_branch": "dev",
            "repository_id": 7,
            "head_repository_id": 8,
        }
        calls = self.serve(
            {
                LISTING: {
                    "total_count": 7,
                    "artifacts": [
                        artifact(9, 99, raw, 6, workflow_run=fork),
                        artifact(10, 100, raw, 3),
                        artifact(12, 102, raw, 5),
                        artifact(8, 98, raw, 2, expired=True),
                        artifact(11, 101, raw, 4),
                    ],
                },
                # Still running, red, and a dispatch from another repository.
                f"{API}/runs/102": run_row(102, status="in_progress", conclusion=None),
                f"{API}/runs/101": run_row(
                    101, status="completed", conclusion="failure"
                ),
                f"{API}/runs/100": run_row(
                    100,
                    event="workflow_dispatch",
                    status="completed",
                    repository={"full_name": "other/repo"},
                ),
            }
        )
        summary = self.summary_file()
        self.assertEqual(
            self.main(),
            (
                1,
                f"::notice title=Database dump::no dump for `{NAME}`: 5 candidate"
                " artifacts, none eligible; shards migrate from zero\n",
            ),
        )
        # The report reuses what was read: no extra API call.
        self.assertEqual(
            calls,
            [LISTING, f"{API}/runs/102", f"{API}/runs/101", f"{API}/runs/100"],
        )
        self.assertEqual(
            summary.read_text(),
            f"### Database dump: none eligible for `{NAME}`\n"
            "\n"
            "5 candidate artifacts under these migrate inputs; none accepted as a"
            " successful `.github/workflows/backend-ci.yml` dev push of this"
            " repository. Shards migrate from zero.\n"
            "2 more under this key were not listed: only the first page is read.\n"
            "\n"
            "| artifact | run | event | branch | status | conclusion"
            " | refused because |\n"
            "| --- | --- | --- | --- | --- | --- | --- |\n"
            "| 12 | 102 | push | dev | in_progress | - | run not successful |\n"
            "| 11 | 101 | push | dev | completed | failure | run not successful |\n"
            "| 10 | 100 | workflow_dispatch | dev | completed | success"
            " | not a push, other repository |\n"
            "| 9 | 99 | - | dev | - | - | fork or other repository |\n"
            "| 8 | 98 | - | dev | - | - | expired |\n"
            "\n",
        )
        self.assertFalse(self.target.exists())

    def test_the_report_repeats_no_text_from_the_api(self):
        raw, hostile = record(), "dev`|<b>x</b>\n::error::pwned"
        fork = {
            "id": 99,
            "head_branch": hostile,
            "repository_id": 7,
            "head_repository_id": 8,
        }
        self.serve(
            {
                LISTING: {
                    "artifacts": [
                        artifact(9, 99, raw, 2, workflow_run=fork),
                        artifact(10, 100, raw, 1),
                    ]
                },
                f"{API}/runs/100": run_row(
                    100,
                    event=hostile,
                    head_branch=hostile,
                    status=hostile,
                    conclusion=hostile,
                ),
            }
        )
        summary = self.summary_file()
        code, out = self.main()
        self.assertEqual(code, 1)
        report = summary.read_text()
        for text in (out, report):
            self.assertNotIn("pwned", text)
            self.assertNotIn("<b>", text)
        self.assertEqual(out.count("\n"), 1)
        self.assertIn(
            "| 10 | 100 | other | other | other | other"
            " | not a push, not dev, run not successful |",
            report,
        )
        self.assertIn(
            "| 9 | 99 | - | other | - | - | not dev, fork or other repository |",
            report,
        )

    def test_other_names_and_ids_that_are_not_ints_are_reported_safely(self):
        raw = record()
        self.serve(
            {
                LISTING: {
                    "artifacts": [
                        artifact(12, 102, raw, 3),
                        artifact(18, 107, raw, 4, name=NAME + "0"),
                        # A digit string and a bool: neither is shown as an id.
                        artifact("77", True, raw, 2, expired=True),
                        artifact(True, "707", raw, 1, expired=True),
                    ]
                },
                f"{API}/runs/102": run_row(102, conclusion="failure"),
            }
        )
        summary = self.summary_file()
        self.assertEqual(
            self.main(),
            (
                1,
                f"::notice title=Database dump::no dump for `{NAME}`: 4 candidate"
                " artifacts, none eligible; shards migrate from zero\n",
            ),
        )
        self.assertEqual(
            summary.read_text(),
            f"### Database dump: none eligible for `{NAME}`\n"
            "\n"
            "4 candidate artifacts under these migrate inputs; none accepted as a"
            " successful `.github/workflows/backend-ci.yml` dev push of this"
            " repository. Shards migrate from zero.\n"
            "\n"
            "| artifact | run | event | branch | status | conclusion"
            " | refused because |\n"
            "| --- | --- | --- | --- | --- | --- | --- |\n"
            "| 12 | 102 | push | dev | - | failure | run not successful |\n"
            "| 18 | 107 | - | dev | - | - | other name |\n"
            "| - | - | - | dev | - | - | expired |\n"
            "| - | - | - | dev | - | - | expired |\n"
            "\n",
        )

    def test_a_key_or_workflow_outside_the_shown_set_is_a_dash(self):
        name, workflow = "a b`|", ".github/workflows/e2e ci.yml"
        self.serve({f"{API}/artifacts?name={name}&per_page=100": {"artifacts": []}})
        summary = self.summary_file()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(fetcher.main(self.target, workflow, name), 1)
        self.assertEqual(
            out.getvalue(),
            "::notice title=Database dump::no dump for `-`: no artifact for this"
            " key; shards migrate from zero\n",
        )
        self.assertEqual(
            summary.read_text(),
            "### Database dump: no artifact for `-`\n\n"
            "No `-` dev push has saved a dump under these migrate inputs, or it"
            " was deleted. Shards migrate from zero.\n\n",
        )

    def test_misses_in_one_step_append_to_its_summary_in_order(self):
        # E2E fetches once per stack in one step, so one summary file.
        summary = self.summary_file()
        summary.write_text("earlier\n")
        self.serve({LISTING: {"artifacts": []}})
        self.assertEqual(self.main()[0], 1)
        self.serve(
            {
                LISTING: {"artifacts": [artifact(12, 102, record(), 3)]},
                f"{API}/runs/102": run_row(102, conclusion="failure"),
            }
        )
        self.assertEqual(self.main()[0], 1)
        self.assertEqual(
            summary.read_text(),
            "earlier\n"
            f"### Database dump: no artifact for `{NAME}`\n\n"
            "No `.github/workflows/backend-ci.yml` dev push has saved a dump under"
            " these migrate inputs, or it was deleted. Shards migrate from zero.\n\n"
            f"### Database dump: none eligible for `{NAME}`\n"
            "\n"
            "1 candidate artifact under these migrate inputs; none accepted as a"
            " successful `.github/workflows/backend-ci.yml` dev push of this"
            " repository. Shards migrate from zero.\n"
            "\n"
            "| artifact | run | event | branch | status | conclusion"
            " | refused because |\n"
            "| --- | --- | --- | --- | --- | --- | --- |\n"
            "| 12 | 102 | push | dev | - | failure | run not successful |\n"
            "\n",
        )

    def test_a_missing_or_unwritable_summary_keeps_stdout_and_exit_code(self):
        self.serve(
            {
                LISTING: {"artifacts": [artifact(12, 102, record(), 3)]},
                f"{API}/runs/102": run_row(102, conclusion="failure"),
            }
        )
        unset = self.main()
        # A folder cannot be appended to: the write fails and is let go.
        os.environ["GITHUB_STEP_SUMMARY"] = str(self.target.parent)
        self.assertEqual(self.main(), unset)
        self.assertEqual(
            unset,
            (
                1,
                f"::notice title=Database dump::no dump for `{NAME}`: 1 candidate"
                " artifact, none eligible; shards migrate from zero\n",
            ),
        )

    def test_a_hit_or_an_api_error_writes_no_summary(self):
        good = record()
        self.serve(
            {
                LISTING: {"artifacts": [artifact(10, 100, good, 1)]},
                f"{API}/runs/100": run_row(100),
                f"{API}/artifacts/10/zip": good,
            }
        )
        summary = self.summary_file()
        code, out = self.main()
        self.assertEqual(code, 0, out)
        self.assertIn("Saved database dump from dev run `100`", out)
        self.assertFalse(summary.exists())

        def api(endpoint):
            raise fetcher.subprocess.CalledProcessError(1, "gh")

        self.enterContext(mock.patch.object(fetcher, "api", api))
        self.assertEqual(self.main()[0], 1)
        self.assertFalse(summary.exists())

    def test_an_api_error_does_not_leak_its_body(self):
        def api(endpoint):
            raise fetcher.subprocess.CalledProcessError(1, "gh", stderr=b"secret body")

        self.enterContext(mock.patch.object(fetcher, "api", api))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(fetcher.main(self.target), 1)
        self.assertIn("CalledProcessError", out.getvalue())
        self.assertNotIn("secret", out.getvalue())


if __name__ == "__main__":
    unittest.main()
