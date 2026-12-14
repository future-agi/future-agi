"""Shards may restore only a dump whose trusted run's job checked and saved it."""

import ast
import contextlib
import hashlib
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e2e_db  # noqa: E402
import fetch_migrated_db as fetcher  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
NAME = "migrated-db-v3-" + "1" * 40
RECIPE = NAME + "-" + "2" * 16
API = "repos/owner/repo/actions"
LISTING = f"{API}/artifacts?name={NAME}&per_page=100"
E2E = ".github/workflows/e2e-ci.yml"
E2E_NAME = "e2e-migrated-db-v1-standalone-" + "3" * 40
# The jobs API's names for the job that checks and saves each dump.
DUMP_JOB = "Fresh migrate and database dump"
E2E_JOB = "e2e (standalone, 3/6)"
# A leg cancelled before its matrix expanded.
TEMPLATE = "e2e (${{ matrix.stack }}, ${{ matrix.shard }}/${{ matrix.total }})"
BACKEND = fetcher.producer_job(fetcher.WORKFLOW, NAME)
STANDALONE = fetcher.producer_job(E2E, E2E_NAME)
# A dump job's run, around every artifact's created_at below, and a dump it
# saved: the job vouches only for a dump made while it ran.
STARTED = "2026-10-31T00:00:00Z"
FINISHED = "2026-11-30T00:00:00Z"
SAVED = {"created_at": "2026-11-01T00:00:00Z"}
# A re-run of that job, after the dump was saved.
RERUN = {"started": "2026-11-02T00:00:00Z", "finished": "2026-11-03T00:00:00Z"}
# A merge group into dev runs Backend CI through the queue entrypoint, whose
# calling job prefixes every called job's name.
QUEUE = ".github/workflows/backend-queue-ci.yml"
MAIN_QUEUE_HEAD = "gh-readonly-queue/main/pr-1-" + "a" * 40
QUEUE_HEAD = "gh-readonly-queue/dev/pr-1-" + "a" * 40
QUEUE_JOB = "backend / " + DUMP_JOB
# A real merge group's run, jobs and plan hand-off artifact (fields read only).
RECORDED = json.loads(
    (Path(__file__).resolve().parent / "fixtures/merge-group-run.json").read_text()
)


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


def queue_row(run_id, **overrides):
    """A merge group into dev, as the queue entrypoint's run reports it."""
    queued = {"event": "merge_group", "head_branch": QUEUE_HEAD, "path": QUEUE}
    return run_row(run_id, **{**queued, **overrides})


def job(
    run_id,
    name=DUMP_JOB,
    status="completed",
    conclusion="success",
    started=STARTED,
    finished=FINISHED,
):
    return {
        "name": name,
        "run_id": run_id,
        "status": status,
        "conclusion": conclusion,
        "started_at": started,
        "completed_at": finished,
    }


def jobs_at(run_id, page=1):
    return f"{API}/runs/{run_id}/jobs?filter=latest&per_page=100&page={page}"


def jobs_reply(*jobs):
    return {"total_count": len(jobs), "jobs": list(jobs)}


