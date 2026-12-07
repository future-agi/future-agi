#!/usr/bin/env python3
"""Stdlib-only tests for .github/workflows/admin-pr-approval.yml.

The approval must come from the approver App token, minted in the
devflow-approver environment, and never from GITHUB_TOKEN. Each step's
script runs here with a fake gh.
"""

import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / "workflows" / "admin-pr-approval.yml"
REPO = "org/repo"
HEAD = "a" * 40


def text() -> str:
    return WORKFLOW.read_text()


def job(name: str) -> str:
    """The text of one job, up to the next job."""
    body = text().split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [a-z][a-z-]*:\n", body, maxsplit=1)[0]


def step_script(job_name: str, step_name: str) -> str:
    step = job(job_name).split(f"- name: {step_name}\n", 1)[1]
    step = re.split(r"\n      - ", step, maxsplit=1)[0]
    return textwrap.dedent(step.split("run: |\n", 1)[1])


def run(script: str, env: dict, gh_cases: str = "") -> tuple[subprocess.CompletedProcess, list, str]:
    """Run a step's script with a fake gh; return (process, gh calls, GITHUB_OUTPUT)."""
    with tempfile.TemporaryDirectory() as tmp:
        log, output = Path(tmp) / "calls", Path(tmp) / "output"
        log.touch()
        output.touch()
        fake = Path(tmp) / "gh"
        fake.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{log}"\ncase "$*" in\n{gh_cases}\nesac\n')
        fake.chmod(0o755)
        done = subprocess.run(
            ["bash", "-c", script],
            env={"PATH": f"{tmp}:/usr/bin:/bin", "GITHUB_OUTPUT": str(output), **env},
            capture_output=True,
            text=True,
            check=False,
        )
        return done, log.read_text().splitlines(), output.read_text()


class TokenTests(unittest.TestCase):
    def test_github_token_cannot_write(self):
        # No job may give GITHUB_TOKEN a write scope, so it cannot be the fallback.
        # The App token's own scope is an action input: permission-<scope>: write.
        grants = re.findall(r"^\s+([a-z-]+):\s*write\b", text(), re.M)
        self.assertEqual([g for g in grants if not g.startswith("permission-")], [])

    def test_the_approval_uses_the_app_token_in_the_main_only_environment(self):
        approve = job("approve")
        self.assertIn("name: devflow-approver", approve)
        self.assertIn("GH_TOKEN: ${{ steps.approver.outputs.token }}", approve)
        self.assertNotIn("github.token", approve)
        self.assertIn("needs.admin.outputs.approve == 'true'", approve)

    def test_every_action_is_pinned_by_full_commit_sha(self):
        uses = re.findall(r"uses:\s*(\S+)", text())
        self.assertTrue(uses)
        for ref in uses:
            with self.subTest(uses=ref):
                self.assertRegex(ref, r"@[0-9a-f]{40}$")

    def test_the_key_check_runs_before_the_token_is_minted(self):
        approve = job("approve")
        self.assertLess(approve.index("Fail without the approver App key"), approve.index("create-github-app-token"))


class KeyCheckTests(unittest.TestCase):
    script = staticmethod(lambda: step_script("approve", "Fail without the approver App key"))

    def test_a_missing_secret_fails_loudly(self):
        for env in ({}, {"CLIENT_ID": "1"}, {"PRIVATE_KEY": "k"}, {"CLIENT_ID": "", "PRIVATE_KEY": ""}):
            with self.subTest(env=env):
                done, _, _ = run(self.script(), env)
                self.assertEqual(done.returncode, 1)
                self.assertIn("::error::", done.stdout)
                self.assertIn("never approves with GITHUB_TOKEN", done.stdout)

    def test_both_secrets_pass(self):
        done, _, _ = run(self.script(), {"CLIENT_ID": "1", "PRIVATE_KEY": "k"})
        self.assertEqual(done.returncode, 0, done.stdout)


CHECK_STEP = "Check that the author and the sender are admins or trusted authors"


