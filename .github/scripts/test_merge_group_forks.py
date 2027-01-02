"""Tests for merge_group_forks.py.

Every candidate here is CONSTRUCTED: a chain of "Merge pull request #N"
commits on first parents above a landed target tip, each member's branch
commits beside it, served the way the REST compare and commit-pulls
endpoints serve them. No request leaves the process: the HTTP layer is a
fake opener that records each request.
"""

import contextlib
import hashlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import merge_group_forks as forks  # noqa: E402

REPO = "future-agi/future-agi"
FORK = "someone/future-agi"
TOKEN = "fixture-token-not-a-secret"
API = forks.API


def sha(label):
    return hashlib.sha1(label.encode()).hexdigest()


LANDED = sha("dev tip")


class Response(io.BytesIO):
    def __init__(self, payload, link=""):
        super().__init__(json.dumps(payload).encode())
        self.headers = {"Link": link}


class Candidate:
    """Members (number, head repository or None) merged in order above LANDED."""

    def __init__(self, members, branch_commits=2):
        self.compare = []
        self.pulls = {}
        below = LANDED
        self.merges = []
        for number, source in members:
            tip = below
            for index in range(branch_commits):
                child = sha(f"pr {number} commit {index}")
                self.compare.append({"sha": child, "parents": [{"sha": tip}], "commit": {"message": f"work {index}"}})
                tip = child
            merge = sha(f"merge {number} on {below}")
            self.compare.append(
                {
                    "sha": merge,
                    "parents": [{"sha": below}, {"sha": tip}],
                    "commit": {"message": f"Merge pull request #{number} from owner/branch-{number}\n\nbody"},
                }
            )
            self.pulls[tip] = [
                {
                    "number": number,
                    "head": {"sha": tip, "repo": None if source is None else {"full_name": source}},
                    "base": {"repo": {"full_name": REPO}},
                }
            ]
            self.merges.append(merge)
            below = merge
        self.head = below
        self.top = members[-1][0]

    def routes(self):
        routes = {
            f"{API}/repos/{REPO}/compare/dev...{self.head}?per_page=100": {
                "total_commits": len(self.compare),
                "merge_base_commit": {"sha": LANDED},
                "commits": self.compare,
            }
        }
        for head, pulls in self.pulls.items():
            routes[f"{API}/repos/{REPO}/commits/{head}/pulls?per_page=100"] = pulls
        return routes


def repo_payload(full_name, fork):
    """A head or base repository as the REST API embeds it (trimmed)."""
    owner, name = full_name.split("/")
    return {
        "id": 2 if fork else 1,
        "name": name,
        "full_name": full_name,
        "private": False,
        "fork": fork,
        "owner": {"login": owner, "type": "User" if fork else "Organization"},
        "html_url": f"https://github.com/{full_name}",
    }


def pull_payload(number, tip, head_repo):
    """One entry as GET /repos/{owner}/{repo}/commits/{sha}/pulls lists it
    (trimmed). A deleted fork has head.repo null and an "unknown" label."""
    owner = (head_repo or {}).get("owner", {}).get("login", "unknown")
    return {
        "url": f"{API}/repos/{REPO}/pulls/{number}",
        "id": 9000 + number,
        "number": number,
        "state": "open",
        "draft": False,
        "title": f"Change {number}",
        "user": {"login": owner, "type": "User"},
        "head": {
            "label": f"{owner}:branch-{number}",
            "ref": f"branch-{number}",
            "sha": tip,
            "user": {"login": owner},
            "repo": head_repo,
        },
        "base": {
            "label": "future-agi:dev",
            "ref": "dev",
            "sha": LANDED,
            "user": {"login": "future-agi"},
            "repo": repo_payload(REPO, fork=False),
        },
        "auto_merge": None,
        "merged_at": None,
    }


class FakeOpener:
    """Serves routes: a payload, (payload, link), or an exception to raise."""

    def __init__(self, routes):
        self.routes = routes
        self.urls = []

    def __call__(self, request, timeout):
        assert timeout == forks.REQUEST_SECONDS
        # The token rides only as an unredirected header.
        assert request.unredirected_hdrs.get("Authorization") == f"Bearer {TOKEN}"
        assert "Authorization" not in request.headers
        self.urls.append(request.full_url)
        route = self.routes.get(request.full_url)
        if route is None:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
        if isinstance(route, BaseException):
            raise route
        if isinstance(route, tuple):
            return Response(*route)
        return Response(route)


class MergeGroupForksTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def run_main(self, candidate=None, routes=None, event=None, env=None, opener=None, argv=()):
        directory = pathlib.Path(self.dir.name)
        if event is None:
            head = candidate.head if candidate else sha("x")
            top = candidate.top if candidate else 1
            base = candidate.merges[-2] if candidate and len(candidate.merges) > 1 else LANDED
            event = {
                "merge_group": {
                    "base_sha": base,
                    "head_sha": head,
                    "base_ref": "refs/heads/dev",
                    "head_ref": f"refs/heads/gh-readonly-queue/dev/pr-{top}-{base}",
                }
            }
        event_path = directory / "event.json"
        event_path.write_text(event if isinstance(event, str) else json.dumps(event))
        output = directory / "output"
        output.write_text("")
        full_env = {
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_OUTPUT": str(output),
            "GH_TOKEN": TOKEN,
        }
        full_env.update(env or {})
        if routes is None:
            routes = candidate.routes() if candidate else {}
        self.opener = opener or FakeOpener(routes)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = forks.main(full_env, lambda token: forks.GitHub(token, opener=self.opener), argv)
        self.assertEqual(code, 0)
        log = stdout.getvalue()
        self.assertNotIn(TOKEN, log)
        return output.read_text(), log

    def assertHosted(self, output, log, reason):
        self.assertEqual(output, "pool=hosted\n")
        self.assertIn("::notice title=Queue runner pool::hosted: ", log)
        self.assertIn(reason, log)

    def test_every_member_from_this_repository_selects_blacksmith(self):
        candidate = Candidate([(101, REPO), (102, REPO), (103, REPO)])
        output, log = self.run_main(candidate)
        self.assertEqual(output, "pool=blacksmith\n")
        self.assertIn("3 pull request(s) from future-agi/future-agi: #103, #102, #101", log)
        # One compare, one lookup per member.
        self.assertEqual(len(self.opener.urls), 4)

    def test_a_single_member_selects_blacksmith(self):
        output, _ = self.run_main(Candidate([(7, REPO)]))
        self.assertEqual(output, "pool=blacksmith\n")

    def test_one_fork_member_selects_hosted(self):
        output, log = self.run_main(Candidate([(101, REPO), (102, FORK), (103, REPO)]))
        self.assertHosted(output, log, f"pull request #102 comes from {FORK}")
        # Newest first, stopping at the fork: #101 is never looked up.
        self.assertEqual(len(self.opener.urls), 3)

    def test_a_fork_at_the_top_costs_two_requests(self):
        candidate = Candidate([(101, REPO), (102, REPO), (103, FORK)])
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, f"pull request #103 comes from {FORK}")
        self.assertEqual(len(self.opener.urls), 2)
        self.assertIn(f"/commits/{candidate.compare[-2]['sha']}/pulls", self.opener.urls[1])

    def test_a_fork_entry_ahead_of_base_sha_still_selects_hosted(self):
        # HEADGREEN: base_sha is the entry ahead (#201, unlanded, from a fork);
        # only the walk to the landed base sees it.
        candidate = Candidate([(201, FORK), (202, REPO)])
        self.assertEqual(candidate.merges[-2], candidate.merges[0])
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, f"pull request #201 comes from {FORK}")

    def test_a_deleted_head_repository_selects_hosted(self):
        output, log = self.run_main(Candidate([(101, REPO), (102, None)]))
        self.assertHosted(output, log, "pull request #102 has no head repository")

    def test_a_commit_that_is_not_a_member_merge_selects_hosted(self):
        candidate = Candidate([(101, REPO), (102, REPO)])
        top = next(c for c in candidate.compare if c["sha"] == candidate.head)
        top["parents"] = top["parents"][:1]
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, "is not a two-parent merge commit")

    def test_a_subject_without_a_pull_request_selects_hosted(self):
        candidate = Candidate([(101, REPO)])
        candidate.compare[-1]["commit"]["message"] = "Merge branch 'dev' into feature"
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, "names no pull request")
        self.assertEqual(len(self.opener.urls), 1)

    def test_a_pull_request_not_associated_with_the_head_selects_hosted(self):
        candidate = Candidate([(101, REPO)])
        for pulls in candidate.pulls.values():
            pulls[0]["number"] = 999
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, "pull request #101 is not associated with its head")

    def test_a_moved_head_selects_hosted(self):
        candidate = Candidate([(101, REPO)])
        for pulls in candidate.pulls.values():
            pulls[0]["head"]["sha"] = sha("pushed later")
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, "no longer has head")

    def test_a_pull_request_into_another_repository_selects_hosted(self):
        candidate = Candidate([(101, REPO)])
        for pulls in candidate.pulls.values():
            pulls[0]["base"]["repo"]["full_name"] = FORK
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, "does not target")

    def test_head_ref_naming_another_pull_request_selects_hosted(self):
        candidate = Candidate([(101, REPO), (102, REPO)])
        candidate.top = 101
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, "head_ref names pull request #101, the head merges #102")

    def test_a_short_comparison_selects_hosted(self):
        candidate = Candidate([(101, REPO), (102, REPO)])
        routes = candidate.routes()
        compare = next(iter(routes.values()))
        compare["total_commits"] += 1
        output, log = self.run_main(candidate, routes=routes)
        self.assertHosted(output, log, "the comparison listed 6 of 7 commits")

    def test_a_first_parent_outside_the_comparison_selects_hosted(self):
        candidate = Candidate([(101, REPO), (102, REPO)])
        candidate.compare = [c for c in candidate.compare if c["sha"] != candidate.merges[0]]
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, "is not in the comparison")

    def paged_routes(self, candidate, split, second_commits=None):
        """The comparison served as two pages, split after `split` commits,
        with the Link headers GitHub sends. Returns (routes, page 2 URL)."""
        routes = candidate.routes()
        first = next(iter(routes))
        payload = routes[first]
        second = f"{first}&page=2"
        commits = payload["commits"]
        routes[first] = (
            {**payload, "commits": commits[:split]},
            f'<{second}>; rel="next", <{second}>; rel="last"',
        )
        routes[second] = (
            {**payload, "commits": commits[split:] if second_commits is None else second_commits},
            f'<{first}&page=1>; rel="first", <{first}&page=1>; rel="prev"',
        )
        return routes, second

    def test_a_comparison_over_two_pages_selects_blacksmith_after_reading_both(self):
        candidate = Candidate([(101, REPO), (102, REPO), (103, REPO)])
        routes, second = self.paged_routes(candidate, 4)
        output, log = self.run_main(candidate, routes=routes)
        self.assertEqual(output, "pool=blacksmith\n")
        self.assertIn("3 pull request(s) from future-agi/future-agi: #103, #102, #101", log)
        # Both comparison pages, then one lookup per member.
        self.assertEqual(len(self.opener.urls), 5)
        self.assertEqual(self.opener.urls[1], second)

    def test_a_comparison_page_not_read_in_full_selects_hosted(self):
        candidate = Candidate([(101, REPO), (102, REPO), (103, REPO)])
        with self.subTest("the second page fails"):
            routes, second = self.paged_routes(candidate, 4)
            routes[second] = urllib.error.HTTPError(second, 502, "Bad Gateway", {}, None)
            output, log = self.run_main(candidate, routes=routes)
            self.assertHosted(output, log, "HTTP 502 at")
            self.assertEqual(len(self.opener.urls), 2)
        with self.subTest("the first page names no next page"):
            routes, _ = self.paged_routes(candidate, 4)
            first = next(iter(routes))
            routes[first] = routes[first][0]
            output, log = self.run_main(candidate, routes=routes)
            self.assertHosted(output, log, "the comparison listed 4 of 9 commits")
            self.assertEqual(len(self.opener.urls), 1)
        with self.subTest("the list shifted between pages: one commit twice, one missing"):
            routes, _ = self.paged_routes(candidate, 4, second_commits=candidate.compare[3:-1])
            output, log = self.run_main(candidate, routes=routes)
            self.assertHosted(output, log, "the comparison listed 8 of 9 commits")
            self.assertEqual(len(self.opener.urls), 2)

    def test_a_pull_request_merged_twice_in_one_candidate_selects_hosted(self):
        # Both member merges name #101; each lookup alone proves #101 from
        # this repository, so only the duplicate check rules it out.
        candidate = Candidate([(101, REPO), (102, REPO)])
        top = next(c for c in candidate.compare if c["sha"] == candidate.head)
        top["commit"]["message"] = "Merge pull request #101 from owner/branch-101\n\nbody"
        candidate.pulls[top["parents"][1]["sha"]][0]["number"] = 101
        candidate.top = 101
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, "a pull request appears twice in the candidate")
        self.assertEqual(len(self.opener.urls), 3)

    def realistic_routes(self, candidate, head_repos):
        """candidate.routes() with GitHub-shaped compare and pull payloads."""
        routes = candidate.routes()
        compare = routes[next(iter(routes))]
        compare.update({"status": "ahead", "ahead_by": len(candidate.compare), "behind_by": 0, "files": []})
        for commit in candidate.compare:
            # author is null when the commit email maps to no GitHub account.
            commit.update({"author": None, "committer": {"login": "web-flow"}, "url": f"{API}/repos/{REPO}/commits/{commit['sha']}"})
            commit["commit"].update({"author": {"name": "Dev", "email": "dev@example.com", "date": "2026-12-01T00:00:00Z"}})
        for tip, pulls in candidate.pulls.items():
            number = pulls[0]["number"]
            routes[f"{API}/repos/{REPO}/commits/{tip}/pulls?per_page=100"] = [pull_payload(number, tip, head_repos[number])]
        return routes

    def test_realistic_payloads_from_this_repository_select_blacksmith(self):
        candidate = Candidate([(101, REPO), (102, REPO)])
        own = repo_payload(REPO, fork=False)
        output, log = self.run_main(candidate, routes=self.realistic_routes(candidate, {101: own, 102: own}))
        self.assertEqual(output, "pool=blacksmith\n")
        self.assertIn("2 pull request(s) from future-agi/future-agi: #102, #101", log)

    def test_realistic_fork_payloads_select_hosted(self):
        for label, head_repo, reason in (
            ("head.repo.fork true", repo_payload(FORK, fork=True), f"pull request #101 comes from {FORK}"),
            ("deleted fork: head.repo null", None, "pull request #101 has no head repository"),
            ("head.repo without full_name", {"id": 3, "fork": True}, "pull request #101 has no head repository"),
            # GitHub returns the canonical name; any other spelling fails closed.
            (
                "full_name differs from the base only in case",
                repo_payload("Future-AGI/future-agi", fork=False),
                "pull request #101 comes from Future-AGI/future-agi",
            ),
        ):
            with self.subTest(label):
                # The fork is the entry ahead (below the top member), as under HEADGREEN.
                candidate = Candidate([(101, REPO), (102, REPO)])
                routes = self.realistic_routes(candidate, {101: head_repo, 102: repo_payload(REPO, fork=False)})
                output, log = self.run_main(candidate, routes=routes)
                self.assertHosted(output, log, reason)
                self.assertEqual(len(self.opener.urls), 3)

    def test_api_errors_select_hosted(self):
        candidate = Candidate([(101, REPO)])
        compare_url = next(iter(candidate.routes()))
        for error, reason in (
            (urllib.error.HTTPError(compare_url, 502, "Bad Gateway", {}, None), "HTTP 502 at"),
            (urllib.error.HTTPError(compare_url, 404, "Not Found", {}, None), "HTTP 404 at"),
            (urllib.error.URLError("timed out"), "URLError reading"),
            (TimeoutError("read timed out"), "TimeoutError reading"),
            (
                urllib.error.HTTPError(compare_url, 403, "Forbidden", {"X-RateLimit-Remaining": "0"}, None),
                "rate limited (HTTP 403)",
            ),
            (urllib.error.HTTPError(compare_url, 429, "Too Many Requests", {}, None), "rate limited (HTTP 429)"),
        ):
            with self.subTest(reason=reason):
                routes = candidate.routes()
                routes[compare_url] = error
                output, log = self.run_main(candidate, routes=routes)
                self.assertHosted(output, log, reason)
                self.assertNotIn("?", log.split("::hosted: ", 1)[-1])

    def test_a_failed_member_lookup_selects_hosted(self):
        candidate = Candidate([(101, REPO), (102, REPO)])
        routes = candidate.routes()
        lookup = [url for url in routes if "/pulls" in url][0]
        routes[lookup] = urllib.error.HTTPError(lookup, 500, "Server Error", {}, None)
        output, log = self.run_main(candidate, routes=routes)
        self.assertHosted(output, log, "HTTP 500 at")

    def test_malformed_payloads_select_hosted(self):
        candidate = Candidate([(101, REPO)])
        compare_url = next(iter(candidate.routes()))
        for payload in ({}, {"total_commits": "3"}, [], {"total_commits": 0, "merge_base_commit": {"sha": LANDED}, "commits": []}):
            with self.subTest(payload=payload):
                routes = candidate.routes()
                routes[compare_url] = payload
                output, _ = self.run_main(candidate, routes=routes)
                self.assertEqual(output, "pool=hosted\n")

    def test_other_events_select_hosted_without_a_request(self):
        for event_name in ("pull_request", "push", "workflow_dispatch", "schedule", ""):
            with self.subTest(event_name=event_name):
                output, log = self.run_main(Candidate([(101, REPO)]), env={"GITHUB_EVENT_NAME": event_name})
                self.assertHosted(output, log, "not a merge group")
                self.assertEqual(self.opener.urls, [])

    def test_a_bad_event_or_environment_selects_hosted_without_a_request(self):
        candidate = Candidate([(101, REPO)])
        group = {
            "base_sha": LANDED,
            "head_sha": candidate.head,
            "base_ref": "refs/heads/dev",
            "head_ref": f"refs/heads/gh-readonly-queue/dev/pr-101-{LANDED}",
        }
        for label, event, env in (
            ("no token", None, {"GH_TOKEN": ""}),
            ("no repository", None, {"GITHUB_REPOSITORY": ""}),
            ("missing event file", None, {"GITHUB_EVENT_PATH": os.path.join(self.dir.name, "absent.json")}),
            ("not JSON", "{", None),
            ("no merge_group", {"pull_request": {}}, None),
            ("short head", {"merge_group": {**group, "head_sha": "abc123"}}, None),
            ("tag base_ref", {"merge_group": {**group, "base_ref": "refs/tags/v1"}}, None),
            ("not a queue ref", {"merge_group": {**group, "head_ref": "refs/heads/feature"}}, None),
        ):
            with self.subTest(label):
                output, _ = self.run_main(candidate, event=event, env=env)
                self.assertEqual(output, "pool=hosted\n")
                self.assertEqual(self.opener.urls, [])

    def test_the_call_cap_holds_for_a_long_candidate(self):
        candidate = Candidate([(100 + n, REPO) for n in range(forks.MAX_ENTRIES + 1)], branch_commits=1)
        output, log = self.run_main(candidate)
        self.assertHosted(output, log, f"more than {forks.MAX_ENTRIES} first-parent commits")
        self.assertEqual(len(self.opener.urls), 1)

    def test_the_call_cap_holds_against_endless_pagination(self):
        candidate = Candidate([(101, REPO)])
        url = next(iter(candidate.routes()))
        page = {"total_commits": 400, "merge_base_commit": {"sha": LANDED}, "commits": candidate.compare}

        class Endless(FakeOpener):
            def __call__(self, request, timeout):
                self.urls.append(request.full_url)
                return Response(page, f'<{url}&page={len(self.urls) + 1}>; rel="next"')

        output, log = self.run_main(candidate, opener=Endless({}))
        self.assertHosted(output, log, f"more than {forks.MAX_COMPARE_PAGES} pages")
        self.assertEqual(len(self.opener.urls), forks.MAX_COMPARE_PAGES)

    def test_the_budget_refuses_the_call_past_the_cap(self):
        gh = forks.GitHub(TOKEN, opener=FakeOpener({f"{API}/x": {}}), max_calls=2)
        gh.get("/x")
        gh.get("/x")
        with self.assertRaisesRegex(forks.Hosted, "API call budget of 2"):
            gh.get("/x")
        self.assertEqual(len(gh.opener.urls), 2)

    def test_the_deadline_refuses_a_late_call(self):
        ticks = iter([0, 0, forks.DEADLINE + 1])
        gh = forks.GitHub(TOKEN, opener=FakeOpener({f"{API}/x": {}}), clock=lambda: next(ticks))
        gh.get("/x")
        with self.assertRaisesRegex(forks.Hosted, "time budget"):
            gh.get("/x")

    def test_the_token_never_leaves_the_api(self):
        candidate = Candidate([(101, REPO)])
        routes = candidate.routes()
        url = next(iter(routes))
        routes[url] = (routes[url], '<https://example.com/page2?token=1>; rel="next"')
        output, log = self.run_main(candidate, routes=routes)
        self.assertHosted(output, log, "refusing to send the token outside")
        self.assertNotIn("token=1", log)
        self.assertEqual(len(self.opener.urls), 1)

    def test_an_unexpected_error_selects_hosted(self):
        def boom(request, timeout):
            raise RuntimeError(TOKEN)

        output, log = self.run_main(Candidate([(101, REPO)]), opener=boom)
        self.assertHosted(output, log, "unexpected RuntimeError")

    def test_the_save_gate_saves_only_when_every_member_is_from_this_repository(self):
        # The control job saves a merge group's dump only on save=true.
        gate = [forks.SAVE_GATE]
        output, log = self.run_main(Candidate([(101, REPO), (102, REPO)]), argv=gate)
        self.assertEqual(output, "save=true\n")
        self.assertIn("::notice title=Database dump::saving this merge group's dump: 2 pull", log)

    def test_the_save_gate_refuses_a_group_with_a_fork_member(self):
        gate = [forks.SAVE_GATE]
        output, log = self.run_main(Candidate([(101, REPO), (102, FORK)]), argv=gate)
        self.assertEqual(output, "save=false\n")
        self.assertIn(
            f"::notice title=Database dump::not saving this merge group's dump: pull request #102 comes from {FORK}",
            log,
        )

    def test_the_save_gate_refuses_when_the_check_fails(self):
        gate = [forks.SAVE_GATE]
        candidate = Candidate([(101, REPO)])
        compare_url = next(iter(candidate.routes()))
        routes = candidate.routes()
        routes[compare_url] = urllib.error.HTTPError(compare_url, 502, "Bad Gateway", {}, None)
        output, log = self.run_main(candidate, routes=routes, argv=gate)
        self.assertEqual(output, "save=false\n")
        self.assertIn("not saving this merge group's dump: HTTP 502 at", log)

        def boom(request, timeout):
            raise RuntimeError(TOKEN)

        output, log = self.run_main(candidate, opener=boom, argv=gate)
        self.assertEqual(output, "save=false\n")
        self.assertIn("not saving this merge group's dump: unexpected RuntimeError", log)

    def test_the_save_gate_answers_nothing_for_another_event(self):
        output, log = self.run_main(
            Candidate([(101, REPO)]), env={"GITHUB_EVENT_NAME": "push"}, argv=[forks.SAVE_GATE]
        )
        self.assertEqual(output, "save=false\n")
        self.assertEqual(self.opener.urls, [])

    def test_an_unwritable_output_still_exits_zero(self):
        stdout = io.StringIO()
        env = {"GITHUB_EVENT_NAME": "push", "GITHUB_OUTPUT": self.dir.name}
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(forks.main(env), 0)
        self.assertIn("could not write the output", stdout.getvalue())

    def test_hosted_reason_is_written_to_step_summary(self):
        summary = pathlib.Path(self.dir.name) / "summary.md"
        output, _ = self.run_main(
            Candidate([(101, REPO), (102, FORK)]),
            env={"GITHUB_STEP_SUMMARY": str(summary)},
        )
        self.assertEqual(output, "pool=hosted\n")
        self.assertIn(
            f"**Queue runner pool:** `hosted` — pull request #102 comes from {FORK}",
            summary.read_text(encoding="utf-8"),
        )

    def test_paid_pool_and_save_gate_do_not_write_hosted_summary(self):
        summary = pathlib.Path(self.dir.name) / "summary.md"
        output, _ = self.run_main(
            Candidate([(101, REPO)]),
            env={"GITHUB_STEP_SUMMARY": str(summary)},
        )
        self.assertEqual(output, "pool=blacksmith\n")
        self.assertFalse(summary.exists())

        output, _ = self.run_main(
            Candidate([(101, FORK)]),
            env={"GITHUB_STEP_SUMMARY": str(summary)},
            argv=[forks.SAVE_GATE],
        )
        self.assertEqual(output, "save=false\n")
        self.assertFalse(summary.exists())

    def test_an_unwritable_step_summary_still_exits_zero(self):
        stdout = io.StringIO()
        env = {"GITHUB_EVENT_NAME": "push", "GITHUB_STEP_SUMMARY": self.dir.name}
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(forks.main(env), 0)
        self.assertIn("could not write the summary", stdout.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