def done(run_id, name=DUMP_JOB):
    """A run's jobs once its dump job has succeeded: it and an unrelated one."""
    return jobs_reply(job(run_id, "changes"), job(run_id, name))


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
    def test_a_push_or_pull_request_of_this_repository_whose_dump_job_succeeded(self):
        good = {
            "jobs": [job(1, "changes"), job(1)],
            "producer": BACKEND,
            "artifact": SAVED,
        }
        self.assertTrue(fetcher.eligible(run_row(1), "owner/repo", **good))
        # The run's own outcome is not read: still going, or red elsewhere.
        # A pull request whose head is this repository, on any branch, too.
        for change in (
            {"status": "in_progress", "conclusion": None},
            {"status": "completed", "conclusion": "failure"},
            {"event": "pull_request", "head_branch": "feature"},
            {"head_branch": "main"},
        ):
            run = run_row(1, **change)
            self.assertTrue(fetcher.eligible(run, "owner/repo", **good), change)
        # A merge group into dev, through the queue entrypoint, whose prefixed
        # dump job succeeded: approved, queued code of this repository.
        queued = {**good, "jobs": [job(1, "backend / changes"), job(1, QUEUE_JOB)]}
        self.assertTrue(fetcher.eligible(queue_row(1), "owner/repo", **queued))
        # The prefixed name only in a merge group, the plain one only outside.
        self.assertFalse(fetcher.eligible(queue_row(1), "owner/repo", **good))
        self.assertFalse(fetcher.eligible(run_row(1), "owner/repo", **queued))
        # Only a queue branch of dev itself, in GitHub's exact form.
        for head in (
            "gh-readonly-queue/dev/x",
            "gh-readonly-queue/dev/feature/pr-1-" + "a" * 40,
            QUEUE_HEAD + "0",
            "gh-readonly-queue/dev-next/pr-1-" + "a" * 40,
        ):
            run = queue_row(1, head_branch=head)
            self.assertFalse(fetcher.eligible(run, "owner/repo", **queued), head)
        # Any other merge group is not: the direct workflow, or no dev queue.
        for change in (
            {"event": "merge_group"},
            {"event": "merge_group", "path": QUEUE},
            {"event": "merge_group", "head_branch": QUEUE_HEAD},
            {"event": "workflow_dispatch"},
            {"event": "pull_request", "head_repository": {"full_name": "fork/repo"}},
            {"path": ".github/workflows/other.yml"},
            {"head_repository": {"full_name": "fork/repo"}},
            {"head_repository": None},
            {"repository": {"full_name": "other/repo"}},
        ):
            run = run_row(1, **change)
            self.assertFalse(fetcher.eligible(run, "owner/repo", **good), change)
        # Without the dump job's word no run is eligible, a successful one too.
        self.assertFalse(fetcher.eligible(run_row(1), "owner/repo"))
        self.assertFalse(fetcher.eligible(run_row(1), "owner/repo", jobs=[job(1)]))
        self.assertFalse(fetcher.eligible(run_row(1), "owner/repo", producer=BACKEND))

    def test_each_refusal_is_named_and_agrees_with_eligible(self):
        good = {"jobs": [job(1)], "producer": BACKEND, "artifact": SAVED}
        self.assertEqual(fetcher.rejected(run_row(1), "owner/repo", **good), [])
        fork = "fork or other repository"
        event = "not a push, pull request or merge group"
        queue = "not a dev merge group"
        for change, reasons in (
            ({"event": "merge_group"}, [queue, "other workflow"]),
            ({"event": "merge_group", "path": QUEUE}, [queue]),
            ({"event": "merge_group", "head_branch": QUEUE_HEAD}, ["other workflow"]),
            ({"event": "workflow_dispatch"}, [event]),
            ({"path": ".github/workflows/other.yml"}, ["other workflow"]),
            ({"head_repository": {"full_name": "fork/repo"}}, [fork]),
            ({"head_repository": None}, [fork]),
            ({"repository": {"full_name": "other/repo"}}, ["other repository"]),
            (
                {"event": "workflow_dispatch", "head_repository": None},
                [event, fork],
            ),
        ):
            run = run_row(1, **change)
            with self.subTest(change=change):
                self.assertEqual(fetcher.rejected(run, "owner/repo", **good), reasons)
                self.assertFalse(fetcher.eligible(run, "owner/repo", **good))
        # E2E workflow dumps: its own path and unprefixed shard-3 job, from dev
        # pushes and fork-free dev merge groups.
        good = {"jobs": [job(1, E2E_JOB)], "producer": STANDALONE, "artifact": SAVED}
        run = run_row(1, path=E2E)
        self.assertEqual(fetcher.rejected(run, "owner/repo", E2E, **good), [])
        queue_run = run_row(1, path=E2E, event="merge_group", head_branch=QUEUE_HEAD)
        self.assertEqual(fetcher.rejected(queue_run, "owner/repo", E2E, **good), [])
        self.assertTrue(fetcher.eligible(queue_run, "owner/repo", E2E, **good))
        for change, reasons in (
            ({"path": fetcher.WORKFLOW}, ["other workflow"]),
            ({"event": "pull_request"}, ["not a push or merge group"]),
            ({"head_branch": "main"}, ["not dev"]),
            (
                {"event": "pull_request", "head_branch": "main", "conclusion": None},
                ["not a push or merge group", "not dev"],
            ),
            (
                {"event": "merge_group", "head_branch": MAIN_QUEUE_HEAD},
                ["not a dev merge group"],
            ),
            (
                {
                    "event": "merge_group",
                    "head_branch": QUEUE_HEAD,
                    "head_repository": {"full_name": "fork/repo"},
                },
                ["fork or other repository"],
            ),
            (
                {"event": "merge_group", "head_branch": QUEUE_HEAD, "path": QUEUE},
                ["other workflow"],
            ),
        ):
            run = run_row(1, **{"path": E2E, **change})
            with self.subTest(workflow=E2E, change=change):
                self.assertEqual(
                    fetcher.rejected(run, "owner/repo", E2E, **good), reasons
                )
                self.assertFalse(fetcher.eligible(run, "owner/repo", E2E, **good))
        # A backend-prefixed job never vouches for an E2E merge-group dump.
        prefixed = {
            "jobs": [job(1, "backend / " + E2E_JOB)],
            "producer": STANDALONE,
            "artifact": SAVED,
        }
        self.assertEqual(
            fetcher.rejected(queue_run, "owner/repo", E2E, **prefixed),
            ["producer job not found"],
        )

    def test_each_refusal_by_the_dump_job_is_a_fixed_token(self):
        unreadable = "producer jobs unreadable"
        missing = "producer job not found"
        failed = "producer job not successful"
        for jobs, producer, reason in (
            (None, BACKEND, unreadable),
            ({"jobs": [job(1)]}, BACKEND, unreadable),
            ([job(1), "x"], BACKEND, unreadable),
            ([], BACKEND, missing),
            ([job(1, "changes")], BACKEND, missing),
            ([job(1, DUMP_JOB + " ")], BACKEND, missing),
            ([job(1, TEMPLATE)], STANDALONE, missing),
            ([job(1, "e2e (standalone, 2/6)")], STANDALONE, missing),
            ([job(1, "e2e (distributed, 3/6)")], STANDALONE, missing),
            ([job(1), job(1)], BACKEND, "producer job ambiguous"),
            ([job(2)], BACKEND, "producer job of another run"),
            ([job("1")], BACKEND, "producer job of another run"),
            (
                [job(1, status="in_progress", conclusion=None)],
                BACKEND,
                "producer job not finished",
            ),
            ([job(1, conclusion="failure")], BACKEND, failed),
            ([job(1, conclusion="cancelled")], BACKEND, failed),
            ([job(1, E2E_JOB, conclusion="failure")], STANDALONE, failed),
            ([job(1)], None, "no producer job known"),
            ([job(1, **RERUN)], BACKEND, "producer job did not save it"),
        ):
            with self.subTest(jobs=jobs, producer=producer):
                kw = {"jobs": jobs, "producer": producer, "artifact": SAVED}
                run = run_row(1)
                self.assertEqual(fetcher.rejected(run, "owner/repo", **kw), [reason])
                self.assertFalse(fetcher.eligible(run, "owner/repo", **kw))

    def test_only_a_dump_made_while_its_job_ran_is_vouched_for(self):
        # Artifacts belong to the run, not an attempt: a re-run's green dump
        # job whose control saved nothing leaves the first attempt's dump on
        # the run, and must not vouch for it. Times that are missing or do not
        # parse with a zone refuse it too.
        moment = SAVED["created_at"]
        for jobs, saved, ok in (
            ([job(1)], SAVED, True),
            ([job(1, started=moment, finished=moment)], SAVED, True),
            ([job(1)], {"created_at": "2026-11-01T00:00:00+00:00"}, True),
            ([job(1, **RERUN)], SAVED, False),
            ([job(1, finished="2026-10-31T12:00:00Z")], SAVED, False),
            ([job(1)], {"created_at": "2026-12-01T00:00:00Z"}, False),
            ([job(1)], None, False),
            ([job(1)], {}, False),
            ([job(1)], [SAVED], False),
            ([job(1)], {"created_at": "yesterday"}, False),
            ([job(1)], {"created_at": "2026-11-01T00:00:00"}, False),
            ([job(1)], {"created_at": 1}, False),
            ([job(1, started=None)], SAVED, False),
            ([job(1, finished=None)], SAVED, False),
            ([job(1, started="2026-10-31T00:00:00")], SAVED, False),
            ([job(1, finished="")], SAVED, False),
        ):
            with self.subTest(jobs=jobs, saved=saved):
                kw = {"jobs": jobs, "producer": BACKEND, "artifact": saved}
                run = run_row(1, status="in_progress", conclusion=None)
                self.assertEqual(
                    fetcher.rejected(run, "owner/repo", **kw),
                    [] if ok else ["producer job did not save it"],
                )
                self.assertEqual(fetcher.eligible(run, "owner/repo", **kw), ok)

    def test_eligible_accepts_exactly_what_rejected_has_no_reason_for(self):
        # Every combination of these fields and job lists, good or bad:
        # eligible() accepts exactly the runs rejected() has no reason for, so
        # the two cannot drift.
        for workflow, producer, name, accepted in (
            (fetcher.WORKFLOW, BACKEND, DUMP_JOB, 78),
            (E2E, STANDALONE, E2E_JOB, 24),
            (E2E, None, E2E_JOB, 0),
        ):
            variants = {
                "event": ["push", "pull_request", "merge_group", None],
                "head_branch": ["dev", "main", QUEUE_HEAD],
                "status": ["completed", "in_progress"],
                "conclusion": ["success", "failure", None],
                "path": [workflow, QUEUE, ".github/workflows/x.yml"],
                "head_repository": [
                    {"full_name": "owner/repo"},
                    {"full_name": "f/r"},
                    None,
                ],
                "repository": [{"full_name": "owner/repo"}, {"full_name": "o/r"}],
                "jobs": [
                    None,
                    {"jobs": [job(1, name)]},
                    [job(1, name), "x"],
                    [],
                    [job(1, "changes")],
                    [job(1, name)],
                    [job(1, "changes"), job(1, name)],
                    [job(1, "backend / " + name)],
                    [job(1, name, "in_progress", None)],
                    [job(1, name, "completed", "failure")],
                    [job(1, name), job(1, name)],
                    [job(2, name)],
                    [job(1, name, **RERUN)],
                    [job(1, name, finished=None)],
                ],
                "artifact": [SAVED, None, {"created_at": "2026-12-01T00:00:00Z"}],
            }
            count = 0
            for values in itertools.product(*variants.values()):
                fields = dict(zip(variants, values, strict=True))
                kw = {
                    "jobs": fields.pop("jobs"),
                    "producer": producer,
                    "artifact": fields.pop("artifact"),
                }
                run = run_row(1, **fields)
                ok = fetcher.eligible(run, "owner/repo", workflow, **kw)
                count += ok
                with self.subTest(workflow=workflow, producer=producer, run=values):
                    self.assertEqual(
                        ok,
                        fetcher.rejected(run, "owner/repo", workflow, **kw) == [],
                    )
            # Not a vacuous match: a trusted run of this repository and
            # workflow (the backend's pushes and pull requests on any of the
            # three branches and its dev merge groups through the queue
            # entrypoint, E2E's dev pushes and dev merge groups), any run
            # status or conclusion, any list with one good dump job (in a
            # backend merge group only its prefixed name, elsewhere only the
            # plain one), and only the dump saved while that job ran.
            self.assertEqual(count, accepted, workflow)


