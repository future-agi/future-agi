"""Credential-free checks for the early migration-leaf gate. It must say "no"
for an app with two latest migrations, and must never say "no" where Django
would say "yes": wherever it is unsure it gives no verdict and warns."""

import contextlib
import io
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import migration_leaves  # noqa: E402

REPO = HERE.parents[1]


def migration(*dependencies, extra=""):
    body = ", ".join(dependencies)
    return textwrap.dedent(
        f"""
        from django.conf import settings
        from django.db import migrations

        class Migration(migrations.Migration):
            dependencies = [{body}]
            {extra}
            operations = []
        """
    )


class Tree:
    def __init__(self, case):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name) / "futureagi"

    def app(self, folder, files, label=None):
        directory = self.root / folder / "migrations"
        directory.mkdir(parents=True)
        (directory / "__init__.py").write_text("")
        if label:
            (directory.parent / "apps.py").write_text(
                f"from django.apps import AppConfig\n\nclass C(AppConfig):\n    name = 'x'\n    label = {label!r}\n"
            )
        for name, text in files.items():
            (directory / f"{name}.py").write_text(text)
        return directory

    def run(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = migration_leaves.main(["migration_leaves.py", str(self.root)])
        return code, out.getvalue()


def chain(label, *names):
    """A straight line of migrations: each follows the one before it."""
    files, previous = {}, None
    for name in names:
        files[name] = migration(*([f"('{label}', '{previous}')"] if previous else []))
        previous = name
    return files


class MigrationLeavesTest(unittest.TestCase):
    def setUp(self):
        self.tree = Tree(self)

    def test_this_checkout_has_no_app_with_two_latest_migrations(self):
        # Only the "no" is asserted here. The plan job runs this file on every
        # candidate: a candidate the script gives no verdict on (a squashed
        # migration, a tree without the enterprise folder) must stay green.
        clashes, _warnings, _judged = migration_leaves.check(REPO / "futureagi")
        self.assertEqual(clashes, [])

    def test_the_label_of_a_real_app_whose_folder_has_another_name(self):
        self.assertEqual(
            migration_leaves.app_label(REPO / "futureagi/agentcc"), "prism"
        )
        self.assertEqual(
            migration_leaves.app_label(REPO / "futureagi/simulate"), "simulate"
        )

    def test_two_latest_migrations_is_a_no_that_names_the_app_and_both(self):
        files = chain("simulate", "0001_initial", "0002_base")
        files["0003_mine"] = migration(
            "('simulate', '0002_base')", "('accounts', '0001_initial')"
        )
        files["0003_theirs"] = migration("('simulate', '0002_base')")
        self.tree.app("simulate", files)
        self.tree.app("accounts", chain("accounts", "0001_initial", "0002_more"))
        code, out = self.tree.run()
        self.assertEqual(code, 1)
        error = [line for line in out.splitlines() if line.startswith("::error")]
        self.assertEqual(len(error), 1)
        self.assertIn("'simulate'", error[0])
        self.assertIn("0003_mine and 0003_theirs", error[0])
        self.assertRegex(error[0], r"simulate[/\\]migrations")
        # Says what to do, for someone who has never seen it.
        self.assertIn("merge the latest dev into your branch", error[0])
        self.assertIn("dependencies", error[0])
        self.assertNotIn("accounts", error[0])
        self.assertIn(
            "2 apps read, 1 with more than one latest migration, 0 without a verdict",
            out,
        )

    def test_a_merge_migration_with_two_parents_passes(self):
        files = chain("tracer", "0001_initial", "0002_base")
        files["0003_a"] = migration("('tracer', '0002_base')")
        files["0003_b"] = migration("('tracer', '0002_base')")
        files["0004_merge_a_and_b"] = migration(
            "('tracer', '0003_a')", "('tracer', '0003_b')"
        )
        self.tree.app("tracer", files)
        self.assertEqual(self.tree.run()[0], 0)

    def test_the_highest_number_is_not_the_leaf(self):
        # 0005 was renumbered late but still follows 0002; 0003 follows it.
        files = chain("tracer", "0001_initial", "0002_base")
        files["0005_late"] = migration("('tracer', '0002_base')")
        files["0003_after_late"] = migration("('tracer', '0005_late')")
        directory = self.tree.app("tracer", files)
        self.assertEqual(
            migration_leaves.leaves(directory), ("tracer", ["0003_after_late"])
        )
        self.assertEqual(self.tree.run()[0], 0)

    def test_the_label_comes_from_apps_py_when_it_sets_one(self):
        files = chain("prism", "0001_initial", "0002_base")
        files["0003_a"] = migration("('prism', '0002_base')")
        files["0003_b"] = migration(
            "('prism', '0002_base')", "('agentcc', '0001_initial')"
        )
        self.tree.app("agentcc", files, label="prism")
        code, out = self.tree.run()
        self.assertEqual(code, 1)
        self.assertIn("'prism'", out)

    def assert_no_verdict(self, reason):
        code, out = self.tree.run()
        self.assertEqual(code, 0, out)
        self.assertNotIn("::error", out)
        warning = [line for line in out.splitlines() if line.startswith("::warning")]
        self.assertEqual(len(warning), 1, out)
        self.assertIn("Django's check decides", warning[0])
        self.assertRegex(warning[0], reason)
        self.assertIn("1 without a verdict", out)

    def two_leaves(self, label="simulate"):
        files = chain(label, "0001_initial", "0002_base")
        files["0003_a"] = migration(f"('{label}', '0002_base')")
        files["0003_b"] = migration(f"('{label}', '0002_base')")
        return files

    def test_a_file_that_cannot_be_read_means_no_verdict_for_its_app_only(self):
        # Skipping the broken file would make its parent look like a leaf.
        files = chain("simulate", "0001_initial", "0002_base", "0003_next")
        files["0003_next"] = "class Migration(:\n"
        self.tree.app("simulate", files)
        self.tree.app("tracer", self.two_leaves("tracer"))
        code, out = self.tree.run()
        self.assertEqual(code, 1)  # the other app is still judged
        self.assertEqual(
            len([line for line in out.splitlines() if line.startswith("::error")]), 1
        )
        self.assertIn("'tracer'", out)
        self.assertRegex(out, r"::warning::.*0003_next\.py cannot be read")

    def test_a_file_too_deep_to_parse_means_no_verdict_not_a_crash(self):
        # A crash would exit 1, which the workflow reads as a "no".
        self.tree.app("deep", chain("deep", "0001_initial", "0002_next"))
        with mock.patch.object(
            migration_leaves.ast, "parse", side_effect=RecursionError("too deep")
        ):
            code, out = self.tree.run()
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"::warning::.*cannot be read \(RecursionError\)")

    def test_what_the_files_cannot_settle_means_no_verdict(self):
        cases = {
            "a dependency that is not a plain pair": (
                {"0003_b": migration("('simulate', '0002_base')", "PARENT")},
                "neither a plain pair",
            ),
            "dependencies built by code": (
                {
                    "0003_b": migration().replace(
                        "dependencies = []", "dependencies = BASE + []"
                    )
                },
                "not a plain list",
            ),
            "dependencies changed after they are set": (
                {
                    "0003_b": migration("('accounts', '0001_initial')")
                    + "\nMigration.dependencies.append(('simulate', '0003_a'))\n"
                },
                "more than one place",
            ),
            "a parent that is not a file here": (
                {"0003_b": migration("('simulate', '0002_gone')")},
                "not a file here",
            ),
            "a squashed migration": (
                {
                    "0003_b": migration(
                        "('simulate', '0002_base')",
                        extra="replaces = [('simulate', '0003_a')]",
                    )
                },
                "sets replaces",
            ),
            "run_before": (
                {
                    "0003_b": migration(
                        "('simulate', '0002_base')",
                        extra="run_before = [('tracer', '0001_initial')]",
                    )
                },
                "sets run_before",
            ),
            "no Migration class": (
                {"0003_b": "x = 1\n"},
                "exactly one Migration class",
            ),
            "a label that is not a plain string": (
                {},
                "label that is not a plain string",
            ),
        }
        for name, (changed, reason) in cases.items():
            with self.subTest(name=name):
                self.tree = Tree(self)
                directory = self.tree.app("simulate", {**self.two_leaves(), **changed})
                if not changed:
                    (directory.parent / "apps.py").write_text(
                        "class C:\n    label = NAME\n"
                    )
                self.assert_no_verdict(reason)

    def test_a_label_the_files_do_not_use_means_no_verdict_not_a_no(self):
        # The folder is agentcc and nothing says the label is prism: every
        # file would look like a leaf. That is the script's doubt, not a clash.
        self.tree.app(
            "agentcc", chain("prism", "0001_initial", "0002_base", "0003_next")
        )
        self.assert_no_verdict("3 migrations depend on no migration of 'agentcc'")

    def test_dependencies_on_other_apps_are_ignored(self):
        files = chain("simulate", "0001_initial", "0002_base")
        files["0003_next"] = migration(
            "('simulate', '0002_base')",
            "migrations.swappable_dependency(settings.AUTH_USER_MODEL)",
            "('accounts', '0099_not_in_this_tree')",
            "('contenttypes', '__first__')",
        )
        self.tree.app("simulate", files)
        code, out = self.tree.run()
        self.assertEqual((code, "::warning" in out), (0, False), out)

    def test_only_migration_modules_are_read(self):
        files = chain("simulate", "0001_initial", "0002_base")
        files["_helpers"] = "this is not python ("
        directory = self.tree.app("simulate", files)
        (directory / "~0003_backup.py").write_text("neither is this (")
        (directory / "notes.txt").write_text("0003")
        (directory / "data").mkdir()
        (directory / "data" / "0003_inside_a_package.py").write_text(
            migration("('simulate', '0001_initial')")
        )
        self.tree.app("sdk", {})  # a migrations package with no migration
        code, out = self.tree.run()
        self.assertEqual(code, 0, out)
        self.assertIn(
            "1 apps read, 0 with more than one latest migration, 0 without a verdict",
            out,
        )