class AdminCheckTests(unittest.TestCase):
    def check(self, author, sender, permissions, base="dev", head_ref="feat/x", trusted=None):
        """GITHUB_OUTPUT of the admin check. `trusted` is AUTO_APPROVE_LOGINS;
        None leaves it unset."""
        cases = "\n".join(f'  *"/collaborators/{login}/permission"*) echo {p} ;;' for login, p in permissions.items())
        env = {"GH_TOKEN": "x", "REPO": REPO, "AUTHOR": author, "SENDER": sender, "BASE": base, "HEAD_REF": head_ref}
        if trusted is not None:
            env["AUTO_APPROVE_LOGINS"] = trusted
        done, _, output = run(step_script("admin", CHECK_STEP), env, cases)
        self.assertEqual(done.returncode, 0, done.stderr)
        return output

    def test_admin_author_and_sender_approve(self):
        self.assertEqual(self.check("boss", "boss", {"boss": "admin"}), "approve=true\nrule=admin\n")

    def test_main_approves_only_an_admin_hotfix_branch(self):
        admin = {"boss": "admin"}
        self.assertIn("approve=true", self.check("boss", "boss", admin, "main", "fix/frontend-hotfix-login"))
        self.assertEqual(self.check("boss", "boss", admin, "main", "feat/new-page"), "")
        self.assertEqual(self.check("dev", "dev", {"dev": "write"}, "main", "hotfix/x"), "")

    def test_main_and_dev_both_trigger(self):
        self.assertIn("branches: [dev, main]", text())

    def test_the_admin_rule_runs_in_every_mode(self):
        # Devflow mode switched it off on dev once, and the devflow job then
        # withdrew every queued admin approval.
        self.assertNotIn("APPROVAL_MODE", job("admin"))
        self.assertIn("github.event.pull_request.base.ref == 'dev'", job("devflow"))

    def test_a_batch_train_rollup_starts_neither_rule(self):
        # The train App authors rollups; its own approve job judges them. Only
        # the author marks one: a writer sets a label or a branch name.
        for name in ("admin", "devflow"):
            condition = job(name).split("runs-on:", 1)[0]
            self.assertIn(
                "!(github.event.pull_request.user.type == 'Bot' && "
                "github.event.pull_request.user.login == 'futureagi-devflow-train[bot]')",
                condition,
            )
            self.assertNotIn("devflow:rollup", condition)
            self.assertNotIn("chore/devflow-train-", condition)

    def test_a_non_admin_author_or_sender_does_not(self):
        self.assertEqual(self.check("dev", "dev", {"dev": "write"}), "")
        self.assertEqual(self.check("boss", "dev", {"boss": "admin", "dev": "write"}), "")