class ProducerJobTest(unittest.TestCase):
    def test_each_dump_is_vouched_for_by_the_one_job_that_saved_it(self):
        self.assertTrue(BACKEND.fullmatch(DUMP_JOB))
        self.assertIsNone(BACKEND.fullmatch(DUMP_JOB + " (2)"))
        # The backend dump's job is the same whatever its name.
        self.assertEqual(fetcher.producer_job(fetcher.WORKFLOW, "x"), BACKEND)
        for job_name, matches in (
            ("e2e (standalone, 3/6)", True),
            ("e2e (standalone, 3/8)", True),
            ("e2e (standalone, 3/12)", True),
            ("e2e (standalone, 2/6)", False),
            ("e2e (standalone, 3/)", False),
            ("e2e (distributed, 3/6)", False),
            (TEMPLATE, False),
            ("pre / e2e (standalone, 3/6)", False),
            (DUMP_JOB, False),
        ):
            with self.subTest(job=job_name):
                self.assertEqual(STANDALONE.fullmatch(job_name) is not None, matches)
        distributed = "e2e-migrated-db-v1-distributed-" + "a" * 40
        producer = fetcher.producer_job(E2E, distributed)
        self.assertTrue(producer.fullmatch("e2e (distributed, 3/8)"))
        self.assertIsNone(producer.fullmatch(E2E_JOB))

    def test_no_known_dump_job_means_no_run_is_eligible(self):
        for workflow, name in (
            (E2E, NAME),
            (E2E, E2E_NAME[:-1]),
            (E2E, E2E_NAME.replace("standalone", "Standalone")),
            (E2E, E2E_NAME + "-pg160004"),
            (".github/workflows/other.yml", E2E_NAME),
            (".github/workflows/e2e ci.yml", "a b`|"),
        ):
            with self.subTest(workflow=workflow, name=name):
                producer = fetcher.producer_job(workflow, name)
                self.assertIsNone(producer)
                kw = {
                    "jobs": [job(1), job(1, E2E_JOB)],
                    "producer": producer,
                    "artifact": SAVED,
                }
                run = run_row(1, path=workflow)
                self.assertEqual(
                    fetcher.rejected(run, "owner/repo", workflow, **kw),
                    ["no producer job known"],
                )
                self.assertFalse(fetcher.eligible(run, "owner/repo", workflow, **kw))