class QueueRepo:
    """A real repository shaped like a merge group: the landed branch, then one
    "Merge pull request #N" commit per queued pull request on first parents,
    each pull request branched from the same landed base."""

    LANDED = "refs/remotes/origin/dev"
    CONFIG = ("user.name=ci", "user.email=ci@example.invalid", "commit.gpgsign=false")

    def __init__(self, case):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.repo = pathlib.Path(tmp.name)
        self.root = self.repo / "futureagi"
        self.app = self.root / "simulate" / "migrations"
        self.app.mkdir(parents=True)
        (self.app / "__init__.py").write_text("")
        self.git("init", "-q", "-b", "dev")
        self.commit(chain("simulate", "0001_initial", "0002_base"), "base")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("update-ref", self.LANDED, "HEAD")
        self.git("checkout", "-q", "-b", "group")

    def git(self, *args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        command = ["git", "-C", str(self.repo)]
        for item in self.CONFIG:
            command += ["-c", item]
        return subprocess.run(
            [*command, *args],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout

    def commit(self, files, subject):
        for name, text in files.items():
            (self.app / f"{name}.py").write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", subject)

    def queue(self, number, files):
        """Branch pull request `number` from the landed base and merge it into
        the group the way the merge queue does."""
        self.git("checkout", "-q", "-b", f"pr-{number}", self.base)
        self.commit(files, f"pr {number}")
        self.git("checkout", "-q", "group")
        subject = f"Merge pull request #{number} from owner/pr-{number}"
        self.git("merge", "-q", "--no-ff", "-m", subject, f"pr-{number}")

    def land(self):
        """Everything merged so far is on the landed branch now."""
        self.git("update-ref", self.LANDED, "HEAD")

    def run(self, *options):
        argv = ["migration_leaves.py", str(self.root), *options]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = migration_leaves.main(argv)
        return code, out.getvalue()

    def run_queue(self):
        return self.run("--git", str(self.repo), "--landed", self.LANDED)


def after_base():
    return migration("('simulate', '0002_base')")


def error_line(out):
    errors = [line for line in out.splitlines() if line.startswith("::error")]
    assert len(errors) == 1, out
    return errors[0]


class QueueMessageTest(unittest.TestCase):
    """In a merge group the message names who added each latest migration.
    The verdict and the exit code never depend on it."""

    def setUp(self):
        self.group = QueueRepo(self)

    def test_a_clash_with_an_entry_ahead_says_to_wait_for_it(self):
        self.group.queue(11, {"0003_theirs": after_base()})
        self.group.queue(12, {"0003_mine": after_base()})
        code, out = self.group.run_queue()
        self.assertEqual(code, 1)
        error = error_line(out)
        self.assertIn("'simulate'", error)
        self.assertIn("0003_mine (from #12, this entry)", error)
        self.assertIn(
            "0003_theirs (from #11, ahead in the queue, not on dev yet)", error
        )
        # "Merge dev" cannot show a clash with an entry that has not landed.
        self.assertIn("Merging dev into #12 will not show this yet", error)
        self.assertIn("wait until #11 has merged", error)
        self.assertIn("Re-adding #12 before that", error)
        self.assertNotIn("merge the latest dev into your branch", error)

    def test_a_clash_with_the_landed_branch_says_to_merge_it(self):
        self.group.queue(11, {"0003_theirs": after_base()})
        self.group.land()
        self.group.queue(12, {"0003_mine": after_base()})
        code, out = self.group.run_queue()
        self.assertEqual(code, 1)
        error = error_line(out)
        self.assertIn("0003_mine (from #12, this entry)", error)
        self.assertIn("0003_theirs (already on dev)", error)
        self.assertIn("What to do: merge the latest dev into #12", error)
        self.assertIn("('simulate', '<the other migration>')", error)
        self.assertNotIn("ahead in the queue", error)

    def test_an_entry_that_adds_neither_needs_no_change(self):
        self.group.queue(11, {"0003_theirs": after_base()})
        self.group.queue(12, {"0003_mine": after_base()})
        self.group.queue(13, {})
        code, out = self.group.run_queue()
        self.assertEqual(code, 1)
        error = error_line(out)
        self.assertIn("0003_mine (from #12, ahead in the queue", error)
        self.assertIn("0003_theirs (from #11, ahead in the queue", error)
        self.assertIn("#13 adds none of these, so its branch needs no change", error)

    def test_a_group_head_that_is_not_a_queue_merge_keeps_the_plain_message(self):
        self.group.queue(11, {"0003_theirs": after_base()})
        self.group.commit({"0003_mine": after_base()}, "a direct commit")
        code, out = self.group.run_queue()
        self.assertEqual(code, 1)
        self.assertIn("merge the latest dev into your branch", error_line(out))

    def test_git_that_fails_keeps_the_plain_message_and_the_verdict(self):
        self.group.queue(11, {"0003_theirs": after_base()})
        self.group.queue(12, {"0003_mine": after_base()})
        with tempfile.TemporaryDirectory() as not_a_repo:
            for options in (
                ("--git", not_a_repo, "--landed", QueueRepo.LANDED),
                ("--git", str(self.group.repo), "--landed", "refs/heads/gone"),
            ):
                with self.subTest(options=options):
                    code, out = self.group.run(*options)
                    self.assertEqual(code, 1)
                    error = error_line(out)
                    self.assertIn("merge the latest dev into your branch", error)
                    self.assertNotIn("this entry", error)
                    self.assertIn("::notice::migration leaves: could not read", out)

    def test_no_clash_reads_no_history_and_passes(self):
        self.group.queue(11, {"0003_theirs": after_base()})
        with mock.patch.object(migration_leaves, "origins") as origins:
            code, out = self.group.run_queue()
        self.assertEqual((code, "::error" in out), (0, False), out)
        origins.assert_not_called()

    def test_options_this_copy_does_not_know_are_ignored(self):
        # Workflows pass options to the base commit's copy, which can be older.
        code, out = self.group.run("--from-a-later-copy=1")
        self.assertEqual(code, 0, out)
        self.assertIn("::warning::migration leaves: ignored unknown arguments", out)

    def test_two_entries_ahead_are_both_named(self):
        text = migration_leaves.queue_message(
            "simulate",
            pathlib.Path("futureagi/simulate/migrations"),
            ["0003_a", "0003_b", "0003_c"],
            13,
            {"0003_a": 11, "0003_b": 12, "0003_c": 13},
            "dev",
        )
        self.assertIn("#11 and #12 are not on dev", text)
        self.assertIn("wait until #11 and #12 have merged", text)

    def test_an_entry_that_adds_every_latest_migration_fixes_its_own(self):
        text = migration_leaves.queue_message(
            "simulate",
            pathlib.Path("futureagi/simulate/migrations"),
            ["0003_a", "0003_b"],
            12,
            {"0003_a": 12, "0003_b": 12},
            "dev",
        )
        self.assertIn("#12 adds all of them itself", text)


class WorkflowTest(unittest.TestCase):
    """Each workflow calls the one script before any heavy job can start."""

    def job(self, workflow, name):
        text = (REPO / ".github/workflows" / workflow).read_text()
        start = text.index(f"\n  {name}:\n")
        following = re.search(r"\n  [a-z][a-z0-9-]*:\n", text[start + 1 :])
        return (
            text[start : start + 1 + following.start()] if following else text[start:]
        )

    def test_the_backend_plan_job_runs_it_first(self):
        plan = self.job("backend-ci.yml", "plan")
        steps = plan[plan.index("\n    steps:\n") :]
        first = re.findall(r"\n      - (?:name|uses): (.+)", steps)[:2]
        self.assertEqual(first, ["actions/checkout@v4", "One latest migration per app"])
        self.assertIn(
            "run: python3 -I futureagi/.ci/migration_leaves.py futureagi\n", steps
        )
        # Every shard and the other heavy jobs wait for plan.
        # Jobs that may run on queue runners also read the pool choice
        # (queue-pool; hosted unless opted in). The shards also wait for
        # the GCE watchdog (gce).
        for job, needs in (
            ("saml-multiworker", "needs: [changes, plan, queue-pool]\n"),
            ("migrated-database", "needs: [changes, plan]\n"),
            ("agentic-eval", "needs: [changes, plan, queue-pool]\n"),
            ("test", "needs: [changes, plan, shard-runner, queue-pool, gce]\n"),
        ):
            self.assertIn(needs, self.job("backend-ci.yml", job))
        # Django's own check is still there, and the final check still needs it.
        self.assertIn(
            "run: uv run --no-sync python manage.py makemigrations --check --dry-run\n",
            self.job("backend-ci.yml", "update-safety"),
        )
        self.assertIn("update-safety,", self.job("backend-ci.yml", "backend-tests"))
        self.assertIn("plan,", self.job("backend-ci.yml", "backend-tests"))

    def test_the_e2e_changes_job_runs_the_base_copy_before_it_plans(self):
        changes = self.job("e2e-ci.yml", "changes")
        gate = changes.index("- name: One latest migration per app")
        # Before the plan step: a failed job must leave no `any` output, or
        # the legs (which run on `!cancelled()`) would start anyway.
        self.assertLess(changes.index("- uses: actions/checkout@v4"), gate)
        self.assertLess(
            gate,
            changes.index(
                "- name: Plan from the event base and complete candidate diff"
            ),
        )
        step = changes[gate : changes.index("\n      - ", gate + 1)]
        # The job never runs code from the candidate: the script comes from
        # the base commit, and reads the candidate's files as text.
        self.assertIn("script=futureagi/.ci/migration_leaves.py\n", step)
        # Which commit is "the base": the queue's base, else the commit
        # itself; for a pull request the test merge's first parent, because
        # the event's base can predate the base tip the merge was built on.
        self.assertIn("BASE_SHA: ${{ github.event.merge_group.base_sha }}\n", step)
        self.assertIn("policy=${BASE_SHA:-$GITHUB_SHA}\n", step)
        self.assertIn(
            "if [[ $GITHUB_EVENT_NAME == pull_request ]]; then\n"
            "            policy=$(git rev-parse --verify --quiet 'HEAD^1^{commit}') || policy=\n",
            step,
        )
        self.assertNotIn("pull_request.base.sha", step)
        self.assertNotIn("policy=HEAD", step)
        # Reading the candidate's files can fail (blobs come on demand):
        # that is a doubt, and a doubt passes.
        self.assertIn("if ! git show ", step)
        self.assertIn("! all_paths || ! git archive HEAD ", step)
        self.assertRegex(step, r"::warning[^\n]*\n\s+exit 0\n")
        self.assertIn(
            'git show "$policy:$script" > "$RUNNER_TEMP/migration-leaves.py"', step
        )
        self.assertIn(
            "git archive HEAD ':(glob)futureagi/**/migrations/*.py' ':(glob)futureagi/**/apps.py'",
            step,
        )
        # git archive leaves out a path the candidate marks export-ignore,
        # unless info/attributes (which outranks .gitattributes) turns it off.
        self.assertIn("git rev-parse --git-path info/attributes", step)
        self.assertIn("'* -export-ignore -export-subst'", step)
        self.assertIn('python3 -I "$RUNNER_TEMP/migration-leaves.py" futureagi', step)
        self.assertEqual(
            re.findall(r"python3 .*", step),
            ['python3 -I "$RUNNER_TEMP/migration-leaves.py" futureagi "${queue[@]}"'],
        )
        # In a merge group only, the message names who added each latest
        # migration, from this full-history checkout and the landed branch.
        # ROOT stays first, so a base copy without these options ignores them.
        self.assertIn("BASE_REF: ${{ github.event.merge_group.base_ref }}\n", step)
        self.assertIn(
            "if [[ $GITHUB_EVENT_NAME == merge_group ]]; then\n"
            '            queue=(--git "$GITHUB_WORKSPACE" --landed '
            '"refs/remotes/origin/${BASE_REF#refs/heads/}")\n',
            step,
        )
        self.assertIn("fetch-depth: 0\n", changes)
        # The final check fails when this job fails, and no leg starts.
        self.assertIn(
            'if [ "$CHANGES" != success ]; then', self.job("e2e-ci.yml", "e2e-tests")
        )
        self.assertIn(
            "needs.changes.outputs.any == 'true'", self.job("e2e-ci.yml", "e2e")
        )

    def test_the_frontend_changes_job_checks_merge_groups_before_any_job(self):
        workflow = "frontend-develop.yml"
        changes = self.job(workflow, "changes")
        gate = changes.index("- name: One latest migration per app")
        # After the landed base is resolved and fetched.
        self.assertLess(changes.index("- name: Select frontend checks"), gate)
        step = changes[gate:]
        # Merge groups only; on other events the step is skipped, not the
        # job, so nothing that needs the job is skipped with it.
        self.assertIn("if: github.event_name == 'merge_group'\n", step)
        self.assertNotIn("\n    if:", changes[: changes.index("\n    steps:\n")])
        # The script comes from the landed base; the group is read as text.
        self.assertIn("BASE_SHA: ${{ steps.landed.outputs.result }}\n", step)
        self.assertIn(
            'git show "$BASE_SHA:$script" > "$RUNNER_TEMP/migration-leaves.py"',
            step,
        )
        self.assertIn(
            "git archive HEAD ':(glob)futureagi/**/migrations/*.py' "
            "':(glob)futureagi/**/apps.py'",
            step,
        )
        self.assertIn("attributes=$(git rev-parse --git-path info/attributes)", step)
        self.assertIn("echo '* -export-ignore -export-subst' >> \"$attributes\"", step)
        self.assertRegex(step, r"::warning[^\n]*\n\s+exit 0\n")
        # Each Git read is bounded, and so is the step. A read that runs out
        # of time passes with a warning (Backend CI's required migration
        # conflict check decides), and the time the reads took is logged.
        self.assertIn("\n        timeout-minutes: 6\n", step)
        self.assertIn('timeout 150 git show "$BASE_SHA:$script"', step)
        self.assertIn("timeout 150 git archive HEAD ", step)
        self.assertIn('echo "Migration files read in $((SECONDS - started)) s', step)
        self.assertRegex(
            step,
            r"if \[\[ \$status == 124 \]\]; then\n"
            r"\s+echo \"::warning [^\n]*took over 150 seconds[^\n]*\n\s+exit 0\n",
        )
        self.assertNotIn("exit 1", step.split("status=0; started=$SECONDS", 1)[1])
        self.assertEqual(
            re.findall(r"python3 .*", step),
            ['python3 -I "$RUNNER_TEMP/migration-leaves.py" futureagi'],
        )
        # A "no" fails the changes job: no frontend job starts, and Frontend
        # Develop Pass fails.
        for job in ("quality-and-tests", "vitest", "build-check"):
            self.assertIn("\n    needs: changes\n", self.job(workflow, job))
        self.assertIn(
            "\n    needs: [changes, vitest]\n", self.job(workflow, "vitest-count")
        )
        self.assertIn(
            "success:true:success:success:success:success"
            "|success:false:skipped:skipped:skipped:skipped) exit 0 ;;",
            self.job(workflow, "frontend-develop-pass"),
        )

    def step(self, workflow, job, name):
        text = self.job(workflow, job)
        start = text.index(f"\n      - name: {name}\n")
        end = text.find("\n      - ", start + 1)
        return text[start:] if end == -1 else text[start:end]

    def run_step(self, step, cwd, **env):
        """Run a step's `run:` block the way the runner does, in bash."""
        script = []
        for line in step.split("\n        run: |\n", 1)[1].splitlines():
            if line.strip() and not line.startswith(" " * 10):
                break  # the next job's comments, after the job's last step
            script.append(line[10:])
        shell = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
        with tempfile.TemporaryDirectory() as temp:
            done = subprocess.run(
                [*shell, "\n".join(script) + "\n"],
                cwd=cwd,
                env={
                    **os.environ,
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "RUNNER_TEMP": temp,
                    **env,
                },
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        return done.returncode, done.stdout + done.stderr

    def export_ignore_group(self):
        # A group with two latest migrations, one of them marked export-ignore
        # in .gitattributes, the app's apps.py (the step's archive pathspec
        # names it, and a pathspec that matches nothing makes git archive
        # fail), and the base copy of the script at its path.
        group = QueueRepo(self)
        (group.root / "simulate" / "apps.py").write_text(
            "from django.apps import AppConfig\n\n\n"
            "class SimulateConfig(AppConfig):\n    name = 'simulate'\n"
        )
        script = group.root / ".ci" / "migration_leaves.py"
        script.parent.mkdir()
        script.write_text((HERE / "migration_leaves.py").read_text())
        (group.repo / ".gitattributes").write_text(
            "futureagi/simulate/migrations/0003_theirs.py export-ignore\n"
        )
        group.commit({"0003_mine": after_base(), "0003_theirs": after_base()}, "both")
        # The control: git archive leaves the marked file out, so a check that
        # read the files with it would see one latest migration and pass. The
        # step's own pathspecs both match, so its archive cannot fail here.
        archived = group.git(
            "archive",
            "--format=tar",
            "HEAD",
            ":(glob)futureagi/**/migrations/*.py",
            ":(glob)futureagi/**/apps.py",
        )
        self.assertIn("simulate/apps.py", archived)
        self.assertIn("0003_mine.py", archived)
        self.assertNotIn("0003_theirs.py", archived)
        # No attributes override exists before the step runs.
        attributes = (
            group.repo / group.git("rev-parse", "--git-path", "info/attributes").strip()
        )
        self.assertFalse(attributes.exists())
        return group

    def test_a_migration_marked_export_ignore_is_still_read(self):
        for workflow in ("e2e-ci.yml", "frontend-develop.yml"):
            with self.subTest(workflow=workflow):
                if workflow == "frontend-develop.yml" and not shutil.which("timeout"):
                    self.skipTest("this step needs coreutils timeout")
                # Each workflow's step gets its own repository, so it cannot
                # pass on an attributes line the other step wrote.
                group = self.export_ignore_group()
                head = group.git("rev-parse", "HEAD").strip()
                if workflow == "e2e-ci.yml":
                    env = {
                        "GITHUB_EVENT_NAME": "merge_group",
                        "GITHUB_SHA": head,
                        "GITHUB_WORKSPACE": str(group.repo),
                        "BASE_SHA": head,
                        "BASE_REF": "refs/heads/dev",
                    }
                else:
                    env = {"BASE_SHA": head}
                step = self.step(workflow, "changes", "One latest migration per app")
                code, out = self.run_step(step, group.repo, **env)
                # A doubt (a failed read or archive) exits 0 with a warning:
                # here that is a test failure, never a pass.
                self.assertNotIn("Could not read the migration files", out)
                self.assertNotIn("::warning", out)
                self.assertEqual(code, 1, out)
                error = error_line(out)
                self.assertIn("'simulate'", error)
                self.assertIn("0003_mine", error)
                self.assertIn("0003_theirs", error)


if __name__ == "__main__":
    unittest.main()