class TrustedAuthorTests(unittest.TestCase):
    """AUTO_APPROVE_LOGINS: listed logins with write (or maintain) access
    qualify like admins, into dev only."""

    check = AdminCheckTests.check
    team = {"boss": "admin", "ann": "write", "bob": "write", "eve": "write"}

    def test_a_listed_author_and_sender_approve_with_the_trusted_rule(self):
        self.assertEqual(self.check("ann", "ann", self.team, trusted="ann,bob"), "approve=true\nrule=trusted\n")
        self.assertIn("rule=trusted", self.check("ann", "bob", self.team, trusted="ann,bob"))

    def test_an_unlisted_sender_on_a_listed_authors_branch_does_not(self):
        self.assertEqual(self.check("ann", "eve", self.team, trusted="ann"), "")

    def test_an_unlisted_non_admin_does_not(self):
        self.assertEqual(self.check("eve", "eve", self.team, trusted="ann,bob"), "")

    def test_the_authors_rule_names_the_approval(self):
        self.assertIn("rule=admin", self.check("boss", "ann", self.team, trusted="ann"))
        self.assertIn("rule=trusted", self.check("ann", "boss", self.team, trusted="ann"))

    def test_unset_or_empty_is_admins_only(self):
        for trusted in (None, "", " ", ",", " , ,"):
            with self.subTest(trusted=trusted):
                self.assertEqual(self.check("ann", "ann", self.team, trusted=trusted), "")
                self.assertEqual(self.check("boss", "boss", self.team, trusted=trusted), "approve=true\nrule=admin\n")

    def test_case_and_whitespace_in_the_list(self):
        for trusted in ("ANN", " Ann ", "bob ,  ann", "bob,\n\tann", "bob ann", ",,ann,,"):
            with self.subTest(trusted=trusted):
                self.assertIn("rule=trusted", self.check("ann", "ann", self.team, trusted=trusted))
        self.assertIn("rule=trusted", self.check("Ann", "ANN", {"Ann": "write", "ANN": "write"}, trusted="ann"))

    def test_only_whole_logins_match_literally(self):
        people = {"ann": "write", "joann": "write", "an": "write", "": "write"}
        for author, trusted in [
            ("ann", "*"),
            ("ann", "an*"),
            ("ann", "a?n"),
            ("ann", "[a]nn"),
            ("ann", "joann"),
            ("joann", "ann"),
            ("an", "ann"),
            ("", "ann,,bob"),
            ("", ","),
        ]:
            with self.subTest(author=author, trusted=trusted):
                self.assertEqual(self.check(author, author, people, trusted=trusted), "")

    def test_the_list_is_never_run_as_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "pwned"
            for trusted in (f"$(touch {marker})", f"`touch {marker}`", f"ann;touch {marker}"):
                with self.subTest(trusted=trusted):
                    self.check("ann", "ann", self.team, trusted=trusted)
                    self.assertFalse(marker.exists())

    def test_a_listed_login_needs_write_access(self):
        for permission in ("read", "none"):
            with self.subTest(permission=permission):
                self.assertEqual(self.check("ann", "ann", {"ann": permission}, trusted="ann"), "")

    def test_main_ignores_the_list(self):
        self.assertEqual(self.check("ann", "ann", self.team, "main", "hotfix/x", trusted="ann"), "")
        self.assertEqual(self.check("ann", "ann", self.team, "main", "feat/x", trusted="ann"), "")
        self.assertIn("rule=admin", self.check("boss", "boss", self.team, "main", "hotfix/x", trusted="ann"))

    def test_the_variable_reaches_the_script_only_through_env(self):
        lines = [line.strip() for line in text().splitlines() if "vars.AUTO_APPROVE_LOGINS" in line]
        self.assertEqual(lines, ["AUTO_APPROVE_LOGINS: ${{ vars.AUTO_APPROVE_LOGINS }}"] * 2)


class ApproveTests(unittest.TestCase):
    def approve(self, current, rule="admin", code=0):
        cases = f'  *"/pulls/1 --jq .head.sha"*) echo {current} ;;\n  *"-X POST"*) echo approved ;;'
        env = {"GH_TOKEN": "app", "REPO": REPO, "PR": "1", "HEAD_SHA": HEAD, "RULE": rule}
        done, calls, _ = run(step_script("approve", "Approve the head commit"), env, cases)
        self.assertEqual(done.returncode, code, done.stderr)
        return [c for c in calls if "-X POST" in c]

    def test_approves_the_event_head(self):
        posted = self.approve(HEAD)
        self.assertEqual(len(posted), 1)
        self.assertIn(f"commit_id={HEAD}", posted[0])
        self.assertIn("event=APPROVE", posted[0])

    def test_each_rule_says_why_it_approved(self):
        for rule, why in (("admin", "the author is a repository admin."), ("trusted", "the author is on the trusted-author list.")):
            with self.subTest(rule=rule):
                posted = self.approve(HEAD, rule)
                self.assertEqual(len(posted), 1)
                self.assertIn(f"body=Approved automatically: {why} The change still lands", posted[0])

    def test_an_unknown_rule_approves_nothing(self):
        for rule in ("", "write", "admin trusted"):
            with self.subTest(rule=rule):
                self.assertEqual(self.approve(HEAD, rule, code=1), [])

    def test_a_moved_head_is_not_approved(self):
        self.assertEqual(self.approve("b" * 40), [])


if __name__ == "__main__":
    unittest.main()