class ProducerPinTest(unittest.TestCase):
    """A renamed dump job would quietly make every saved dump ineligible."""

    def test_the_workflows_still_name_and_gate_the_dump_jobs_so(self):
        backend = (ROOT / fetcher.WORKFLOW).read_text()
        self.assertIn(f"\n    name: {fetcher.BACKEND_PRODUCER}\n", backend)
        # A merge group runs it from the queue entrypoint's job "backend", so
        # the jobs API prefixes the dump job with that; the dump job saves on
        # dev merge groups that found no dump and hold no fork's pull request.
        queue = (ROOT / fetcher.QUEUE_WORKFLOW).read_text()
        caller = queue[queue.index("\n  backend:\n") :]
        caller = caller[: caller.index("\n\n  ")]
        self.assertIn(f"\n    name: {fetcher.QUEUE_JOB.removesuffix(' / ')}\n", caller)
        self.assertIn(f"\n    uses: ./{fetcher.WORKFLOW}\n", caller)
        self.assertIn(
            "|| (github.event_name == 'merge_group'"
            " && github.event.merge_group.base_ref == 'refs/heads/dev'"
            " && needs.plan.outputs.db_reused != 'true'"
            " && steps.members.outputs.save == 'true') }}",
            backend,
        )
        e2e = (ROOT / fetcher.E2E_WORKFLOW).read_text()
        self.assertIn(f"\n    name: {TEMPLATE}\n", e2e)
        # Only the control shard saves a stack's dump.
        save = e2e.index("- name: Save the database dump for later dev runs\n")
        gate = e2e[save:].splitlines()[1]
        self.assertIn(f" matrix.shard == {fetcher.CONTROL_SHARD} ", gate)
        self.assertEqual(fetcher.CONTROL_SHARD, e2e_db.CONTROL_SHARD)
        source = Path(e2e_db.__file__).read_text()
        self.assertIn(
            'f"e2e-migrated-db-v{VERSION}-{stack}-{digest.hexdigest()[:40]}"', source
        )
        for stack in e2e_db.STACKS:
            key = f"e2e-migrated-db-v{e2e_db.VERSION}-{stack}-" + "0" * 40
            with self.subTest(stack=stack):
                producer = fetcher.producer_job(fetcher.E2E_WORKFLOW, key)
                self.assertTrue(producer.fullmatch(f"e2e ({stack}, 3/6)"))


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

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "record"
        self.enterContext(mock.patch.dict("os.environ", GITHUB_REPOSITORY="owner/repo"))
        # The plan job runs these tests: keep misses out of its real summary.
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
        # A given name is used as it is: the backend's key tool is not asked.
        self.tool = self.enterContext(mock.patch.object(fetcher.subprocess, "run"))

    def serve(self, run, jobs=None):
        # One build: each zip entry is stamped with the time it was written.
        raw = record(recipe=(E2E_NAME + "-pg160004\n").encode())
        responses = {
            f"{API}/artifacts?name={E2E_NAME}&per_page=100": {
                "artifacts": [{**artifact(31, 301, raw, 3), "name": E2E_NAME}]
            },
            f"{API}/runs/301": run,
            jobs_at(301): done(301, E2E_JOB) if jobs is None else jobs,
            f"{API}/artifacts/31/zip": raw,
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
        self.serve(run_row(301, path=E2E))
        recipe, _source = fetcher.fetch(self.target, workflow=E2E, name=E2E_NAME)
        self.assertEqual(recipe, E2E_NAME + "-pg160004")
        self.tool.assert_not_called()

    def test_a_stack_dump_is_used_once_its_shard_3_passed_while_the_run_goes_on(self):
        # The shape of a dump saved while its run still had legs to finish.
        # The other stack's control leg and this stack's other legs: no say.
        self.serve(
            run_row(301, path=E2E, status="in_progress", conclusion=None),
            jobs_reply(
                job(301, "changes"),
                job(301, "e2e (standalone, 1/6)", "in_progress", None),
                job(301, E2E_JOB),
                job(301, "e2e (distributed, 3/8)", "completed", "failure"),
                job(301, "e2e (distributed, 5/8)", "queued", None),
            ),
        )
        recipe, source = fetcher.fetch(self.target, workflow=E2E, name=E2E_NAME)
        self.assertEqual(recipe, E2E_NAME + "-pg160004")
        self.assertIn("run `301`", source)

    def test_a_stack_whose_shard_3_failed_or_never_expanded_is_refused(self):
        failed = job(301, E2E_JOB, "completed", "failure")
        unexpanded = job(301, TEMPLATE, "completed", "cancelled")
        for jobs, reason in (
            (jobs_reply(failed), "producer job not successful"),
            (jobs_reply(unexpanded), "producer job not found"),
            (jobs_reply(job(301, "e2e (distributed, 3/8)")), "producer job not found"),
        ):
            with self.subTest(reason=reason):
                self.serve(
                    run_row(301, path=E2E, status="in_progress", conclusion=None),
                    jobs,
                )
                with self.assertRaises(fetcher.MissError) as caught:
                    fetcher.fetch(self.target, workflow=E2E, name=E2E_NAME)
                self.assertIn(
                    f"| 31 | 301 | push | dev | in_progress | - | {reason} |",
                    caught.exception.summary,
                )
                self.assertFalse(self.target.exists())

    def test_another_branch_is_dropped_before_any_lookup(self):
        # E2E trusts dev pushes only: a branch's dump costs no run lookup.
        raw = record()
        branch = {
            "id": 301,
            "head_branch": "feature",
            "repository_id": 7,
            "head_repository_id": 7,
        }
        listing = f"{API}/artifacts?name={E2E_NAME}&per_page=100"
        calls = []

        def api(endpoint):
            calls.append(endpoint)
            found = {**artifact(31, 301, raw, 3, workflow_run=branch), "name": E2E_NAME}
            return json.dumps({"artifacts": [found]}).encode()

        self.enterContext(mock.patch.object(fetcher, "api", api))
        with self.assertRaises(fetcher.MissError) as caught:
            fetcher.fetch(self.target, workflow=E2E, name=E2E_NAME)
        self.assertEqual(calls, [listing])
        self.assertIn(
            "| 31 | 301 | - | other | - | - | not dev or dev merge group |",
            caught.exception.summary,
        )

    def test_e2e_fetches_dump_from_dev_merge_group(self):
        raw = record(recipe=(E2E_NAME + "-pg160004\n").encode())
        workflow_run = {
            "id": 301,
            "head_branch": QUEUE_HEAD,
            "repository_id": 7,
            "head_repository_id": 7,
        }
        responses = {
            f"{API}/artifacts?name={E2E_NAME}&per_page=100": {
                "artifacts": [
                    {
                        **artifact(31, 301, raw, 3, workflow_run=workflow_run),
                        "name": E2E_NAME,
                    }
                ]
            },
            f"{API}/runs/301": run_row(
                301, path=E2E, event="merge_group", head_branch=QUEUE_HEAD
            ),
            jobs_at(301): done(301, E2E_JOB),
            f"{API}/artifacts/31/zip": raw,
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
        recipe, source = fetcher.fetch(self.target, workflow=E2E, name=E2E_NAME)
        self.assertEqual(recipe, E2E_NAME + "-pg160004")
        self.assertIn("run `301`", source)

    def test_a_run_of_any_other_workflow_is_not_eligible(self):
        good = {"jobs": [job(1, E2E_JOB)], "producer": STANDALONE, "artifact": SAVED}
        run = run_row(1, path=E2E)
        self.assertTrue(fetcher.eligible(run, "owner/repo", E2E, **good))
        self.assertFalse(fetcher.eligible(run_row(1), "owner/repo", E2E, **good))
        # A backend dev push saved it: not a dump the E2E control checked.
        self.serve(run_row(301))
        with self.assertRaises(fetcher.MissError) as caught:
            fetcher.fetch(self.target, workflow=E2E, name=E2E_NAME)
        # The report judges by, and names, the workflow that was asked for.
        report = caught.exception.summary
        self.assertIn(f"none eligible for `{E2E_NAME}`", report)
        self.assertIn(
            "| 31 | 301 | push | dev | - | success | other workflow |", report
        )
        self.assertIn(f"none from a `{E2E}` dev push", report)

    def test_the_command_line_takes_both_and_keeps_the_backend_defaults(self):
        self.serve(run_row(301, path=E2E))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fetcher.cli(
                [str(self.target), "--workflow", E2E, "--name", E2E_NAME]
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
            if isinstance(reply, Exception):
                raise reply
            return reply if isinstance(reply, bytes) else json.dumps(reply).encode()

        self.enterContext(mock.patch.object(fetcher, "api", api))
        return calls

    def test_the_newest_eligible_run_wins_over_newer_merge_groups_and_failures(self):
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
                f"{API}/runs/102": queue_row(
                    102, head_branch=QUEUE_HEAD.replace("/dev/", "/main/")
                ),
                f"{API}/runs/101": run_row(101, conclusion="failure"),
                jobs_at(101): jobs_reply(job(101, conclusion="failure")),
                f"{API}/runs/100": run_row(100),
                jobs_at(100): done(100),
                f"{API}/artifacts/10/zip": good,
            }
        )
        recipe, source = fetcher.fetch(self.target)
        self.assertEqual(recipe, RECIPE)
        self.assertIn("run `100`", source)
        self.assertEqual((self.target / "dump.sql.gz").read_bytes(), b"dump")
        self.assertNotIn(f"{API}/runs/103", calls)
        self.assertNotIn(f"{API}/artifacts/12/zip", calls)
        # A merge group into another branch is not trusted: its jobs are
        # never read.
        self.assertNotIn(jobs_at(102), calls)

    def test_other_names_and_forks_are_dropped_before_any_lookup(self):
        good = record()
        # A fork's branch can be called dev: only the repository ids count.
        fork = {
            "id": 109,
            "head_branch": "dev",
            "repository_id": 7,
            "head_repository_id": 8,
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
                        artifact(18, 107, good, 8, name=NAME + "0"),
                        artifact(10, 100, good, 1),
                    ]
                },
                f"{API}/runs/100": run_row(100),
                jobs_at(100): done(100),
                f"{API}/artifacts/10/zip": good,
            }
        )
        self.assertEqual(fetcher.fetch(self.target)[0], RECIPE)
        self.assertEqual(
            calls,
            [
                LISTING,
                f"{API}/runs/100",
                f"{API}/runs/100/jobs?filter=latest&per_page=100&page=1",
                f"{API}/artifacts/10/zip",
            ],
        )

    def test_a_pull_request_of_this_repository_saves_a_dump_any_later_run_uses(self):
        # A pull request's dump, on its own branch, is newer than the last
        # dev push's: it is used, and no older one is looked up.
        good, older = record(), record(**{"dump.sql.gz": b"older"})
        branch = {
            "id": 108,
            "head_branch": "feature",
            "repository_id": 7,
            "head_repository_id": 7,
        }
        calls = self.serve(
            {
                LISTING: {
                    "artifacts": [
                        artifact(19, 108, good, 9, workflow_run=branch),
                        artifact(10, 100, older, 1),
                    ]
                },
                f"{API}/runs/108": run_row(
                    108, event="pull_request", head_branch="feature"
                ),
                jobs_at(108): done(108),
                f"{API}/artifacts/19/zip": good,
            }
        )
        recipe, source = fetcher.fetch(self.target)
        self.assertEqual(recipe, RECIPE)
        self.assertIn("run `108`", source)
        self.assertEqual((self.target / "dump.sql.gz").read_bytes(), b"dump")
        self.assertEqual(
            calls,
            [LISTING, f"{API}/runs/108", jobs_at(108), f"{API}/artifacts/19/zip"],
        )

    def serve_recorded_group(self, *, run=None, jobs=None, saved_at=None):
        """A real dev merge group saved the newest dump under the key.

        Its run and jobs replies are recorded; the dump was made while its
        control job ran (11:16:30 to 11:26:16) unless ``saved_at`` says
        otherwise.
        """
        repository = RECORDED["run"]["repository"]["full_name"]
        os.environ["GITHUB_REPOSITORY"] = repository
        root = f"repos/{repository}/actions"
        run_id = RECORDED["run"]["id"]
        raw = record()
        saved = {
            **RECORDED["artifact"],
            "name": NAME,
            "created_at": saved_at or "2026-12-09T11:26:10Z",
            "size_in_bytes": len(raw),
            "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        }
        endpoints = [
            f"{root}/artifacts?name={NAME}&per_page=100",
            f"{root}/runs/{run_id}",
            f"{root}/runs/{run_id}/jobs?filter=latest&per_page=100&page=1",
            f"{root}/artifacts/{saved['id']}/zip",
        ]
        replies = [{"artifacts": [saved]}, run or RECORDED["run"], jobs, raw]
        if jobs is None:
            replies[2] = RECORDED["jobs"]
        calls = self.serve(dict(zip(endpoints, replies, strict=True)))
        return calls, endpoints

    def test_a_dev_merge_group_saves_a_dump_any_later_run_uses(self):
        # The queue entrypoint's run, its "backend / "-prefixed dump job, and
        # a dump that job saved: used like a dev push's.
        calls, endpoints = self.serve_recorded_group()
        recipe, source = fetcher.fetch(self.target)
        self.assertEqual(recipe, RECIPE)
        self.assertIn(f"run `{RECORDED['run']['id']}`", source)
        self.assertEqual(calls, endpoints)

    def test_a_merge_group_dump_is_refused_unless_every_check_holds(self):
        recorded = RECORDED["run"]
        control = "backend / " + DUMP_JOB

        def jobs_where(change):
            reply = json.loads(json.dumps(RECORDED["jobs"]))
            reply["jobs"] = [
                {**j, **change} if j["name"] == control else j for j in reply["jobs"]
            ]
            return reply

        main_queue = recorded["head_branch"].replace("/dev/", "/main/")
        fork = {"full_name": "fork/future-agi", "id": 1}
        for label, kw, reason in (
            # The plan's hand-off is made before the control job starts.
            (
                "plan hand-off",
                {"saved_at": RECORDED["artifact"]["created_at"]},
                "producer job did not save it",
            ),
            (
                "control failed",
                {"jobs": jobs_where({"conclusion": "failure"})},
                "producer job not successful",
            ),
            (
                "control unprefixed elsewhere",
                {"jobs": jobs_where({"name": "other / " + DUMP_JOB})},
                "producer job not found",
            ),
            (
                "queue into main",
                {"run": {**recorded, "head_branch": main_queue}},
                "not a dev merge group",
            ),
            (
                "direct workflow",
                {"run": {**recorded, "path": fetcher.WORKFLOW}},
                "other workflow",
            ),
            (
                "fork head",
                {"run": {**recorded, "head_repository": fork}},
                "fork or other repository",
            ),
        ):
            with self.subTest(label):
                calls, endpoints = self.serve_recorded_group(**kw)
                with self.assertRaises(fetcher.MissError) as caught:
                    fetcher.fetch(self.target)
                self.assertIn(f"| {reason} |", caught.exception.summary)
                self.assertNotIn(endpoints[3], calls)
                # Jobs are read only for a run trusted on its own fields.
                trusted = "run" not in kw
                self.assertEqual(endpoints[2] in calls, trusted)

    def test_only_the_newest_candidates_are_looked_up_and_size_is_capped(self):
        good = record()
        older = [
            artifact(30 + i, 300 + i, good, 20 - i) for i in range(fetcher.CANDIDATES)
        ]
        responses = {LISTING: {"artifacts": [*older, artifact(10, 100, good, 1)]}}
        for i in range(fetcher.CANDIDATES):
            run_id = 300 + i
            responses[f"{API}/runs/{run_id}"] = run_row(run_id, conclusion="failure")
            responses[jobs_at(run_id)] = jobs_reply(job(run_id, conclusion="failure"))
        calls = self.serve(responses)
        with self.assertRaisesRegex(fetcher.FetchError, "no dump") as caught:
            fetcher.fetch(self.target)
        self.assertNotIn(f"{API}/runs/100", calls)
        # Still reported, from the listing alone: no lookup is spent on it.
        report = caught.exception.summary
        self.assertIn(f"{fetcher.CANDIDATES + 1} candidate artifacts", report)
        self.assertIn(
            "| 30 | 300 | push | dev | - | failure | producer job not successful |",
            report,
        )
        self.assertIn(
            "| 10 | 100 | - | dev | - | - | not looked up: older than the newest"
            f" {fetcher.CANDIDATES} |",
            report,
        )
        big = artifact(10, 100, good, 1, size_in_bytes=fetcher.MAX_BYTES + 1)
        self.serve(
            {
                LISTING: {"artifacts": [big]},
                f"{API}/runs/100": run_row(100),
                jobs_at(100): done(100),
            }
        )
        with self.assertRaisesRegex(fetcher.FetchError, "too large"):
            fetcher.fetch(self.target)

    def test_a_dump_whose_job_succeeded_is_used_while_its_run_goes_on(self):
        good = record()
        going = run_row(100, status="in_progress", conclusion=None)
        calls = self.serve(
            {
                LISTING: {"artifacts": [artifact(10, 100, good, 1)]},
                f"{API}/runs/100": going,
                jobs_at(100): jobs_reply(
                    job(100, "changes"),
                    job(100, "plan"),
                    job(100, DUMP_JOB),
                    job(100, "test (1/40)", "in_progress", None),
                    job(100, "test (2/40)", "queued", None),
                ),
                f"{API}/artifacts/10/zip": good,
            }
        )
        recipe, source = fetcher.fetch(self.target)
        self.assertEqual(recipe, RECIPE)
        self.assertIn("run `100`", source)
        self.assertEqual(
            calls,
            [LISTING, f"{API}/runs/100", jobs_at(100), f"{API}/artifacts/10/zip"],
        )

    def test_a_dump_whose_job_succeeded_is_used_after_another_job_failed(self):
        good = record()
        red = run_row(100, status="completed", conclusion="failure")
        self.serve(
            {
                LISTING: {"artifacts": [artifact(10, 100, good, 1)]},
                f"{API}/runs/100": red,
                jobs_at(100): jobs_reply(
                    job(100, DUMP_JOB),
                    job(100, "test (7/40)", "completed", "failure"),
                ),
                f"{API}/artifacts/10/zip": good,
            }
        )
        self.assertEqual(fetcher.fetch(self.target)[0], RECIPE)

    def test_a_successful_run_is_eligible_through_its_dump_job_alone(self):
        good = record()
        green = run_row(100, status="completed")
        self.serve(
            {
                LISTING: {"artifacts": [artifact(10, 100, good, 1)]},
                f"{API}/runs/100": green,
                jobs_at(100): done(100),
                f"{API}/artifacts/10/zip": good,
            }
        )
        self.assertEqual(fetcher.fetch(self.target)[0], RECIPE)
        # A green run whose jobs do not show the dump job: refused all the same.
        self.serve(
            {
                LISTING: {"artifacts": [artifact(10, 100, good, 1)]},
                f"{API}/runs/100": green,
                jobs_at(100): jobs_reply(job(100, "changes")),
            }
        )
        with self.assertRaises(fetcher.MissError) as caught:
            fetcher.fetch(self.target.parent / "again")
        self.assertIn(
            "| 10 | 100 | push | dev | completed | success | producer job not found |",
            caught.exception.summary,
        )

    def test_a_dump_job_that_failed_or_cannot_be_told_apart_refuses_the_dump(self):
        going = run_row(100, status="in_progress", conclusion=None)
        for jobs, reason in (
            (jobs_reply(job(100, conclusion="failure")), "producer job not successful"),
            (
                jobs_reply(job(100, conclusion="cancelled")),
                "producer job not successful",
            ),
            (
                jobs_reply(job(100, status="in_progress", conclusion=None)),
                "producer job not finished",
            ),
            (jobs_reply(job(100, "changes")), "producer job not found"),
            (jobs_reply(job(100), job(100)), "producer job ambiguous"),
            (jobs_reply(job(99)), "producer job of another run"),
            ({"total_count": 1, "jobs": None}, "producer jobs unreadable"),
            ({"jobs": [job(100)]}, "producer jobs unreadable"),
            ([job(100)], "producer jobs unreadable"),
        ):
            with self.subTest(reason=reason, jobs=jobs):
                self.serve(
                    {
                        LISTING: {"artifacts": [artifact(10, 100, record(), 1)]},
                        f"{API}/runs/100": going,
                        jobs_at(100): jobs,
                    }
                )
                with self.assertRaises(fetcher.MissError) as caught:
                    fetcher.fetch(self.target)
                self.assertIn(
                    f"| 10 | 100 | push | dev | in_progress | - | {reason} |",
                    caught.exception.summary,
                )
                self.assertFalse(self.target.exists())

    def test_an_unfinished_dump_job_passes_the_turn_to_an_older_dump(self):
        old, new = record(), record(**{"dump.sql.gz": b"newer"})
        calls = self.serve(
            {
                LISTING: {
                    "artifacts": [
                        artifact(11, 101, new, 2),
                        artifact(10, 100, old, 1),
                    ]
                },
                f"{API}/runs/101": run_row(101, status="in_progress", conclusion=None),
                jobs_at(101): jobs_reply(
                    job(101, status="in_progress", conclusion=None)
                ),
                f"{API}/runs/100": run_row(100),
                jobs_at(100): done(100),
                f"{API}/artifacts/10/zip": old,
            }
        )
        recipe, source = fetcher.fetch(self.target)
        self.assertEqual(recipe, RECIPE)
        self.assertIn("run `100`", source)
        self.assertNotIn(f"{API}/artifacts/11/zip", calls)

    def test_a_rerun_dump_job_does_not_vouch_for_an_earlier_attempts_dump(self):
        # Attempt 1 saved the dump on the 3rd and its job went red; a re-run
        # of failed jobs went green on the 4th but its control saved nothing,
        # so the run still holds attempt 1's dump. The jobs read are the
        # re-run's: its job started after the dump was made.
        rerun = job(
            100, started="2026-11-04T00:00:00Z", finished="2026-11-04T01:00:00Z"
        )
        calls = self.serve(
            {
                LISTING: {"artifacts": [artifact(10, 100, record(), 3)]},
                f"{API}/runs/100": run_row(100),
                jobs_at(100): jobs_reply(job(100, "changes"), rerun),
            }
        )
        with self.assertRaises(fetcher.MissError) as caught:
            fetcher.fetch(self.target)
        self.assertIn(
            "| 10 | 100 | push | dev | - | success | producer job did not save it |",
            caught.exception.summary,
        )
        self.assertNotIn(f"{API}/artifacts/10/zip", calls)
        self.assertFalse(self.target.exists())

    def test_a_jobs_read_that_fails_refuses_the_dump_and_leaks_nothing(self):
        # Fail closed, as a failed run lookup does: no dump, never the body.
        sp = fetcher.subprocess
        for reply, shown in (
            (sp.CalledProcessError(1, "gh", stderr=b"secret body"), "CalledProcess"),
            (sp.TimeoutExpired("gh", 30, output=b"secret body"), "TimeoutExpired"),
            (b"secret body", "JSONDecodeError"),
        ):
            with self.subTest(shown=shown):
                calls = self.serve(
                    {
                        LISTING: {"artifacts": [artifact(10, 100, record(), 1)]},
                        f"{API}/runs/100": run_row(100),
                        jobs_at(100): reply,
                    }
                )
                code, out = self.main()
                self.assertEqual(code, 1)
                self.assertIn(shown, out)
                self.assertNotIn("secret", out)
                self.assertNotIn(f"{API}/artifacts/10/zip", calls)
                self.assertFalse(self.target.exists())

    def test_jobs_are_read_for_the_latest_attempt_and_every_page_counts(self):
        good = record()
        others = [job(100, f"test ({i}/100)") for i in range(100)]
        listing = {"artifacts": [artifact(10, 100, good, 1)]}
        going = run_row(100, status="in_progress", conclusion=None)
        # The dump job on the second page: both pages are read.
        calls = self.serve(
            {
                LISTING: listing,
                f"{API}/runs/100": going,
                jobs_at(100): {"total_count": 101, "jobs": others},
                jobs_at(100, 2): {"total_count": 101, "jobs": [job(100)]},
                f"{API}/artifacts/10/zip": good,
            }
        )
        self.assertEqual(fetcher.fetch(self.target)[0], RECIPE)
        self.assertEqual(
            calls,
            [
                LISTING,
                f"{API}/runs/100",
                f"{API}/runs/100/jobs?filter=latest&per_page=100&page=1",
                f"{API}/runs/100/jobs?filter=latest&per_page=100&page=2",
                f"{API}/artifacts/10/zip",
            ],
        )
        # More jobs than the pages read, or a page that ends early: not taken
        # as absent, and no page past the bound is asked for.
        for total, second in ((250, others), (101, [])):
            with self.subTest(total=total):
                calls = self.serve(
                    {
                        LISTING: listing,
                        f"{API}/runs/100": going,
                        jobs_at(100): {"total_count": total, "jobs": others},
                        jobs_at(100, 2): {"total_count": total, "jobs": second},
                    }
                )
                with self.assertRaises(fetcher.MissError) as caught:
                    fetcher.fetch(self.target.parent / str(total))
                self.assertIn(
                    "| 10 | 100 | push | dev | in_progress | -"
                    " | producer jobs unreadable |",
                    caught.exception.summary,
                )
                self.assertEqual(
                    [call for call in calls if "/jobs?" in call],
                    [jobs_at(100), jobs_at(100, 2)],
                )

    def test_no_eligible_dump_is_a_notice_and_never_a_failure_of_the_gate(self):
        self.serve(
            {
                LISTING: {"artifacts": [artifact(12, 102, record(), 3)]},
                f"{API}/runs/102": run_row(
                    102, head_repository={"full_name": "fork/repo"}
                ),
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
            "No `.github/workflows/backend-ci.yml` push, pull request or dev merge"
            " group has saved a dump under"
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
                # Its dump job still running, its dump job red, and a dispatch
                # from another repository.
                f"{API}/runs/102": run_row(102, status="in_progress", conclusion=None),
                jobs_at(102): jobs_reply(
                    job(102, status="in_progress", conclusion=None)
                ),
                f"{API}/runs/101": run_row(
                    101, status="completed", conclusion="failure"
                ),
                jobs_at(101): jobs_reply(job(101, conclusion="failure")),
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
        # The report reuses what was read: no extra API call, and the
        # dispatch's jobs are never read.
        self.assertEqual(
            calls,
            [
                LISTING,
                f"{API}/runs/102",
                jobs_at(102),
                f"{API}/runs/101",
                jobs_at(101),
                f"{API}/runs/100",
            ],
        )
        self.assertEqual(
            summary.read_text(),
            f"### Database dump: none eligible for `{NAME}`\n"
            "\n"
            "5 candidate artifacts under these migrate inputs; none from a"
            " `.github/workflows/backend-ci.yml` push, pull request or dev merge group"
            " of this repository whose"
            " dump job succeeded. Shards migrate from zero.\n"
            "2 more under this key were not listed: only the first page is read.\n"
            "\n"
            "| artifact | run | event | branch | status | conclusion"
            " | refused because |\n"
            "| --- | --- | --- | --- | --- | --- | --- |\n"
            "| 12 | 102 | push | dev | in_progress | - | producer job not finished |\n"
            "| 11 | 101 | push | dev | completed | failure"
            " | producer job not successful |\n"
            "| 10 | 100 | workflow_dispatch | dev | completed | success"
            " | not a push, pull request or merge group, other repository |\n"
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
            " | not a push, pull request or merge group |",
            report,
        )
        self.assertIn(
            "| 9 | 99 | - | other | - | - | fork or other repository |",
            report,
        )

    def test_job_names_and_states_from_the_api_are_never_repeated(self):
        hostile = "e2e`|<b>x</b>\n::error::pwned"
        self.serve(
            {
                LISTING: {"artifacts": [artifact(10, 100, record(), 1)]},
                f"{API}/runs/100": run_row(100, status="in_progress", conclusion=None),
                jobs_at(100): jobs_reply(
                    job(100, hostile, hostile, hostile),
                    job(100, DUMP_JOB + hostile),
                    job(100, DUMP_JOB, hostile, hostile),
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
        self.assertIn(
            "| 10 | 100 | push | dev | in_progress | - | producer job not finished |",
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
                jobs_at(102): jobs_reply(job(102, conclusion="failure")),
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
            "4 candidate artifacts under these migrate inputs; none from a"
            " `.github/workflows/backend-ci.yml` push, pull request or dev merge group"
            " of this repository whose"
            " dump job succeeded. Shards migrate from zero.\n"
            "\n"
            "| artifact | run | event | branch | status | conclusion"
            " | refused because |\n"
            "| --- | --- | --- | --- | --- | --- | --- |\n"
            "| 12 | 102 | push | dev | - | failure | producer job not successful |\n"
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
                jobs_at(102): jobs_reply(job(102, conclusion="failure")),
            }
        )
        self.assertEqual(self.main()[0], 1)
        self.assertEqual(
            summary.read_text(),
            "earlier\n"
            f"### Database dump: no artifact for `{NAME}`\n\n"
            "No `.github/workflows/backend-ci.yml` push, pull request or dev merge"
            " group has saved a dump under"
            " these migrate inputs, or it was deleted. Shards migrate from zero.\n\n"
            f"### Database dump: none eligible for `{NAME}`\n"
            "\n"
            "1 candidate artifact under these migrate inputs; none from a"
            " `.github/workflows/backend-ci.yml` push, pull request or dev merge group"
            " of this repository whose"
            " dump job succeeded. Shards migrate from zero.\n"
            "\n"
            "| artifact | run | event | branch | status | conclusion"
            " | refused because |\n"
            "| --- | --- | --- | --- | --- | --- | --- |\n"
            "| 12 | 102 | push | dev | - | failure | producer job not successful |\n"
            "\n",
        )

    def test_a_missing_or_unwritable_summary_keeps_stdout_and_exit_code(self):
        self.serve(
            {
                LISTING: {"artifacts": [artifact(12, 102, record(), 3)]},
                f"{API}/runs/102": run_row(102, conclusion="failure"),
                jobs_at(102): jobs_reply(job(102, conclusion="failure")),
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
                jobs_at(100): done(100),
                f"{API}/artifacts/10/zip": good,
            }
        )
        summary = self.summary_file()
        code, out = self.main()
        self.assertEqual(code, 0, out)
        self.assertIn("Saved database dump from run `100`", out)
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


class AncestorTest(unittest.TestCase):
    """A miss may migrate forward only from an ancestor it only adds migrations to."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.tool = fetcher._key_tool()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "ci@example.invalid")
        self.git("config", "user.name", "ci")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files, delete=()):
        for path, text in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        for path in delete:
            (self.repo / path).unlink()
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def walk(self, base):
        return fetcher.ancestor_names(self.repo, base, self.tool)

    def names(self, base):
        return self.walk(base)[0]

    def name_at(self, rev):
        return fetcher.entries_name(
            fetcher.key_entries(self.repo, rev, self.tool), self.tool
        )

    def test_the_name_is_the_one_the_dump_tool_saves_under(self):
        tool = self.tool
        self.assertEqual(
            fetcher.entries_name(fetcher.key_entries(ROOT, "HEAD", tool), tool),
            tool.inputs_key(ROOT),
        )

    def test_only_added_migrations_qualify_and_the_walk_stops_at_any_other_change(self):
        one = self.commit(
            {
                "futureagi/app/migrations/0001_a.py": "1",
                "futureagi/uv.lock": "lock",
                "futureagi/app/views.py": "v",
            }
        )
        two = self.commit({"futureagi/app/migrations/0002_b.py": "2"})
        # Not a migrate input: same key, so not a second candidate.
        three = self.commit({"futureagi/app/views.py": "v2"})
        self.commit({"futureagi/app/migrations/0003_c.py": "3"})
        # HEAD adds 0003 to two's (and three's) inputs, 0002 and 0003 to one's.
        self.assertEqual(
            self.names(three), [(three, self.name_at(three)), (one, self.name_at(one))]
        )
        self.assertEqual(self.name_at(two), self.name_at(three))
        # A changed lock, an edited or a deleted migration: none qualifies,
        # and nothing older is looked at.
        for change in (
            {"files": {"futureagi/uv.lock": "lock2"}},
            {"files": {"futureagi/app/migrations/0002_b.py": "2 edited"}},
            {"delete": ["futureagi/app/migrations/0001_a.py"]},
        ):
            with self.subTest(change=change):
                base = self.git("rev-parse", "HEAD")
                self.commit(change.get("files", {}), change.get("delete", ()))
                self.assertEqual(self.names(base), [])
                self.git("reset", "-q", "--hard", base)
        # A new settings file is not a migration either.
        base = self.git("rev-parse", "HEAD")
        self.commit({"futureagi/tfc/settings/extra.py": "x"})
        self.assertEqual(
            self.walk(base),
            (
                [],
                f"stopped at commit {base[:12]}: futureagi/tfc/settings/extra.py"
                " is added outside a migrations folder",
            ),
        )

    # A small settings package shaped like the real one: tfc.settings.test
    # sets the environment, star-imports the settings and builds its own
    # database; the settings publish the runtime table with globals().update.
    PACKAGE = {
        "futureagi/tfc/settings/__init__.py": "# Settings\n",
        "futureagi/tfc/settings/runtime_setting_specs.py": (
            'SPECS = {"PG_CONNECT_TIMEOUT_SECONDS": 5}\n'
        ),
        "futureagi/tfc/settings/settings.py": (
            "import os\n"
            "\n"
            "from tfc.settings.runtime_setting_specs import SPECS as _specs\n"
            "\n"
            "_runtime = dict(_specs)\n"
            "globals().update(_runtime)\n"
            "DEBUG = False\n"
            'INSTALLED_APPS = ["accounts"]\n'
            "MIGRATION_MODULES = {}\n"
            'DATABASES = {"default": {"HOST": os.getenv("PG_HOST", "pg"), "NAME": "tfc"}}\n'
            "CACHE_TIMEOUT = 30\n"
            'EXTRA_APPS = ["extra"]\n'
        ),
        "futureagi/tfc/settings/xdist_isolation.py": (
            "import os\n"
            "\n"
            "\n"
            "def isolate_xdist_worker():\n"
            '    os.environ.setdefault("PG_DB", "test")\n'
            "\n"
            "\n"
            "def other():\n"
            "    return 1\n"
        ),
        "futureagi/tfc/settings/test.py": (
            "import os\n"
            "\n"
            'os.environ.setdefault("EE_LICENSE_KEY", "test")\n'
            "from .xdist_isolation import isolate_xdist_worker\n"
            "\n"
            "isolate_xdist_worker()\n"
            "from .settings import *  # noqa: F403\n"
            "from .settings import INSTALLED_APPS\n"
            "\n"
            'DATABASES = {"default": {"NAME": os.environ.get("PG_DB", "test")}}\n'
            # EXTRA_APPS is handed to a call: read through the star import,
            # not an alias of the apps.
            'INSTALLED_APPS = [app for app in INSTALLED_APPS if "debug" not in app]\n'
            "INSTALLED_APPS += list(EXTRA_APPS)\n"
        ),
        "futureagi/accounts/migrations/0001_initial.py": "1",
        "futureagi/uv.lock": "lock",
        "futureagi/conftest.py": "conftest",
        "futureagi/pytest.ini": "[pytest]\nDJANGO_SETTINGS_MODULE = tfc.settings.test\n",
    }

    def change(self, path, old, new):
        text = (self.repo / path).read_text()
        self.assertIn(old, text)
        return {path: text.replace(old, new, 1)}

    def test_a_settings_change_that_builds_no_schema_setting_finds_an_ancestor(self):
        settings = "futureagi/tfc/settings/settings.py"
        changes = {
            "another setting": (settings, "CACHE_TIMEOUT = 30", "CACHE_TIMEOUT = 60"),
            "a new setting": (settings, "DEBUG = False", "DEBUG = False\nNEW = 1"),
            "a comment": (settings, "DEBUG = False", "# Debug.\nDEBUG = False"),
            "a def the test settings never call": (
                "futureagi/tfc/settings/xdist_isolation.py",
                "return 1",
                "return 2",
            ),
        }
        start = self.commit(self.PACKAGE)
        for what, (path, old, new) in changes.items():
            with self.subTest(what):
                files = self.change(path, old, new)
                # With a migration too: the forward migrate applies it.
                files["futureagi/accounts/migrations/0002_a.py"] = "2"
                self.commit(files)
                self.assertEqual(self.names(start), [(start, self.name_at(start))])
                self.git("reset", "-q", "--hard", start)

    def test_a_change_that_may_build_another_schema_still_migrates_from_zero(self):
        settings = "futureagi/tfc/settings/settings.py"
        specs = "futureagi/tfc/settings/runtime_setting_specs.py"
        test = "futureagi/tfc/settings/test.py"
        builds = "changes what builds the settings migrate reads"
        changes = {
            "an installed app": (
                settings,
                '["accounts"]',
                '["accounts", "x"]',
                f"settings.py {builds}",
            ),
            "the migration modules": (
                settings,
                "MIGRATION_MODULES = {}",
                'MIGRATION_MODULES = {"accounts": None}',
                f"settings.py {builds}",
            ),
            "the database": (
                settings,
                '"NAME": "tfc"',
                '"NAME": "other"',
                f"settings.py {builds}",
            ),
            # Read by the test settings only through the star import.
            "a name the test settings read from the settings": (
                settings,
                'EXTRA_APPS = ["extra"]',
                'EXTRA_APPS = ["extra", "x"]',
                f"settings.py {builds}",
            ),
            "what the test settings run before the settings": (
                "futureagi/tfc/settings/xdist_isolation.py",
                '"PG_DB", "test"',
                '"PG_DB", "other"',
                f"xdist_isolation.py {builds}",
            ),
            "the package's __init__.py": (
                "futureagi/tfc/settings/__init__.py",
                "# Settings\n",
                "X = 1\n",
                f"__init__.py {builds}",
            ),
            # globals().update can bind any name, a schema setting included,
            # so all that builds the runtime table is read; no static bound
            # on its keys is attempted.
            "a connect timeout in the runtime table": (
                specs,
                '"PG_CONNECT_TIMEOUT_SECONDS": 5',
                '"PG_CONNECT_TIMEOUT_SECONDS": 10',
                f"runtime_setting_specs.py {builds}",
            ),
            # The migrate's own settings module counts whole: a comment too.
            "the test settings": (test, "import os\n", "import os  # env\n", "test.py"),
            "a value the test settings set in the environment": (
                test,
                '"EE_LICENSE_KEY", "test"',
                '"EE_LICENSE_KEY", ""',
                "test.py",
            ),
            "the lock": ("futureagi/uv.lock", "lock", "lock2", "uv.lock is changed"),
            "conftest.py": (
                "futureagi/conftest.py",
                "conftest",
                "conftest2",
                "conftest.py is changed",
            ),
            "pytest.ini": (
                "futureagi/pytest.ini",
                "tfc.settings.test",
                "tfc.settings.settings",
                "pytest.ini is changed",
            ),
        }
        start = self.commit(self.PACKAGE)
        for what, (path, old, new, why) in changes.items():
            with self.subTest(what):
                self.commit(self.change(path, old, new))
                found, said = self.walk(start)
                self.assertEqual(found, [])
                self.assertIn(why, said)
                self.git("reset", "-q", "--hard", start)

    def test_the_real_test_settings_keep_most_settings_changes_out(self):
        # tfc.settings.test star-imports the settings: read as all of it,
        # every settings change would migrate from zero again. Read from the
        # committed files.
        settings = fetcher._load("schema_settings")
        package = ROOT / "futureagi/tfc/settings"
        part, imports, reads = settings.settings_slice(
            (package / "test.py").read_bytes(),
            settings.SCHEMA_SETTINGS,
            whole=True,
        )
        self.assertNotIn(settings.ALL, imports.values())
        # What test.py only reads from the settings: its bindings count.
        self.assertLessEqual({"CLICKHOUSE", "os"}, reads["settings"])
        source = (package / "settings.py").read_bytes()
        part, imports, _reads = settings.settings_slice(
            source, frozenset(imports["settings"]), read=frozenset(reads["settings"])
        )
        dumps = "\n".join(part)
        for name in ("INSTALLED_APPS", "DATABASES", "AUTH_USER_MODEL"):
            self.assertIn(f"id='{name}'", dumps)
        self.assertLess(len(part), len(ast.parse(source).body) / 5)
        # globals().update(...) keeps the whole runtime table in the part.
        self.assertIn("RUNTIME_NUMERIC_SETTING_SPECS", imports["runtime_setting_specs"])

    def test_the_backend_migrate_runs_under_the_test_settings(self):
        ini = (ROOT / "futureagi/pytest.ini").read_text()
        self.assertIn(
            f"DJANGO_SETTINGS_MODULE = tfc.settings.{fetcher.MIGRATE_SETTINGS}\n", ini
        )
        self.assertIn(fetcher.MIGRATE_SETTINGS, fetcher.WHOLE_SETTINGS)
        workflow = (ROOT / fetcher.WORKFLOW).read_text()
        # Neither the workflow's own env nor the plan job's names another one.
        self.assertNotIn("DJANGO_SETTINGS_MODULE", workflow.split("\njobs:\n", 1)[0])
        plan = workflow.split("\n  plan:\n", 1)[1].split("\n  test:\n", 1)[0]
        self.assertNotIn("DJANGO_SETTINGS_MODULE", plan)
        actions = ROOT / ".github/actions/backend-test-packages"
        seed = (actions / "database/seed.sh").read_text()
        self.assertIn("uv run pytest .ci/migrated_db.py", seed)
        for path in actions.rglob("*"):
            if path.is_file():
                with self.subTest(path.name):
                    self.assertNotIn("DJANGO_SETTINGS_MODULE", path.read_text())

    def test_ee_loader_changes_outside_migrate_slice_keep_backend_ancestor(self):
        ee_loader = (
            "import os\n\n"
            'CLOUD_DEPLOYMENTS = frozenset({"us", "eu"})\n'
            'USAGE_TEMPORAL_MODULES = ("ee.usage",)\n\n'
            "def has_ee():\n"
            '    return os.getenv("OSS") != "true"\n\n'
            "def api_schema_public():\n"
            "    return not has_ee()\n"
        )
        base_files = {
            "futureagi/tfc/settings/test.py": "from tfc.settings.settings import *\n",
            "futureagi/tfc/settings/settings.py": (
                "from tfc.ee_loader import has_ee\n"
                'INSTALLED_APPS = ["accounts"]\n'
                'if has_ee(): INSTALLED_APPS.append("ee.usage")\n'
            ),
            "futureagi/tfc/ee_loader.py": ee_loader,
            "futureagi/accounts/migrations/0001_initial.py": "1",
        }
        start = self.commit(base_files)
        # Unrelated helper edit keeps ancestor for backend dump reuse too.
        self.commit(
            {
                "futureagi/tfc/ee_loader.py": ee_loader.replace(
                    "return not has_ee()", "return False"
                ),
                "futureagi/accounts/migrations/0002_a.py": "2",
            }
        )
        found, _why = self.walk(start)
        self.assertEqual(found, [(start, self.name_at(start))])
        # Editing has_ee stops the walk fail-closed.
        self.commit(
            {
                "futureagi/tfc/ee_loader.py": ee_loader.replace('"true"', '"1"'),
            }
        )
        found, why = self.walk(start)
        self.assertEqual(found, [])
        self.assertIn("ee_loader.py", why)

    def test_no_more_keys_than_the_fetch_tries(self):
        start = self.commit({"futureagi/accounts/migrations/0001_initial.py": "1"})
        for number in range(2, fetcher.ANCESTOR_KEYS + 3):
            start = self.commit(
                {f"futureagi/accounts/migrations/{number:04}_a.py": "a"}
            )
        self.commit({"futureagi/accounts/migrations/0099_a.py": "a"})
        found, why = self.walk(start)
        self.assertEqual(len(found), fetcher.ANCESTOR_KEYS)
        self.assertEqual(why, f"the newest {fetcher.ANCESTOR_KEYS} only")

    def test_a_commit_it_cannot_read_ends_the_walk_and_keeps_the_newer_keys(self):
        first = self.commit({"futureagi/accounts/migrations/0001_initial.py": "1"})
        second = self.commit({"futureagi/accounts/migrations/0002_a.py": "2"})
        self.commit({"futureagi/accounts/migrations/0003_a.py": "3"})
        read = fetcher.key_entries

        def key_entries(root, rev, tool):
            if rev == first:
                raise subprocess.TimeoutExpired("git", 120)
            return read(root, rev, tool)

        with mock.patch.object(fetcher, "key_entries", side_effect=key_entries):
            found, why = self.walk(second)
        self.assertEqual(found, [(second, self.name_at(second))])
        self.assertEqual(why, f"could not read commit {first[:12]} (TimeoutExpired)")

    def test_the_newest_saved_ancestor_is_fetched_and_misses_are_skipped(self):
        names = [("c3", "name-3"), ("c2", "name-2"), ("c1", "name-1"), ("c0", "name-0")]
        tried = []

        def fetch(destination, name):
            tried.append(name)
            if name == "name-3":
                raise fetcher.MissError("no dump", "")
            destination.mkdir()
            return name + "-runtime", "run `1`"

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(fetcher, "ancestor_names", return_value=(names, "x")),
            mock.patch.object(fetcher, "fetch", side_effect=fetch),
        ):
            recipe, source = fetcher.fetch_ancestor(Path(tmp) / "base", "c3", self.repo)
        self.assertEqual(recipe, "name-2-runtime")
        self.assertIn("commit `c2`", source)
        self.assertEqual(tried, ["name-3", "name-2"])

    def test_every_key_missed_migrates_from_zero_and_says_why_the_walk_stopped(self):
        names = [(f"c{i}", f"name-{i}") for i in range(2)]
        why = "stopped at commit c9: futureagi/uv.lock is changed or deleted"
        with (
            mock.patch.object(fetcher, "ancestor_names", return_value=(names, why)),
            mock.patch.object(
                fetcher, "fetch", side_effect=fetcher.MissError("no dump", "")
            ) as fetch,
            tempfile.TemporaryDirectory() as tmp,
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = fetcher.main_ancestor(Path(tmp) / "base", "c9")
        self.assertEqual(code, 1)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(
            out.getvalue(),
            f"dump-fallback: no saved dump of an ancestor among 2 keys ({why});"
            " migrating from zero\n",
        )
        # Any other error is a fallback too, never a failed plan.
        with mock.patch.object(fetcher, "fetch_ancestor", side_effect=OSError("x")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(fetcher.cli(["dest", "--ancestor-of", "c9"]), 1)
        self.assertIn("dump-fallback: OSError; migrating from zero", out.getvalue())


if __name__ == "__main__":
    unittest.main()
