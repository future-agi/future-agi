"""Tests for devflow_train.py.

Every GitHub payload here is CONSTRUCTED in the shape of the GraphQL query in
devflow_train.build_query(), the check-runs REST endpoint and the REST responses the train reads; no train has run
yet, so there is nothing to record. The live-write tests use a fake client
that records each call.

    python3 -I .github/scripts/test_devflow_train.py
"""

import base64
import email.message
import inspect
import io
import json
import os
import pathlib
import re
import sys
import time
import unittest
import urllib.error
from unittest import mock

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import devflow_train as train

# The live job runs this file as a self-test with the repository's variables
# in its environment. No test may read them: a test that needs one sets it.
TRAIN_ENV = ("APPROVAL_MODE_TIGHT", "AUTO_APPROVE_LOGINS", "SLACK_WEBHOOK_URL", "GITHUB_STEP_SUMMARY")
_clean_env = mock.patch.dict(os.environ)


def setUpModule():
    _clean_env.start()
    for key in [k for k in os.environ if k.startswith("DEVFLOW_") or k in TRAIN_ENV]:
        del os.environ[key]


def tearDownModule():
    _clean_env.stop()

REQUIRED = [
    {"context": c, "app_id": 15368}
    for c in ("Backend Tests Pass", "E2E Tests Pass", "Python Lint Pass")
]
APP = "futureagi-devflow-train"


def sha(n: int) -> str:
    return format(n, "040x")


def run(
    name,
    conclusion="SUCCESS",
    status="COMPLETED",
    started="2026-11-26T10:00:00Z",
    app=15368,
):
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "COMPLETED" else None,
        "startedAt": started,
        "checkSuite": {"app": {"databaseId": app}},
    }


def green():
    return [run(r["context"]) for r in REQUIRED]


def pr_node(
    number,
    author="author-a",
    head=None,
    labels=(),
    files=None,
    **over,
):
    head = head or sha(number)
    if files is None:
        files = (f"futureagi/f{number}.py",)
    files = [f if isinstance(f, tuple) else (f, "MODIFIED") for f in files]
    node = {
        "id": f"PR_{number}",
        "number": number,
        "title": f"feat: change {number}",
        "body": "",
        "isDraft": False,
        "isCrossRepository": False,
        "baseRefName": "dev",
        "headRefName": f"feat/change-{number}",
        "headRefOid": head,
        "author": {"login": author},
        "mergeable": "MERGEABLE",
        "isInMergeQueue": False,
        "reviewDecision": "APPROVED",
        "changedFiles": len(files),
        "autoMergeRequest": None,
        "labels": {"nodes": [{"name": n} for n in labels]},
        "files": {"nodes": [{"path": p, "changeType": c} for p, c in files]},
        "reviews": {
            "nodes": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": head},
                    "author": {"__typename": "Bot", "login": "github-actions"},
                },
                # Before the promotion a person approves every member and rollup.
                {
                    "state": "APPROVED",
                    "commit": {"oid": head},
                    "author": {"__typename": "User", "login": "bob"},
                },
                verdict_review(head),
            ]
        },
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        "comments": {"nodes": []},
        "_check_runs": green(),
        "timelineItems": {"nodes": []},
        # Reviewer and approver -> repository permission (GitHub.attach_*).
        "_permissions": {"reviewer": "write", "bob": "write"},
    }
    node.update(over)
    return node


def view(node):
    return train.member_view(node, REQUIRED)


def without_person(node):
    """The node with no person's approval: only the bot's stays."""
    node["reviews"]["nodes"] = [
        r for r in node["reviews"]["nodes"] if (r.get("author") or {}).get("login") != "bob"
    ]
    return node


def bot_only(node):
    """Approved on the head by github-actions[bot] only."""
    return without_person(node)


# Repository permissions of the reviewers in the Verdicts tests.
WRITERS = {"reviewer": "write", "bob": "write", "carol": "write", "author-a": "admin"}


def latest(reviews, author, assigned=None):
    return train.latest_verdict(reviews, author, assigned, WRITERS)


def verdict_review(
    head,
    tier="low",
    verdict="pass",
    assoc="MEMBER",
    when="2026-11-26T11:00:00Z",
    needs_person=False,
    login="reviewer",
    tier_check="low",
):
    body = {
        "schema": "devflow-review/v1",
        "head": head,
        "tier": tier,
        "verdict": verdict,
        "needs_person": needs_person,
        "findings": [],
    }
    if tier_check is not None:
        body["tier_check"] = {"tier": tier_check, "engine": "x", "input": "diff-only"}
    return {
        "state": "COMMENTED",
        "authorAssociation": assoc,
        "submittedAt": when,
        "commit": {"oid": head},
        "author": {"__typename": "User", "login": login},
        "body": f"{train.VERDICT_MARKER}\n```json\n{json.dumps(body)}\n```",
    }


def rollup_node(
    number,
    members,
    retries=0,
    requeues=0,
    removals=0,
    removals_seen=0,
    in_queue=False,
    author=APP,
    reason="failed_checks",
    checks=None,
    held=None,
    retried_at=None,
    actor=None,
):
    # Who removed it from the queue: a person unless a test says otherwise.
    actor = actor or {"__typename": "User", "login": "maria"}
    manifest = {
        "schema": train.SCHEMA,
        "id": f"r{number}",
        "base_sha": sha(9000),
        "head_sha": sha(number),
        "parent": None,
        "retries": retries,
        "requeues": requeues,
        "removals_seen": removals_seen,
        "members": [
            {
                "pr": n,
                "head_sha": h,
                "branch": f"feat/change-{n}",
                "title": f"feat: change {n}",
            }
            for n, h in members
        ],
    }
    if held is not None:
        manifest["held"] = held
    if retried_at is not None:
        manifest["retried_at"] = retried_at
    node = pr_node(
        number,
        author=author,
        labels=(train.ROLLUP_LABEL,),
        headRefName=f"{train.BRANCH_PREFIX}r{number}",
    )
    node["author"]["__typename"] = "Bot" if author == APP else "User"
    node["body"] = train.render_manifest(manifest)
    node["isInMergeQueue"] = in_queue
    node["timelineItems"] = {
        "nodes": [
            {"__typename": "RemovedFromMergeQueueEvent", "reason": reason, "actor": actor}
            for _ in range(removals)
        ]
    }
    if checks is not None:
        node["_check_runs"] = checks
    # The members as git has them (GitHub.attach_chains).
    node["_chain"] = list(members)
    return node


DEV = sha(9000)


def data(admitted=(), rollups=(), queue=(), base_red=(), now=None, dev_migrations=None):
    return {
        "base_red": list(base_red),
        "now": now,
        "dev_migrations": dev_migrations or {},
        "repository": {
            "dev": {"target": {"oid": DEV}},
            "mergeQueue": {
                "configuration": {"mergeMethod": "MERGE"},
                "entries": {
                    "nodes": [
                        {"pullRequest": q if isinstance(q, dict) else {"number": q}}
                        for q in queue
                    ]
                }
            },
            "admitted": {"nodes": list(admitted)},
            "rollups": {"nodes": list(rollups)},
        },
    }


def cfg(**over):
    return train.Config(
        **{
            "train_login": APP,
            "max_batch": 6,
            # Most tests here are about one rollup's life; the minimum batch
            # has its own tests (MinBatch).
            "min_batch": 1,
            "max_wait_min": 20,
            "max_rollups": 4,
            "approver": "",
            "auto_approve": False,
            "tight": False,
            **over,
        }
    )


class Globs(unittest.TestCase):
    def match(self, glob, path):
        return bool(train.glob_to_regex(glob).match(path))

    def test_policy_semantics(self):
        self.assertTrue(self.match(".github/**", ".github/workflows/ci.yml"))
        self.assertTrue(self.match("**/package.json", "package.json"))
        self.assertTrue(self.match("**/package.json", "frontend/a/package.json"))
        self.assertTrue(self.match("docs/*.md", "docs/a.md"))
        self.assertFalse(self.match("docs/*.md", "docs/a/b.md"))
        self.assertTrue(self.match("**/*lock*", "frontend/yarn.lock"))
        self.assertFalse(self.match("Dockerfile*", "futureagi/Dockerfile"))
        self.assertTrue(self.match("**/Dockerfile*", "futureagi/Dockerfile.slim"))
        self.assertFalse(self.match(".github/**", "futureagi/.githubx"))

    def test_high_globs_from_policy_text(self):
        self.assertEqual(train.parse_high_globs(None), [])
        self.assertEqual(
            train.parse_high_globs(json.dumps({"high_globs": ["ee/**", "**/go.mod"]})),
            ["ee/**", "**/go.mod"],
        )
        self.assertEqual(train.parse_high_globs("{}"), [])
        with self.assertRaises(ValueError):
            train.parse_high_globs(json.dumps({"high_globs": "ee/**"}))

    def test_batch_and_rollup_defaults_are_variables(self):
        import os
        from unittest import mock

        def read():
            c = train.Config()
            return c.max_batch, c.max_rollups, c.max_queued_rollups

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(read(), (6, 4, None), "unset: queued_cap derives it")
        with mock.patch.dict(
            os.environ,
            {
                "DEVFLOW_TRAIN_MAX_BATCH": "8",
                "DEVFLOW_TRAIN_MAX_ROLLUPS": "8",
                "DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS": "20",
            },
        ):
            self.assertEqual(read(), (8, 8, 20))

    def test_floor_always_applies(self):
        # The floor is B1's floor_path; the policy file only adds globs.
        self.assertEqual(train.Config(high_globs=["ee/**"]).high_globs, ("ee/**",))
        for path in (".github/scripts/devflow_train.py", "scripts/check.py", "futureagi/.ci/x.py",
                     "e2e/scripts/shard.mjs", "futureagi/pytest.ini", "a/CODEOWNERS"):
            with self.subTest(path=path):
                reason = train.exclusion(view(pr_node(1, files=(path,))), cfg(), {})
                self.assertEqual(reason, f"high-risk path ({path}): goes alone")

    def test_a_rename_out_of_the_floor_is_a_floor_hit(self):
        node = pr_node(1, files=(("futureagi/x.yml", "RENAMED"),))
        self.assertIsNone(train.exclusion(view(node), cfg(), {}), "GraphQL has only the new path")

        class Files(train.GitHub):
            def request(self, method, path, body=None, raw=False):
                assert path == "repos/o/r/pulls/1/files?per_page=100&page=1", path
                return 200, [{"filename": "futureagi/x.yml", "previous_filename": ".github/workflows/a.yml"}]

        Files("t", "o/r").attach_rename_sources(data([node]))
        self.assertEqual(
            train.exclusion(view(node), cfg(), {}), "high-risk path (.github/workflows/a.yml): goes alone"
        )

    def test_added_migrations(self):
        files = [
            {
                "path": "futureagi/tracer/migrations/0123_add_x.py",
                "changeType": "ADDED",
            },
            {
                "path": "futureagi/tracer/migrations/0122_old.py",
                "changeType": "MODIFIED",
            },
            {"path": "futureagi/ee/usage/migrations/0007_y.py", "changeType": "ADDED"},
            {"path": "futureagi/tracer/migrations/__init__.py", "changeType": "ADDED"},
            {"path": "futureagi/tracer/models.py", "changeType": "ADDED"},
        ]
        self.assertEqual(
            train.added_migrations(files),
            {
                ("futureagi/tracer", "0123", "0123_add_x.py"),
                ("futureagi/ee/usage", "0007", "0007_y.py"),
            },
        )


class Checks(unittest.TestCase):
    QUERIES = (
        train.queue_query(),
        train.rollups_query(),
        train.candidates_query(),
        train.members_query([1, 2]),
    )

    def test_every_declared_variable_is_used(self):
        for query in self.QUERIES:
            declared = re.findall(r"\$(\w+):", query)
            for name in declared:
                with self.subTest(query=query[:60], name=name):
                    self.assertGreater(query.count(f"${name}"), 1, f"${name} is unused")

    def test_permission_is_read_again_after_the_cache_window(self):
        reads, clock = [], [0.0]

        class Perm(train.GitHub):
            def request(self, method, path, body=None, raw=False):
                reads.append(path)
                return 200, {"permission": "write"}

        gh = Perm("t", "o/r")
        self.assertEqual(gh.permission("w", lambda: clock[0]), "write")
        gh.permission("w", lambda: clock[0])
        clock[0] += train.CHECK_CACHE_SECONDS
        gh.permission("w", lambda: clock[0])
        self.assertEqual(len(reads), 2)

    def test_query_reads_no_check_runs(self):
        for query in self.QUERIES:
            self.assertNotIn("checkRuns", query)
            # The rollup state only, never its contexts (too many per head).
            self.assertNotIn("contexts", query)

    def test_member_checks_are_cached_only_while_green(self):
        reads = []
        answer = {"runs": green()}

        class Counting(train.GitHub):
            def check_runs(self, sha, required, own=None):
                reads.append(sha)
                return answer["runs"]

        gh, clock = Counting("t", "o/r"), [1000.0]
        now = lambda: clock[0]
        gh.member_check_runs(sha(1), REQUIRED, now)
        gh.member_check_runs(sha(1), REQUIRED, now)
        self.assertEqual(reads, [sha(1)], "green on the same head: read once")
        gh.member_check_runs(sha(2), REQUIRED, now)
        self.assertEqual(reads, [sha(1), sha(2)], "a new head is read")
        clock[0] += train.CHECK_CACHE_SECONDS
        gh.member_check_runs(sha(1), REQUIRED, now)
        self.assertEqual(reads.count(sha(1)), 2, "the cache expires")
        answer["runs"] = green()[:2] + [run("Python Lint Pass", status="IN_PROGRESS")]
        gh.member_check_runs(sha(3), REQUIRED, now)
        gh.member_check_runs(sha(3), REQUIRED, now)
        self.assertEqual(reads.count(sha(3)), 2, "pending is never cached")
        answer["runs"] = green()[:2] + [run("Python Lint Pass", "FAILURE")]
        gh.member_check_runs(sha(4), REQUIRED, now)
        gh.member_check_runs(sha(4), REQUIRED, now)
        self.assertEqual(
            reads.count(sha(4)), 2, "red is never cached: a re-run may fix it"
        )

    def test_rollup_checks_are_always_fresh(self):
        reads = []

        class Counting(train.GitHub):
            def check_runs(self, sha, required, own=None):
                reads.append(sha)
                return green()

        gh = Counting("t", "o/r")
        payload = data([pr_node(1)], [rollup_node(70, [(1, sha(1))])])
        gh.attach_checks(payload, REQUIRED, cfg())
        gh.attach_checks(payload, REQUIRED, cfg())
        # A member inside a rollup is read fresh every tick too: no cache.
        self.assertEqual(reads, [sha(70), sha(1), sha(70), sha(1)])
        # In the queue nothing reads them: the queue's run on the union decides.
        reads.clear()
        queued = data([pr_node(1), pr_node(2)], [rollup_node(70, [(1, sha(1))], in_queue=True)])
        gh.attach_checks(queued, REQUIRED, cfg())
        self.assertEqual(reads, [sha(2)], "only the candidate outside the rollup")
        out = train.plan(queued, REQUIRED, cfg())
        self.assertEqual(out["rollup_actions"][0]["action"], "wait")

    def test_backoff_waits_for_the_low_resource_reset(self):
        limits = {
            "core": {"remaining": 4000, "reset": 2000},
            "graphql": {"remaining": 50, "reset": 1300},
        }
        self.assertEqual(train.backoff_seconds(limits, 1000, 200), 305)
        self.assertEqual(train.backoff_seconds({"core": limits["core"]}, 1000, 200), 0)
        self.assertEqual(train.backoff_seconds({}, 1000, 200), 0)

    def test_rate_limit_headers_are_kept_per_resource(self):
        gh = train.GitHub("t", "o/r")
        gh.note_limits(
            {
                "x-ratelimit-remaining": "17",
                "x-ratelimit-reset": "99",
                "x-ratelimit-resource": "graphql",
            }
        )
        gh.note_limits({})
        self.assertEqual(gh.limits, {"graphql": {"remaining": 17, "reset": 99}})

    def test_gather_reads_every_page_and_leaves_rollups_out(self):
        rollup = pr_node(70, headRefName=train.BRANCH_PREFIX + "r70")
        pages = {
            "search": [
                [pr_node(n) for n in range(1, 26)],
                [pr_node(n) for n in range(26, 41)] + [rollup],
            ],
            "pullRequests": [[]],
            # A backed-up queue: more than one page of entries.
            "mergeQueue": [
                [{"pullRequest": {"number": n}} for n in range(100, 200)],
                [{"pullRequest": {"number": 200}}],
            ],
        }
        seen = []

        class Paged(train.GitHub):
            def request(self, method, path, body=None, raw=False):
                return 200, MERGE_RULES

            def graphql(self, query, **variables):
                seen.append(variables)
                key = "mergeQueue" if "mergeQueue" in query else "search" if "search(" in query else "pullRequests"
                index = int(variables["after"] or 0)
                page = {
                    "pageInfo": {"hasNextPage": index + 1 < len(pages[key]), "endCursor": str(index + 1)},
                    "nodes": pages[key][index],
                }
                if key == "mergeQueue":
                    return {"repository": {"dev": {"target": {"oid": DEV}}, "mergeQueue": {"entries": page}}}
                return {"search": page} if key == "search" else {"repository": {"pullRequests": page}}

        out = Paged("t", "o/r").gather()["repository"]
        self.assertEqual(out["mergeQueue"]["configuration"], {"mergeMethod": "MERGE", "maximumEntriesToBuild": 6})
        self.assertEqual([n["number"] for n in out["admitted"]["nodes"]], list(range(1, 41)))
        self.assertEqual(out["rollups"]["nodes"], [])
        self.assertEqual(out["dev"]["target"]["oid"], DEV)
        self.assertEqual(
            [e["pullRequest"]["number"] for e in out["mergeQueue"]["entries"]["nodes"]], list(range(100, 201))
        )
        query = next(v["q"] for v in seen if "q" in v)
        for part in ("repo:o/r", "is:open", "base:dev", "review:approved", "draft:false",
                     '-label:"devflow:rollup"'):
            self.assertIn(part, query)
        # Search files most green pull requests under a stale status; the
        # train reads each node's own check state instead.
        self.assertNotIn("status:", query)

    def test_rollup_members_the_search_missed_are_read_by_number(self):
        asked = []

        class Members(train.GitHub):
            def graphql(self, query, **variables):
                asked.append(re.findall(r"pullRequest\(number: (\d+)\)", query))
                return {"repository": {"pr2": {**pr_node(2), "state": "OPEN"},
                                       "pr3": {**pr_node(3), "state": "MERGED"}}}

        payload = data([pr_node(1)], [rollup_node(70, [(1, sha(1)), (2, sha(2)), (3, sha(3))])])
        Members("t", "o/r").attach_members(payload)
        self.assertEqual(asked, [["2", "3"]])
        self.assertEqual([n["number"] for n in payload["repository"]["admitted"]["nodes"]], [1, 2])

    def test_dev_migration_listings_are_read_once_per_dev_tip(self):
        reads = []

        class Listing(train.GitHub):
            def request(self, method, path, body=None, raw=False):
                reads.append(path)
                if "/simulate/" in path:
                    return 404, {"message": "Not Found"}
                return 200, [{"name": "0146_a.py", "type": "file"}, {"name": "__pycache__", "type": "dir"}]

        gh = Listing("t", "o/r")
        files = (("futureagi/tracer/migrations/0147_x.py", "ADDED"), ("futureagi/simulate/migrations/0001_y.py", "ADDED"))
        payload = data([pr_node(1, files=files)])
        gh.attach_dev_migrations(payload)
        gh.attach_dev_migrations(payload)
        self.assertEqual(payload["dev_migrations"], {"futureagi/tracer": ["0146_a.py"], "futureagi/simulate": []})
        self.assertEqual(len(reads), 2, "one listing per app while dev stays")
        self.assertIn(f"?ref={DEV}", reads[0])

    def test_excluded_old_prs_do_not_starve_newer_ones(self):
        old = [pr_node(n, isDraft=True) for n in range(1, 111)]
        result = train.plan(data(old + [pr_node(111)]), REQUIRED, cfg())
        self.assertEqual(result["eligible"], [111])
        self.assertEqual(len(result["excluded"]), 110)

    def test_checks_are_read_only_when_they_decide(self):
        self.assertTrue(train.needs_checks(pr_node(1), REQUIRED, cfg()))
        for node in (
            pr_node(1, isDraft=True),
            pr_node(1, reviewDecision="REVIEW_REQUIRED"),
            pr_node(1, isInMergeQueue=True),
        ):
            self.assertFalse(train.needs_checks(node, REQUIRED, cfg()))
        # A head whose check rollup is not green is held whatever its required
        # checks say: no REST reads for it.
        for state in ("PENDING", "FAILURE", None):
            node = pr_node(1, commits={"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]})
            with self.subTest(state=state):
                self.assertFalse(train.needs_checks(node, REQUIRED, cfg()))
                self.assertTrue(train.exclusion(view(node), cfg(), {}).startswith(train.CHECKS_NOT_GREEN))

    def test_exclusion_names_the_real_reason_before_checks(self):
        node = pr_node(1, reviewDecision="REVIEW_REQUIRED")
        node["_check_runs"] = []
        self.assertIn("no approval on this head", train.exclusion(view(node), cfg(), {}))

    def test_all_green(self):
        self.assertEqual(
            set(train.check_states(green(), REQUIRED).values()), {"success"}
        )

    def test_newer_failure_overrules_older_success(self):
        runs = green() + [
            run("Backend Tests Pass", "FAILURE", started="2026-11-26T12:00:00Z")
        ]
        self.assertEqual(
            train.check_states(runs, REQUIRED)["Backend Tests Pass"], "failure"
        )

    def test_skipped_is_ignored_and_only_skipped_is_missing(self):
        runs = [
            run("Backend Tests Pass", "SKIPPED", started="2026-11-26T12:00:00Z")
        ] + green()
        self.assertEqual(
            train.check_states(runs, REQUIRED)["Backend Tests Pass"], "success"
        )
        self.assertEqual(
            train.check_states([run("Backend Tests Pass", "SKIPPED")], REQUIRED)[
                "Backend Tests Pass"
            ],
            "missing",
        )

    def test_other_app_does_not_count(self):
        self.assertEqual(
            train.check_states([run("Backend Tests Pass", app=999)], REQUIRED)[
                "Backend Tests Pass"
            ],
            "missing",
        )

    def test_queued_rerun_is_pending(self):
        runs = green() + [run("E2E Tests Pass", status="QUEUED", started=None)]
        self.assertEqual(
            train.check_states(runs, REQUIRED)["E2E Tests Pass"], "pending"
        )


APPROVER = "devflow-approver"


def by_approver_app(node, head=None):
    """Add the approver App's approval on the head."""
    node["reviews"]["nodes"].append(
        {
            "state": "APPROVED",
            "submittedAt": "2026-11-26T11:30:00Z",
            "commit": {"oid": head or node["headRefOid"]},
            "author": {"__typename": "Bot", "login": APPROVER},
        }
    )
    return node


def comment_by_train(body, database_id=1):
    return {"databaseId": database_id, "body": body, "author": {"__typename": "Bot", "login": APP}}


def signed_merge(sha_):
    """A merges API answer: GitHub signed it as web-flow for the train App."""
    return {
        "sha": sha_,
        "commit": {"verification": {"verified": True}},
        "committer": {"login": "web-flow"},
        "author": {"login": APP + "[bot]", "type": "Bot"},
    }


def attempt(name, conclusion="SUCCESS", status="COMPLETED", started="2026-11-26T10:00:00Z",
            completed="2026-11-26T10:05:00Z", app=15368, suite=1, number=1):
    """One check run attempt as GitHub stores it: `suite` and `number` say
    which check suite and which attempt of it."""
    return {"name": name, "conclusion": conclusion if status == "COMPLETED" else None,
            "status": status, "started": started,
            "completed": completed if status == "COMPLETED" else None,
            "app": app, "suite": suite, "number": number}


def filler(count):
    """Check runs no required check is named after, ahead of the required ones."""
    return [attempt(f"job {i}", suite=100 + i) for i in range(count)]


# Head -> every check run attempt on it, and the statuses (context, state).
# Rendered once as the REST check-runs answers (every attempt, by name and
# app) and once as statusCheckRollup.contexts pages (each suite's latest
# attempt only, statuses too), the decision must not change.
CHECK_HEADS = {
    "green past the first page": (filler(150) + [attempt(r["context"], suite=i) for i, r in enumerate(REQUIRED)], []),
    "re-run fixed a failure": ([
        attempt("Backend Tests Pass"), attempt("Python Lint Pass", suite=3),
        attempt("E2E Tests Pass", "FAILURE", suite=2, number=1, started="2026-11-26T09:00:00Z", completed="2026-11-26T09:30:00Z"),
        attempt("E2E Tests Pass", suite=2, number=2, started="2026-11-26T11:00:00Z", completed="2026-11-26T11:40:00Z"),
    ], []),
    "re-run failed": ([
        attempt("Backend Tests Pass"), attempt("Python Lint Pass", suite=3),
        attempt("E2E Tests Pass", suite=2, number=1),
        attempt("E2E Tests Pass", "FAILURE", suite=2, number=2, started="2026-11-26T11:00:00Z", completed="2026-11-26T11:20:00Z"),
    ], []),
    "pending": ([
        attempt("Backend Tests Pass"), attempt("E2E Tests Pass", suite=2),
        attempt("Python Lint Pass", status="IN_PROGRESS", suite=3),
    ], []),
    "queued re-run has no start yet": ([
        attempt("Backend Tests Pass", number=1), attempt("Backend Tests Pass", status="QUEUED", started=None, number=2),
        attempt("E2E Tests Pass", suite=2), attempt("Python Lint Pass", suite=3),
    ], []),
    "missing": ([attempt("Backend Tests Pass"), attempt("Python Lint Pass", suite=3)], []),
    "app mismatch": ([
        attempt("Backend Tests Pass"), attempt("E2E Tests Pass", suite=2),
        attempt("Python Lint Pass", app=999, suite=3),
    ], []),
    "newer run from another app does not count": ([
        attempt("Backend Tests Pass"), attempt("E2E Tests Pass", suite=2),
        attempt("Python Lint Pass", "FAILURE", suite=3),
        attempt("Python Lint Pass", app=999, suite=4, started="2026-11-26T12:00:00Z"),
    ], []),
    "a status never counts": ([attempt("Backend Tests Pass"), attempt("Python Lint Pass", suite=3)],
                              [("E2E Tests Pass", "SUCCESS")]),
    "two suites, newest wins": ([
        attempt("Backend Tests Pass"), attempt("Python Lint Pass", suite=3),
        attempt("E2E Tests Pass", suite=2, started="2026-11-26T08:00:00Z"),
        attempt("E2E Tests Pass", "FAILURE", suite=5, started="2026-11-26T12:00:00Z"),
    ], []),
    "re-run under way, its aggregate not created yet": ([
        attempt("Backend Tests Pass"), attempt("Python Lint Pass", suite=3),
        attempt("E2E Tests Pass", suite=2, number=1),
        attempt("e2e shard 1", status="IN_PROGRESS", suite=2, number=2, started="2026-11-26T11:00:00Z"),
    ], []),
    "skipped latest attempt: an older one decides": ([
        attempt("Backend Tests Pass"), attempt("Python Lint Pass", suite=3),
        attempt("E2E Tests Pass", suite=2, number=1),
        attempt("E2E Tests Pass", "SKIPPED", suite=2, number=2, started="2026-11-26T11:00:00Z"),
    ], []),
}
CHECK_HEAD_SHAS = {name: sha(500 + i) for i, name in enumerate(CHECK_HEADS)}


class FixtureChecks(train.GitHub):
    """Answers the check-runs REST endpoint and the contexts query from
    CHECK_HEADS; counts each kind of read."""

    def __init__(self, fail_graphql=False):
        super().__init__("t", "o/r")
        self.fail_graphql, self.reads = fail_graphql, {"rest": [], "graphql": 0, "heads": []}
        self.by_sha = {CHECK_HEAD_SHAS[k]: v for k, v in CHECK_HEADS.items()}
        self.by_sha[sha(70)] = CHECK_HEADS["re-run failed"]  # the rollup's head

    @staticmethod
    def suite_id(head, attempt):
        return int(head, 16) * 1000 + attempt["suite"]

    def request(self, method, path, body=None, raw=False):
        match = re.fullmatch(
            r"repos/o/r/actions/runs\?head_sha=(\w+)&per_page=100&page=(\d+)", path
        )
        if match:
            head, page = match.groups()
            suites = {
                self.suite_id(head, a): a.get("repo", "o/r")
                for a in self.by_sha[head][0]
            }
            start = (int(page) - 1) * 100
            return 200, {
                "workflow_runs": [
                    {
                        "head_sha": head,
                        "check_suite_id": key,
                        "check_suite_node_id": f"CS_{key}",
                        "head_repository": {"full_name": repo} if repo else None,
                    }
                    for key, repo in list(suites.items())[start : start + 100]
                ]
            }
        if path == "graphql":
            self.reads["graphql"] += 1
            if self.fail_graphql:
                return 502, "<html>502</html>"
            assert "StatusCheckRollup" in body["query"], body["query"][:80]
            out, v = {}, body["variables"]
            for i in range(len(v) // 2):
                self.reads["heads"].append(v[f"id{i}"].removeprefix("SCR_"))
                out[f"h{i}"] = self.contexts(v[f"id{i}"].removeprefix("SCR_"), v[f"after{i}"])
            return 200, {"data": out}
        status = re.fullmatch(r"repos/o/r/commits/(\w+)/status\?per_page=1", path)
        if status:
            states = {s for _, s in self.by_sha[status[1]][1]}
            if states & {"FAILURE", "ERROR"}:
                state = "failure"
            else:
                state = "success" if states == {"SUCCESS"} else "pending"
            return 200, {"total_count": len(states), "state": state}
        match = re.fullmatch(
            r"repos/o/r/commits/(\w+)/check-runs\?"
            r"(?:check_name=([^&]+)&app_id=(\d+)&filter=all|filter=latest)"
            r"&per_page=100&page=(\d+)",
            path,
        )
        assert match, path
        head, name, app, page = match.groups()
        self.reads["rest"].append(head)
        if name is None:
            runs = self.latest_attempts(head)
        else:
            name = train.urllib.parse.unquote(name)
            runs = [
                a
                for a in self.by_sha[head][0]
                if a["name"] == name and a["app"] == int(app)
            ]
        start = (int(page) - 1) * 100
        return 200, {
            "total_count": len(runs),
            "check_runs": [
                {
                    "name": a["name"],
                    "status": a["status"].lower(),
                    "conclusion": a["conclusion"].lower() if a["conclusion"] else None,
                    "started_at": a["started"],
                    "completed_at": a["completed"],
                    "app": {"id": a["app"]},
                    "check_suite": {"id": self.suite_id(head, a)},
                }
                for a in runs[start : start + 100]
            ],
        }

    def latest_attempts(self, head):
        attempts, _ = self.by_sha[head]
        last = {}
        for a in attempts:
            last[a["suite"]] = max(last.get(a["suite"], 0), a["number"])
        return [a for a in attempts if a["number"] == last[a["suite"]]]

    def contexts(self, head, after):
        _, statuses = self.by_sha[head]
        nodes = [
            {
                "__typename": "CheckRun",
                "name": a["name"],
                "status": a["status"],
                "conclusion": a["conclusion"],
                "startedAt": a["started"],
                "completedAt": a["completed"],
                "checkSuite": {
                    "id": f"CS_{self.suite_id(head, a)}",
                    "app": {"databaseId": a["app"]},
                },
            }
            for a in self.latest_attempts(head)
        ] + [{"__typename": "StatusContext", "state": s} for _, s in statuses]
        start = int(after or 0)
        end = start + train.CONTEXTS_PAGE
        return {"contexts": {"pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)},
                             "nodes": nodes[start:end]}}


def check_payload(with_ids):
    """Every CHECK_HEADS head as a candidate, and one rollup out of the queue
    riding two of them. `with_ids`: the check rollup ids GraphQL reads by;
    without them every head is read over REST, as before."""
    nodes = []
    for i, name in enumerate(CHECK_HEADS):
        node = pr_node(600 + i, head=CHECK_HEAD_SHAS[name])
        del node["_check_runs"]
        nodes.append(node)
    rollup = rollup_node(70, [(600, CHECK_HEAD_SHAS["green past the first page"]),
                              (602, CHECK_HEAD_SHAS["re-run failed"])], author=APP)
    del rollup["_check_runs"]
    for node in nodes + [rollup]:
        commit = node["commits"]["nodes"][0]["commit"]
        roll = commit["statusCheckRollup"]
        commit["oid"] = node["headRefOid"]
        if with_ids:
            roll["id"] = "SCR_" + node["headRefOid"]
        else:
            roll.pop("id", None)
    return data(nodes, [rollup])


class ChecksOverGraphQL(unittest.TestCase):
    def decide(self, gh, with_ids=True):
        payload = check_payload(with_ids)
        gh.attach_checks(payload, REQUIRED, cfg())
        out = train.plan(payload, REQUIRED, cfg())
        views = {n: (m["checks"], m["checks_done_at"]) for n, m in out["_members"].items()}
        rollups = {n: (r["checks"], r["failed_at"]) for n, r in out["_rollups"].items()}
        public = {k: v for k, v in out.items() if not k.startswith("_")}
        return views, rollups, public

    def test_graphql_and_rest_decide_the_same(self):
        rest, graphql = FixtureChecks(), FixtureChecks()
        old = self.decide(rest, with_ids=False)
        new = self.decide(graphql)
        self.assertEqual(old, new)
        # The fixture covers every state, so the equality means something.
        states = {s for checks, _ in old[0].values() for s in checks.values()}
        self.assertEqual(states, {"success", "failure", "pending", "missing"})
        self.assertTrue(old[2]["eligible"] and old[2]["excluded"])
        # Before: three REST reads per head (the rollup too). Now: GraphQL
        # pages, and REST only for a head with a skipped or absent required
        # check, where an older attempt may decide.
        self.assertEqual(len(rest.reads["rest"]), 3 * (len(CHECK_HEADS) + 1))
        self.assertEqual(rest.reads["graphql"], 0)
        over_rest = ("missing", "app mismatch", "a status never counts",
                     "re-run under way, its aggregate not created yet",
                     "skipped latest attempt: an older one decides")
        self.assertEqual(
            sorted(set(graphql.reads["rest"])), sorted(CHECK_HEAD_SHAS[k] for k in over_rest)
        )
        self.assertEqual(graphql.rest_check_heads, len(over_rest))
        # 12 heads: one batch, and a second page for the padded head.
        self.assertEqual(graphql.reads["graphql"], 2)

    def test_each_state_as_rest_gives_it(self):
        views, _, _ = self.decide(FixtureChecks())
        checks = {name: views[600 + i][0] for i, name in enumerate(CHECK_HEADS)}
        self.assertEqual(set(checks["green past the first page"].values()), {"success"})
        self.assertEqual(checks["re-run fixed a failure"]["E2E Tests Pass"], "success")
        self.assertEqual(checks["re-run failed"]["E2E Tests Pass"], "failure")
        self.assertEqual(checks["pending"]["Python Lint Pass"], "pending")
        self.assertEqual(checks["queued re-run has no start yet"]["Backend Tests Pass"], "pending")
        self.assertEqual(checks["missing"]["E2E Tests Pass"], "missing")
        self.assertEqual(checks["app mismatch"]["Python Lint Pass"], "missing")
        self.assertEqual(checks["newer run from another app does not count"]["Python Lint Pass"], "failure")
        self.assertEqual(checks["a status never counts"]["E2E Tests Pass"], "missing")
        self.assertEqual(checks["two suites, newest wins"]["E2E Tests Pass"], "failure")
        self.assertEqual(checks["skipped latest attempt: an older one decides"]["E2E Tests Pass"], "success")
        self.assertEqual(checks["re-run under way, its aggregate not created yet"]["E2E Tests Pass"], "success")

    def test_same_sha_fork_checks_do_not_displace_base_checks(self):
        for with_ids in (True, False):
            with self.subTest(graphql=with_ids):
                gh = FixtureChecks()
                member = pr_node(1)
                rollup = rollup_node(70, [(1, sha(1))])
                payload = data([member], [rollup])
                for node in (member, rollup):
                    head = node["headRefOid"]
                    # The fork also made the commit-wide aggregate red.
                    commit = node["commits"]["nodes"][0]["commit"]
                    commit["oid"] = head
                    commit["statusCheckRollup"] = {"state": "FAILURE"}
                    if with_ids:
                        commit["statusCheckRollup"]["id"] = "SCR_" + head
                    base = [attempt(r["context"]) for r in REQUIRED]
                    fork = attempt(
                        "E2E Tests Pass",
                        "FAILURE",
                        suite=2,
                        started="2026-11-26T12:00:00Z",
                    )
                    gh.by_sha[head] = ([*base, dict(fork, repo="fork/r")], [])
                gh.attach_checks(payload, REQUIRED, cfg())
                for node in (member, rollup):
                    self.assertEqual(train.rollup_state(node), "SUCCESS")
                    self.assertEqual(len(train.head_contexts(node)), len(REQUIRED))
                plan = train.plan(payload, REQUIRED, cfg())
                self.assertEqual(plan["rollup_actions"][0]["action"], "enqueue")

    def test_only_a_verified_base_suite_can_supply_a_required_check(self):
        req = REQUIRED[:1]
        name = req[0]["context"]
        for with_ids in (True, False):
            for repo in ("fork/r", None):
                with self.subTest(graphql=with_ids, repo=repo):
                    gh = FixtureChecks()
                    head = sha(1)
                    node = pr_node(1)
                    if with_ids:
                        commit = node["commits"]["nodes"][0]["commit"]
                        commit["oid"] = head
                        commit["statusCheckRollup"]["id"] = "SCR_" + head
                    gh.by_sha[head] = ([dict(attempt(name), repo=repo)], [])
                    runs = gh.heads_check_runs([node], req)
                    states = train.check_states(runs[head], req)
                    self.assertEqual(states[name], "missing")

    @staticmethod
    def fork_payload(nodes, with_ids, state="SUCCESS"):
        for node in nodes:
            del node["_check_runs"]
            commit = node["commits"]["nodes"][0]["commit"]
            commit["oid"] = node["headRefOid"]
            commit["statusCheckRollup"] = {"state": state}
            if with_ids:
                commit["statusCheckRollup"]["id"] = "SCR_" + node["headRefOid"]
        return data(nodes)

    def test_a_fork_pull_requests_own_suites_supply_its_required_checks(self):
        # #7510 criterion 3: the checks of the pull request being judged
        # count. A fork's own runs come from suites with the fork as head.
        for with_ids in (True, False):
            for suites, head_repo, expected in (
                ("fork/r", {"nameWithOwner": "Fork/R"}, "success"),
                ("other/r", {"nameWithOwner": "fork/r"}, "missing"),  # another fork
                ("fork/r", None, "missing"),  # the fork's repository is gone
            ):
                with self.subTest(graphql=with_ids, suites=suites, head=head_repo):
                    gh = FixtureChecks()
                    node = pr_node(1, isCrossRepository=True, headRepository=head_repo)
                    payload = self.fork_payload([node], with_ids)
                    gh.by_sha[sha(1)] = ([dict(attempt(r["context"]), repo=suites) for r in REQUIRED], [])
                    gh.attach_checks(payload, REQUIRED, cfg())
                    out = train.plan(payload, REQUIRED, cfg())
                    checks = out["_members"][1]["checks"]
                    self.assertEqual(set(checks.values()), {expected}, checks)
                    if expected == "success":
                        self.assertEqual(out["excluded"][1], "fork: goes alone")
                    else:
                        self.assertIn("checks not green", out["excluded"][1])

    def test_a_forks_suites_never_count_for_another_pull_request_on_its_commit(self):
        for with_ids in (True, False):
            with self.subTest(graphql=with_ids):
                gh = FixtureChecks()
                fork = pr_node(1, isCrossRepository=True, headRepository={"nameWithOwner": "fork/r"})
                base = pr_node(2, head=sha(1))
                gh.by_sha[sha(1)] = ([dict(attempt(r["context"]), repo="fork/r") for r in REQUIRED], [])
                for _ in range(2):  # the second tick reads the green fork from the cache
                    for node in (fork, base):
                        node["_check_runs"] = None
                    payload = self.fork_payload([fork, base], with_ids)
                    gh.attach_checks(payload, REQUIRED, cfg())
                    out = train.plan(payload, REQUIRED, cfg())
                    self.assertEqual(set(out["_members"][1]["checks"].values()), {"success"})
                    self.assertEqual(set(out["_members"][2]["checks"].values()), {"missing"})
                self.assertEqual(set(gh.check_cache), {(sha(1), "fork/r")})

    def test_a_fork_pull_requests_own_red_check_is_not_discounted(self):
        for with_ids in (True, False):
            for red_repo, expected in (("fork/r", "FAILURE"), ("other/r", "SUCCESS")):
                with self.subTest(graphql=with_ids, red=red_repo):
                    gh = FixtureChecks()
                    node = pr_node(1, isCrossRepository=True, headRepository={"nameWithOwner": "fork/r"})
                    payload = self.fork_payload([node], with_ids, state="FAILURE")
                    own = [dict(attempt(r["context"]), repo="fork/r") for r in REQUIRED]
                    red = dict(attempt("Frontend Lint", "FAILURE", suite=9), repo=red_repo)
                    gh.by_sha[sha(1)] = ([*own, red], [])
                    gh.attach_checks(payload, REQUIRED, cfg())
                    self.assertEqual(train.rollup_state(node), expected)
                    self.assertEqual(set(train.check_states(node["_check_runs"], REQUIRED).values()), {"success"})

    def test_a_fork_failure_does_not_clear_other_aggregate_blockers(self):
        foreign = {**run("other", "FAILURE"), "checkSuite": {"id": "fork"}}
        suites = {"fork": False}
        for ctx, expected in (
            (run("other", "FAILURE"), "FAILURE"),  # Unverified suite.
            (run("build", status="QUEUED"), "PENDING"),
            ({"__typename": "StatusContext", "state": "ERROR"}, "FAILURE"),
        ):
            with self.subTest(context=ctx):
                state = train.scoped_rollup_state("FAILURE", [foreign, ctx], suites.get)
                self.assertEqual(state, expected)

    def test_small_batches_page_each_head(self):
        with mock.patch.object(train, "CONTEXTS_BATCH", 2):
            self.assertEqual(self.decide(FixtureChecks()), self.decide(FixtureChecks(), with_ids=False))

    def test_a_failed_batch_reads_its_heads_over_rest(self):
        gh = FixtureChecks(fail_graphql=True)
        self.assertEqual(self.decide(gh), self.decide(FixtureChecks(), with_ids=False))
        self.assertEqual(gh.rest_check_heads, len(CHECK_HEADS) + 1)

    def test_too_many_pages_reads_over_rest(self):
        gh = FixtureChecks()
        with mock.patch.object(train, "MAX_CONTEXT_PAGES", 1):
            self.assertEqual(self.decide(gh), self.decide(FixtureChecks(), with_ids=False))
        self.assertIn(CHECK_HEAD_SHAS["green past the first page"], gh.reads["rest"])

    def test_green_heads_are_not_read_again(self):
        gh = FixtureChecks()
        self.decide(gh)
        first = len(gh.reads["heads"]), len(gh.reads["rest"])
        self.decide(gh)
        # Green candidates come from the cache. The rollup and its riding
        # members are read again (one of them over two pages), as is every
        # head that is not green.
        green = {CHECK_HEAD_SHAS[k] for k in ("re-run fixed a failure",
                                              "skipped latest attempt: an older one decides",
                                              "re-run under way, its aggregate not created yet")}
        self.assertEqual(set(gh.check_cache), green)
        again = gh.reads["heads"][first[0]:]
        self.assertFalse(green & set(again))
        self.assertEqual(len(again), len(CHECK_HEADS) + 1 - len(green) + 1)
        # Heads read over REST again: the three not green (none cached).
        self.assertEqual(len(gh.reads["rest"]) - first[1], 3 * 3)

    def test_a_rollup_of_another_commit_is_read_over_rest(self):
        payload = check_payload(True)
        node = payload["repository"]["admitted"]["nodes"][0]
        node["commits"]["nodes"][0]["commit"]["oid"] = sha(1)
        gh = FixtureChecks()
        runs = gh.heads_check_runs([node], REQUIRED)
        self.assertEqual(gh.reads["graphql"], 0)
        self.assertEqual(gh.reads["rest"], [node["headRefOid"]] * 3)
        self.assertEqual(runs[node["headRefOid"]], gh.check_runs(node["headRefOid"], REQUIRED))

    def test_contexts_query_uses_every_variable(self):
        query = train.contexts_query(3)
        for name in re.findall(r"\$(\w+):", query):
            self.assertGreater(query.count(f"${name}"), 1, f"${name} is unused")


class ReleasePleaseFiles(unittest.TestCase):
    REASON = "edits CHANGELOG.md, which release-please owns: drop the edit (git checkout origin/dev -- CHANGELOG.md)"

    def test_the_train_holds_what_the_title_lint_guard_fails(self):
        guard = (SCRIPTS.parent / "workflows" / "pr-title-lint.yml").read_text()
        step = guard.split("- name: CHANGELOG.md changes only through release-please", 1)[1].split("- uses:", 1)[0]
        self.assertEqual(set(re.findall(r'filename == "([^"]+)"', step)), set(train.RELEASE_PLEASE_FILES))

    def test_a_changelog_edit_is_held_never_batched_or_sent_alone(self):
        for files, renamed in ((("futureagi/x.py", "CHANGELOG.md"), ()), (("docs/CHANGES.md",), ("CHANGELOG.md",))):
            with self.subTest(files=files):
                edits = pr_node(1, files=files, _previous_paths=list(renamed))
                # A code-owned or high-risk path would send it alone: still held.
                alone = pr_node(2, files=("CHANGELOG.md", ".github/workflows/x.yml"))
                out = train.plan(data([edits, alone, pr_node(3), pr_node(4)]), REQUIRED, cfg())
                self.assertEqual(out["excluded"][1], self.REASON)
                self.assertEqual(out["excluded"][2], self.REASON)
                self.assertNotIsInstance(out["excluded"][1], train.Alone)
                self.assertEqual(sorted(pr for b in out["batches"] for pr in b), [3, 4])
                self.assertEqual(out["solo"], [])

    def test_a_nested_changelog_is_not_release_pleases(self):
        out = train.plan(data([pr_node(1, files=("frontend/CHANGELOG.md",))]), REQUIRED, cfg())
        self.assertEqual(out["batches"], [[1]])

    def test_a_member_that_adds_the_edit_leaves_its_rollup(self):
        member = pr_node(1, files=("CHANGELOG.md",))
        out = train.plan(data([member], [rollup_node(70, [(1, sha(1))])]), REQUIRED, cfg())
        self.assertEqual(out["rollup_actions"][0]["action"], "rebuild")
        self.assertEqual(out["rollup_actions"][0]["drop"], [1])


class Intake(unittest.TestCase):
    """Item 13: no label; an approval that counts, on the head, admits."""

    def test_the_approver_apps_approval_alone_admits_a_green_head(self):
        node = by_approver_app(without_person(pr_node(1)))
        # No devflow verdict at all: the admin or trusted rule approved it.
        node["reviews"]["nodes"] = [r for r in node["reviews"]["nodes"] if "body" not in r]
        self.assertIsNone(view(node)["verdict"])
        self.assertIsNone(train.exclusion(view(node), cfg(approver=APPROVER), {}))
        result = train.plan(data([node]), REQUIRED, cfg(approver=APPROVER))
        self.assertEqual(result["eligible"], [1])

    def test_github_actions_or_another_bot_never_counts(self):
        node = without_person(pr_node(1))  # github-actions[bot] approved the head
        self.assertIn("no approval", train.exclusion(view(node), cfg(approver=APPROVER), {}))
        node = by_approver_app(without_person(pr_node(1)))
        self.assertIn("no approval", train.exclusion(view(node), cfg(), {}), "approver unset: people only")
        self.assertIn(
            "no approval", train.exclusion(view(node), cfg(approver="other-app"), {})
        )

    def test_the_approver_login_comes_from_the_variable(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"DEVFLOW_APPROVER_BOT": "Devflow-Approver[bot]"}):
            self.assertEqual(train.Config().approver, "devflow-approver")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(train.Config().approver, "")

    def test_auto_merge_already_on_is_left_to_github(self):
        node = pr_node(1, autoMergeRequest={"enabledAt": "x"})
        self.assertIn("GitHub lands it alone", train.exclusion(view(node), cfg(), {}))
        out = train.plan(data([node]), REQUIRED, cfg())
        self.assertEqual((out["batches"], out["solo"]), ([], []))

    def test_member_enqueued_alone_makes_its_rollup_stale(self):
        rollup = rollup_node(70, [(1, sha(1)), (2, sha(2))])
        result = train.plan(
            data([pr_node(1, isInMergeQueue=True), pr_node(2)], [rollup]),
            REQUIRED,
            cfg(),
        )
        self.assertEqual(
            result["rollup_actions"][0],
            {"action": "rebuild", "drop": [1], "rollup": 70},
        )


class Solo(unittest.TestCase):
    """Item 14: approved, green and clean but not for the train: auto-merge."""

    def test_go_alone_heads_get_auto_merge_and_held_ones_do_not(self):
        alone = {
            1: pr_node(1, isCrossRepository=True),
            2: pr_node(2, title='Revert "feat: x"'),
            3: pr_node(3, files=(".github/workflows/x.yml",)),
            4: pr_node(4, changedFiles=500),
        }
        held = {
            5: pr_node(5, isCrossRepository=True, labels=("needs-human",)),
            6: pr_node(6, title='Revert "feat: y"', labels=(train.HOLD_LABEL,)),
            7: pr_node(7, isCrossRepository=True, mergeable="UNKNOWN"),
            8: pr_node(8, isCrossRepository=True, isDraft=True),
            9: pr_node(9, isCrossRepository=True, reviewDecision="REVIEW_REQUIRED"),
            10: pr_node(10, isCrossRepository=True, labels=(train.RED_LABEL,)),
        }
        held[11] = pr_node(11, isCrossRepository=True)
        held[11]["_check_runs"] = green()[:2]
        out = train.plan(data(list(alone.values()) + list(held.values())), REQUIRED, cfg())
        self.assertEqual(sorted(s["pr"] for s in out["solo"]), [1, 2, 3, 4])
        self.assertEqual(out["solo"][0]["id"], "PR_1")
        self.assertEqual(out["batches"], [])

    def test_no_auto_merge_without_a_queue_or_while_the_base_is_red(self):
        node = pr_node(1, title='Revert "feat: x"')
        no_queue = data([node])
        no_queue["repository"]["mergeQueue"] = None
        self.assertEqual(train.plan(no_queue, REQUIRED, cfg())["solo"], [])
        self.assertEqual(train.plan(data([node], base_red=[9]), REQUIRED, cfg())["solo"], [])

    def test_once_per_head(self):
        node = pr_node(1, title='Revert "feat: x"')
        node["comments"]["nodes"] = [comment_by_train(f"<!-- devflow-train:solo pr=1 sha={sha(1)} -->")]
        out = train.plan(data([node]), REQUIRED, cfg())
        self.assertEqual(out["solo"], [])
        self.assertIn("a person takes it from here", out["excluded"][1])
        node["comments"]["nodes"] = [comment_by_train(f"<!-- devflow-train:solo pr=1 sha={sha(9)} -->")]
        self.assertEqual([s["pr"] for s in train.plan(data([node]), REQUIRED, cfg())["solo"]], [1])

    def test_execute_turns_on_auto_merge_with_a_merge_commit_and_marks_the_head(self):
        out = train.plan(data([pr_node(1, title='Revert "feat: x"')]), REQUIRED, cfg())
        app = FakeGitHub({})
        train.execute(out, train.Live("o/r", app, FakeGitHub(backend_runs(1)), cfg()), {})
        auto = [c for c in app.calls if c[0] == "GRAPHQL" and c[1] == "enablePullRequestAutoMerge"]
        self.assertEqual(auto, [("GRAPHQL", "enablePullRequestAutoMerge", {"id": "PR_1", "head": sha(1)})])
        comment = next(c[2]["body"] for c in app.calls if c[1] == "repos/o/r/issues/1/comments")
        self.assertIn(f"<!-- devflow-train:solo pr=1 sha={sha(1)} -->", comment)
        self.assertEqual(out["solo"][0]["done"], "auto-merge on")

    def test_a_refused_auto_merge_enqueues_and_one_failure_stops_nothing(self):
        out = train.plan(
            data([pr_node(1, title='Revert "a"'), pr_node(2, title='Revert "b"'), pr_node(3)]),
            REQUIRED,
            cfg(),
        )

        class Refusing(FakeGitHub):
            def graphql(self, query, **variables):
                super().graphql(query, **variables)
                if "enablePullRequestAutoMerge" in query:
                    raise RuntimeError("Pull request is in clean status")
                if variables.get("id") == "PR_2":
                    raise RuntimeError("enqueue refused")
                return {}

        app = Refusing({})
        opened = []

        class Recorder(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                opened.append([m["number"] for m in members])

        train.execute(out, Recorder("o/r", app, FakeGitHub(backend_runs(1, 2)), cfg()), {})
        done = {s["pr"]: s["done"] for s in out["solo"]}
        self.assertEqual(done[1], "enqueued")
        self.assertIn("failed", done[2])
        self.assertEqual(opened, [[3]])

    # The solo gate: a pull request that goes alone meets no rollup, so its
    # head needs a green Backend CI run with the Metrics legs first.
    def solo_writes(self, node, actions):
        out = train.plan(data([node]), REQUIRED, cfg())
        self.assertEqual([s["pr"] for s in out["solo"]], [node["number"]])
        app = FakeGitHub({})
        train.execute(out, train.Live("o/r", app, actions, cfg()), {})
        auto = [c for c in app.calls if c[0] == "GRAPHQL"]
        labels = [c[2] for c in app.calls if c[1] == f"repos/o/r/issues/{node['number']}/labels"]
        comments = [c[2]["body"] for c in app.calls if c[1] == f"repos/o/r/issues/{node['number']}/comments"]
        return out["solo"][0]["done"], auto, labels, comments

    def test_a_solo_without_the_metrics_legs_gets_ci_full_and_stays_out_of_the_queue(self):
        node = pr_node(1, title='Revert "feat: x"')
        done, auto, labels, comments = self.solo_writes(node, FakeGitHub(backend_runs(1, metrics=None)))
        self.assertEqual(auto, [], "no auto-merge and no enqueue on the light run")
        self.assertEqual(labels, [{"labels": ["ci:full"]}])
        self.assertEqual(len(comments), 1)
        self.assertIn("ran without the Metrics legs", comments[0])
        self.assertNotIn("devflow-train:solo", comments[0], "not marked: it goes once the full run passes")
        self.assertIn("ci:full added", done)
        # The next tick, the label on and the run never re-run (the label
        # workflow gave up): no second label or comment, not in the queue,
        # and the train re-runs it once itself.
        node = pr_node(1, title='Revert "feat: x"', labels=("ci:full",))
        actions = FakeGitHub(backend_runs(1, metrics=None))
        done, auto, labels, comments = self.solo_writes(node, actions)
        self.assertEqual((auto, labels, comments), ([], [], []))
        self.assertIn(("POST", "repos/o/r/actions/runs/1/rerun", None), actions.calls)
        self.assertIn("re-ran it with ci:full on", done)
        # Already re-run and still without them: a person decides, no loop.
        actions = FakeGitHub(backend_runs(1, metrics=None, attempt=2))
        done, auto, labels, comments = self.solo_writes(node, actions)
        self.assertEqual((auto, labels, comments), ([], [], []))
        self.assertFalse([c for c in actions.calls if c[0] == "POST"])
        self.assertIn("ci:full is on", done)
        # The head moved after the tick read it: re-running the old head's run
        # would cancel the new head's run in the same concurrency group.
        routes = backend_runs(1, metrics=None)
        routes[("GET", "repos/o/r/pulls/1")] = (200, {"head": {"sha": sha(9)}})
        actions = FakeGitHub(routes)
        done, auto, labels, _ = self.solo_writes(node, actions)
        self.assertEqual((auto, labels), ([], []))
        self.assertFalse([c for c in actions.calls if c[0] == "POST"])
        self.assertIn("the head moved", done)
        # The label workflow re-ran it first: the train's re-run is refused.
        routes = backend_runs(1, metrics=None)
        routes[("POST", "repos/o/r/actions/runs/1/rerun")] = (403, {"message": "already running"})
        done, auto, _, _ = self.solo_writes(node, FakeGitHub(routes))
        self.assertEqual(auto, [])
        self.assertIn("re-run refused", done)
        # The full run passed: it goes, auto-merge at this head.
        done, auto, labels, comments = self.solo_writes(node, FakeGitHub(backend_runs(1)))
        self.assertEqual(auto, [("GRAPHQL", "enablePullRequestAutoMerge", {"id": "PR_1", "head": sha(1)})])
        self.assertEqual(labels, [])
        self.assertEqual(done, "auto-merge on")

    def test_a_solo_waits_unless_the_newest_run_passed_with_its_metrics_legs(self):
        for name, routes in (
            ("a Metrics leg failed", backend_runs(1, metrics="failure")),
            ("the run failed", backend_runs(1, run="failure")),
            ("no Backend CI run", backend_runs()),
        ):
            with self.subTest(name):
                node = pr_node(1, title='Revert "feat: x"', labels=("ci:full",))
                done, auto, _, _ = self.solo_writes(node, FakeGitHub(routes))
                self.assertEqual(auto, [])
                self.assertIn("waits for a full Backend CI run", done)

        class Unreadable(FakeGitHub):
            def call(self, method, path, body=None, ok=(200, 201, 204)):
                raise RuntimeError("GET runs: 502")

        done, auto, labels, comments = self.solo_writes(
            pr_node(1, title='Revert "feat: x"'), Unreadable({})
        )
        self.assertEqual((auto, labels, comments), ([], [], []), "unread is not full: no label either")
        self.assertIn("were not read", done)

    def test_a_fork_goes_alone_without_a_full_run(self):
        actions = FakeGitHub({})
        done, auto, labels, _ = self.solo_writes(pr_node(1, isCrossRepository=True), actions)
        self.assertEqual(auto, [("GRAPHQL", "enablePullRequestAutoMerge", {"id": "PR_1", "head": sha(1)})])
        self.assertEqual((labels, actions.calls), ([], []))
        self.assertEqual(done, "auto-merge on")

    def test_the_newest_start_of_a_run_decides(self):
        light = {"id": 7, "status": "completed", "conclusion": "success", "created_at": "2026-12-08T11:00:00Z"}
        # Run 6 is older but was re-run with the full suite after run 7.
        full = {"id": 6, "status": "completed", "conclusion": "success",
                "created_at": "2026-12-08T10:00:00Z", "run_started_at": "2026-12-08T12:00:00Z"}
        jobs = {6: [{"name": "metrics shard 1", "conclusion": "success"}],
                7: [{"name": "pytest shard 1", "conclusion": "success"}]}
        self.assertEqual(train.metrics_gap([light, full], lambda r: jobs[r["id"]]), (None, None))
        why, rerun = train.metrics_gap([light, {**full, "run_started_at": None}], lambda r: jobs[r["id"]])
        self.assertIn("ran without the Metrics legs", why)
        self.assertEqual(rerun, 7)
        # Only "metrics shard N" counts, never a job that merely names Metrics.
        self.assertIn("ran without the Metrics legs", train.metrics_gap(
            [light], lambda r: [{"name": "backend / metrics shard 1", "conclusion": "success"},
                                {"name": "metrics shard", "conclusion": "success"}])[0])


class MinBatch(unittest.TestCase):
    """B3: no rollup below MIN_BATCH; a remainder waits, then goes alone."""

    NOW = train.iso_seconds("2026-11-26T12:00:00Z")

    def node(self, n, ready="2026-11-26T11:50:00Z"):
        node = pr_node(n)
        for r in node["reviews"]["nodes"]:
            r["submittedAt"] = "2026-11-26T09:00:00Z"
        node["_check_runs"] = [dict(r, completedAt=ready) for r in green()]
        return node

    def test_the_defaults_are_variables(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {}, clear=True):
            c = train.Config()
            self.assertEqual((c.min_batch, c.max_wait_min), (3, 120))
            self.assertFalse(c.auto_approve, "rollup auto-approval is off unless asked")
        with mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_MIN_BATCH": "4", "DEVFLOW_TRAIN_MAX_WAIT_MIN": "5"}):
            c = train.Config()
            self.assertEqual((c.min_batch, c.max_wait_min), (4, 5))
        for value, on in (("true", True), ("1", False), ("TRUE", False), ("yes", False)):
            with mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_AUTO_APPROVE": value}):
                self.assertEqual(train.Config().auto_approve, on, value)

    def test_two_fresh_wait_then_go_alone(self):
        c = cfg(min_batch=3)
        fresh = train.plan(data([self.node(1), self.node(2)], now=self.NOW), REQUIRED, c)
        self.assertEqual((fresh["batches"], fresh["solo"], fresh["eligible"]), ([], [], [1, 2]))
        old = train.plan(
            data([self.node(1, ready="2026-11-26T11:39:00Z"), self.node(2)], now=self.NOW), REQUIRED, c
        )
        self.assertEqual([s["pr"] for s in old["solo"]], [1], "#1 waited 21 minutes")
        self.assertIn("waited 20 min", old["solo"][0]["why"])

    def test_with_every_slot_taken_a_waiter_waits_for_a_slot(self):
        old = [self.node(n, ready="2026-11-26T10:00:00Z") for n in (1, 2, 3)]
        # Four rollups waiting for an approval: all still building.
        busy = [without_person(rollup_node(70 + i, [(10 + i, sha(10 + i))])) for i in range(4)]
        members = [pr_node(10 + i) for i in range(4)]
        out = train.plan(data(old + members, busy, now=self.NOW), REQUIRED, cfg(min_batch=3))
        self.assertEqual((out["train_slots"], out["batches"], out["solo"]), (0, [], []))

    def test_three_make_a_rollup_and_the_remainder_waits(self):
        nodes = [self.node(n, ready="2026-11-26T10:00:00Z") for n in (1, 2, 3, 4)]
        out = train.plan(data(nodes, now=self.NOW), REQUIRED, cfg(min_batch=3, max_rollups=4))
        self.assertEqual(out["batches"], [[1, 2, 3, 4]], "one rollup of 4, not 3 and a straggler")
        out = train.plan(data(nodes[:3] + [self.node(4)], now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=3))
        self.assertEqual(out["batches"], [[1, 2, 3]])
        self.assertEqual(out["solo"], [], "#4 is fresh: it waits for more")

    def test_24_ready_make_3_rollups_of_8_not_8_of_3(self):
        # Merge-1000 design, rank 4: spreading over every free slot gave 8
        # rollups of 3, each a full run. Filling to MAX_BATCH gives 3.
        nodes = [self.node(n) for n in range(1, 25)]
        out = train.plan(data(nodes, now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=8, max_rollups=8))
        self.assertEqual(out["batches"], [list(range(1, 9)), list(range(9, 17)), list(range(17, 25))])
        self.assertEqual(out["solo"], [])

    def test_10_ready_make_one_of_8_and_a_fresh_remainder_waits(self):
        nodes = [self.node(n) for n in range(1, 11)]
        out = train.plan(data(nodes, now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=8, max_rollups=8))
        self.assertEqual(out["batches"], [list(range(1, 9))])
        self.assertEqual(out["solo"], [], "#9 and #10 are fresh: they wait for more")
        self.assertEqual(out["eligible"][8:], [9, 10])
        # Three left over make a rollup of their own: the minimum holds.
        nodes = [self.node(n) for n in range(1, 12)]
        out = train.plan(data(nodes, now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=8, max_rollups=8))
        self.assertEqual(out["batches"], [list(range(1, 9)), [9, 10, 11]])

    def test_a_waited_remainder_borrows_members_instead_of_going_alone(self):
        nodes = [self.node(n, ready="2026-11-26T10:00:00Z") for n in range(1, 11)]
        out = train.plan(data(nodes, now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=8, max_rollups=8))
        self.assertEqual(out["batches"], [list(range(1, 8)), [8, 9, 10]])
        self.assertEqual(out["solo"], [], "nobody goes alone while a rollup can lend")
        # A rollup that cannot lend and keep the minimum: today's rule, alone.
        nodes = [self.node(n, ready="2026-11-26T10:00:00Z") for n in range(1, 5)]
        out = train.plan(data(nodes, now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=3, max_rollups=8))
        self.assertEqual((out["batches"], [s["pr"] for s in out["solo"]]), ([[1, 2, 3]], [4]))
        # With every other slot taken, the remainder waits for one.
        nodes = [self.node(n, ready="2026-11-26T10:00:00Z") for n in range(1, 11)]
        out = train.plan(data(nodes, now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=8, max_rollups=1))
        self.assertEqual((out["batches"], out["solo"]), ([list(range(1, 9))], []))

    def test_ready_since_is_the_later_of_the_approval_and_the_checks(self):
        m = view(self.node(1, ready="2026-11-26T08:00:00Z"))
        self.assertEqual(train.ready_since(m, cfg()), "2026-11-26T09:00:00Z")
        m = view(self.node(1))
        self.assertEqual(train.ready_since(m, cfg()), "2026-11-26T11:50:00Z")

    def test_bisection_ignores_the_minimum_and_still_evicts_or_holds(self):
        # The minimum is for new batches. A red rollup's halves are rollups of
        # any size, so the red member is found and never sent to the queue.
        c = cfg(min_batch=3)
        three = [(1, sha(1)), (2, sha(2)), (3, sha(3))]
        node = rollup_node(70, three, retries=1, checks=RED_CHECKS)
        out = train.plan(data([pr_node(n) for n in (1, 2, 3)], [node]), REQUIRED, c, {70: "red"})
        self.assertEqual(out["rollup_actions"][0]["halves"], [[1, 2], [3]])
        self.assertEqual(out["solo"], [])
        lone = rollup_node(71, [(3, sha(3))], retries=1, checks=RED_CHECKS)
        jobs = held_on(("backend-ci.yml", SHARD))
        held = train.plan(data([pr_node(3)], [lone]), REQUIRED, c, {71: "red"}, {71: jobs})
        self.assertEqual(held["rollup_actions"][0]["action"], "hold")
        evict = train.plan(data([pr_node(3)], [lone]), REQUIRED, c, {71: "red"})
        self.assertEqual(evict["rollup_actions"][0]["action"], "evict")
        self.assertEqual(evict["solo"], [])

    def test_a_half_of_a_split_opens_below_the_minimum(self):
        app = FakeGitHub({
            ("GET", "repos/o/r/branches/dev"): (200, {"commit": {"sha": DEV}}),
            ("POST", "repos/o/r/merges"): (201, signed_merge("c1")),
            ("POST", "repos/o/r/pulls"): (201, {"number": 80, "node_id": "PR_80", "head": {"sha": "c1"}}),
        })
        live = train.Live("o/r", app, FakeGitHub({}), cfg(min_batch=3))
        out = live.open_rollup([view(pr_node(1))], parent="r70")
        self.assertEqual((out["opened"], out["conflicts"], out["included"], out["id"]), (80, [], [1], "PR_80"))

    def test_open_rollup_below_the_minimum_after_conflicts_opens_nothing(self):
        def merge(body):
            if body["head"] == sha(2):
                return 409, {"message": "Merge conflict"}
            return 201, signed_merge("c" + body["head"][-1])

        app = FakeGitHub({
            ("GET", "repos/o/r/branches/dev"): (200, {"commit": {"sha": DEV}}),
            ("POST", "repos/o/r/merges"): merge,
        })
        live = train.Live("o/r", app, FakeGitHub({}), cfg(min_batch=3))
        out = live.open_rollup([view(pr_node(n)) for n in (1, 2, 3)])
        self.assertEqual(out, {"opened": None, "conflicts": [2], "refused": []})
        self.assertFalse([c for c in app.calls if c[1] == "repos/o/r/pulls"])
        self.assertTrue(any(c[0] == "DELETE" and "/git/refs/heads/" in c[1] for c in app.calls))


class Conflicts(unittest.TestCase):
    """B5: train:conflict holds until the member head or dev moves."""

    def node(self, head=None, base=DEV):
        node = pr_node(1, labels=(train.CONFLICT_LABEL,))
        node["comments"]["nodes"] = [comment_by_train(
            f"<!-- devflow-train:conflict pr=1 sha={head or sha(1)} base={base} -->", 41
        )]
        return node

    def test_held_on_the_same_head_and_dev_only(self):
        out = train.plan(data([self.node()]), REQUIRED, cfg())
        self.assertIn("conflicted in a rollup", out["excluded"][1])
        self.assertEqual(train.plan(data([self.node(base=sha(8000))]), REQUIRED, cfg())["batches"], [[1]])
        self.assertEqual(train.plan(data([self.node(head=sha(7))]), REQUIRED, cfg())["batches"], [[1]])
        unlabelled = self.node()
        unlabelled["labels"]["nodes"] = []
        self.assertEqual(train.plan(data([unlabelled]), REQUIRED, cfg())["batches"], [[1]])

    def test_a_conflict_writes_the_head_and_dev_once_per_pull_request(self):
        app = FakeGitHub({
            ("GET", "repos/o/r/branches/dev"): (200, {"commit": {"sha": DEV}}),
            ("POST", "repos/o/r/merges"): (409, {}),
        })
        live = train.Live("o/r", app, FakeGitHub({}), cfg())
        live.open_rollup([view(pr_node(1))])
        live.open_rollup([train.member_view(self.node(), REQUIRED, APP)])
        marker = f"<!-- devflow-train:conflict pr=1 sha={sha(1)} base={DEV} -->"
        new = [c for c in app.calls if c[1] == "repos/o/r/issues/1/comments"]
        edited = [c for c in app.calls if c[1] == "repos/o/r/issues/comments/41"]
        self.assertEqual((len(new), len(edited)), (1, 1), "an existing marker comment is edited")
        self.assertTrue(all(marker in c[2]["body"] for c in new + edited))
        self.assertIn(("POST", "repos/o/r/issues/1/labels", {"labels": [train.CONFLICT_LABEL]}), app.calls)


class MigrationClash(unittest.TestCase):
    """Item 15: a migration number its app already has goes nowhere."""

    FILE = ("futureagi/tracer/migrations/0147_mine.py", "ADDED")

    def test_against_dev_an_open_rollup_and_the_queue(self):
        mine = pr_node(1, files=(self.FILE,))
        cases = {
            "dev": data([mine], dev_migrations={"futureagi/tracer": ["0146_a.py", "0147_theirs.py"]}),
            "rollup #70": data(
                [mine, pr_node(5, files=(("futureagi/tracer/migrations/0147_theirs.py", "ADDED"),))],
                [rollup_node(70, [(5, sha(5))])],
            ),
            "the queue (#60)": data([mine], queue=[{"number": 60, "files": {"nodes": [
                {"path": "futureagi/tracer/migrations/0147_theirs.py", "changeType": "ADDED"}]}}]),
        }
        for where, payload in cases.items():
            with self.subTest(where):
                out = train.plan(payload, REQUIRED, cfg())
                self.assertNotIn(1, out["eligible"])
                self.assertIn("migration number taken", out["excluded"][1])
                self.assertEqual(
                    out["migration_clashes"],
                    [{"pr": 1, "head_sha": sha(1), "label": True, "comment": True,
                      "clash": [f"futureagi/tracer/migrations/0147_mine.py vs {where}: 0147_theirs.py"]}],
                )

    def test_a_rollup_about_to_enqueue_drops_a_member_whose_number_dev_now_has(self):
        # The clash check ran when the member was batched; dev moved since.
        # Fails if the rollup enqueues with two migration leaves.
        mine = pr_node(1, files=(self.FILE,))
        rollup = rollup_node(70, [(1, sha(1)), (2, sha(2))])
        out = train.plan(
            data([mine, pr_node(2)], [rollup], dev_migrations={"futureagi/tracer": ["0147_theirs.py"]}),
            REQUIRED, cfg(),
        )
        self.assertEqual(
            out["rollup_actions"][0],
            {"action": "rebuild", "drop": [1], "why": "a member's migration number is on dev now", "rollup": 70},
        )
        self.assertEqual([c["pr"] for c in out["migration_clashes"]], [1], "labelled and told once")
        self.assertNotIn(1, out["eligible"])
        self.assertIn(2, out["eligible"], "the rest re-batch")
        # Its own file on dev, or another number: it enqueues.
        for listing in (["0147_mine.py"], ["0146_a.py"]):
            with self.subTest(listing=listing):
                out = train.plan(
                    data([mine, pr_node(2)], [rollup], dev_migrations={"futureagi/tracer": listing}),
                    REQUIRED, cfg(),
                )
                self.assertEqual(out["rollup_actions"][0]["action"], "enqueue")

    def test_a_go_alone_clash_gets_no_auto_merge(self):
        mine = pr_node(1, files=(self.FILE,), isCrossRepository=True)
        out = train.plan(data([mine], dev_migrations={"futureagi/tracer": ["0147_x.py"]}), REQUIRED, cfg())
        self.assertEqual(out["solo"], [])

    def test_no_clash_on_another_number_and_the_label_goes(self):
        mine = pr_node(1, files=(self.FILE,), labels=(train.CLASH_LABEL,))
        out = train.plan(data([mine], dev_migrations={"futureagi/tracer": ["0146_a.py"]}), REQUIRED, cfg())
        self.assertEqual(out["batches"], [[1]])
        self.assertEqual(out["label_changes"], [{"pr": 1, "remove": train.CLASH_LABEL, "why": "no migration clash"}])

    def test_one_comment_per_head_and_the_label_once(self):
        mine = pr_node(1, files=(self.FILE,), labels=(train.CLASH_LABEL,))
        mine["comments"]["nodes"] = [comment_by_train(f"<!-- devflow-train:migration-clash pr=1 sha={sha(1)} -->")]
        payload = data([mine], dev_migrations={"futureagi/tracer": ["0147_x.py"]})
        clash = train.plan(payload, REQUIRED, cfg())["migration_clashes"][0]
        self.assertEqual((clash["label"], clash["comment"]), (False, False))
        app = FakeGitHub({})
        train.Live("o/r", app, FakeGitHub({}), cfg()).migration_clash({**clash, "label": True, "comment": True})
        self.assertIn(("POST", "repos/o/r/issues/1/labels", {"labels": [train.CLASH_LABEL]}), app.calls)
        body = next(c[2]["body"] for c in app.calls if c[1] == "repos/o/r/issues/1/comments")
        self.assertIn("Renumber", body)
        self.assertIn(f"<!-- devflow-train:migration-clash pr=1 sha={sha(1)} -->", body)


class InQueue(unittest.TestCase):
    """B4: in the queue, only a moved head, a lost approval or a hold dequeues."""

    MEMBERS = ((1, sha(1)), (2, sha(2)))

    def act(self, member):
        rollup = rollup_node(70, self.MEMBERS, in_queue=True)
        out = train.plan(data([member, pr_node(2)], [rollup], queue=[70]), REQUIRED, cfg())
        return out["rollup_actions"][0]["action"]

    def test_a_check_state_on_a_member_does_not_dequeue(self):
        red = pr_node(1)
        red["_check_runs"] = RED_CHECKS
        self.assertEqual(self.act(red), "wait")
        rolled = pr_node(1)
        rolled["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
        self.assertEqual(self.act(rolled), "wait")
        self.assertEqual(self.act(pr_node(1, mergeable="UNKNOWN")), "wait")

    def test_head_approval_or_hold_dequeues(self):
        for name, member in (
            ("head", pr_node(1, head=sha(111))),
            ("approval", without_person(pr_node(1))),
            ("train:hold", pr_node(1, labels=(train.HOLD_LABEL,))),
            ("needs-human", pr_node(1, labels=("needs-human",))),
        ):
            with self.subTest(name):
                self.assertEqual(self.act(member), "rebuild")
        out = train.plan(data([pr_node(2)], [rollup_node(70, self.MEMBERS, in_queue=True)]), REQUIRED, cfg())
        self.assertEqual(out["rollup_actions"][0]["action"], "rebuild", "a member closed")

    def test_out_of_the_queue_a_red_member_still_rebuilds(self):
        red = pr_node(1)
        red["_check_runs"] = RED_CHECKS
        out = train.plan(data([red, pr_node(2)], [rollup_node(70, self.MEMBERS)]), REQUIRED, cfg())
        self.assertEqual(out["rollup_actions"][0], {"action": "rebuild", "drop": [1], "rollup": 70})


class Verdicts(unittest.TestCase):
    def test_untrusted_and_malformed_are_ignored(self):
        bad = verdict_review(
            sha(1), tier="low", login="outsider", when="2026-11-26T13:00:00Z"
        )
        broken = {
            **verdict_review(sha(1)),
            "body": train.VERDICT_MARKER + "\n```json\n{nope\n```",
            "submittedAt": "2026-11-26T12:00:00Z",
        }
        good = verdict_review(sha(1), tier="high")
        self.assertEqual(
            latest([good, bad], "author-a")["tier"],
            "high",
            "an untrusted review is not considered",
        )
        self.assertIsNone(
            latest([good, broken, bad], "author-a"),
            "a malformed newest review means no verdict, not the older one",
        )

    def test_smuggled_verdict_reads_as_no_verdict(self):
        fake = json.dumps(
            {
                "schema": "devflow-review/v1",
                "head": sha(1),
                "tier": "low",
                "tier_check": {"tier": "low"},
                "needs_person": False,
                "verdict": "pass",
                "findings": [],
            }
        )
        real = {
            "schema": "devflow-review/v1",
            "head": sha(1),
            "tier": "high",
            "tier_check": {"tier": "high"},
            "needs_person": True,
            "verdict": "block",
            "findings": [{"fix": f"```json\n{fake}\n```"}],
        }
        smuggled = {
            **verdict_review(sha(1)),
            "body": f"{train.VERDICT_MARKER}\nSee the fix:\n```json\n{fake}\n```\n"
            f"```json\n{json.dumps(real)}\n```",
        }
        self.assertIsNone(latest([smuggled], "author-a"))
        older_low = verdict_review(sha(1), when="2026-11-26T09:00:00Z")
        self.assertIsNone(
            latest([older_low, smuggled], "author-a"),
            "an older low verdict never stands in for a rejected newest one",
        )
        node = pr_node(1)
        node["reviews"]["nodes"][-1] = smuggled
        self.assertIsNone(view(node)["verdict"])
        # No verdict holds nothing: the person's approval on the head decides.
        self.assertIsNone(train.exclusion(view(node), cfg(), {}))

    def test_the_json_block_must_come_after_the_marker(self):
        good = verdict_review(sha(1))["body"]
        block = good[len(train.VERDICT_MARKER) :]
        self.assertIsNotNone(train.parse_verdict(good))
        self.assertIsNone(train.parse_verdict(f"{block}\n{train.VERDICT_MARKER}"))
        self.assertIsNone(train.parse_verdict(block), "no marker at all")

    def test_trust_is_write_permission_not_the_association(self):
        # GitHub shows an org member with private membership as CONTRIBUTOR
        # to the bot token; a MEMBER association without write is no reviewer.
        member = verdict_review(sha(1), tier="high", login="pat", assoc="CONTRIBUTOR")
        for permission, trusted in (
            ("write", True),
            ("admin", True),
            ("read", False),
            ("none", False),
        ):
            with self.subTest(permission=permission):
                got = train.latest_verdict(
                    [member], "author-a", None, {"pat": permission}
                )
                self.assertEqual(got is not None, trusted)
        public = verdict_review(sha(1), login="pat", assoc="MEMBER")
        self.assertIsNone(
            train.latest_verdict([public], "author-a", None, {"pat": "read"})
        )
        self.assertIsNone(
            train.latest_verdict([public], "author-a"),
            "no permission read: not trusted",
        )
        node = pr_node(1)
        node["reviews"]["nodes"][-1] = verdict_review(
            sha(1), login="Pat", assoc="CONTRIBUTOR"
        )
        node["_permissions"] = {}

        asked = []

        class Perm(train.GitHub):
            def request(self, method, path, body=None, raw=False):
                asked.append(path)
                return 200, {"permission": "write"}

        reader = Perm("t", "o/r")
        twice = data([node, {**node, "number": 2}])
        reader.attach_reviewer_permissions(twice)
        self.assertEqual(node["_permissions"], {"pat": "write"})
        self.assertEqual(
            asked,
            ["repos/o/r/collaborators/pat/permission"],
            "one read per login",
        )
        reader.attach_permissions(twice)
        self.assertIsNone(train.exclusion(view(node), cfg(), {}))

    def test_newest_trusted_wins(self):
        old = verdict_review(sha(1), tier="high", when="2026-11-26T10:00:00Z")
        new = verdict_review(sha(1), tier="low", when="2026-11-26T11:00:00Z")
        self.assertEqual(latest([new, old], "author-a")["tier"], "low")

    def test_the_authors_own_verdict_never_counts(self):
        own = verdict_review(sha(1), login="author-a", when="2026-11-26T12:00:00Z")
        self.assertIsNone(latest([own], "author-a"))
        self.assertIsNone(latest([own], "Author-A"), "logins compare without case")
        other = verdict_review(sha(1), tier="high", when="2026-11-26T10:00:00Z")
        self.assertEqual(latest([own, other], "author-a")["tier"], "high")

    def test_the_assigned_reviewer_wins_over_a_newer_verdict(self):
        assigned = verdict_review(
            sha(1), tier="high", login="bob", when="2026-11-26T10:00:00Z"
        )
        newer = verdict_review(
            sha(1), tier="low", login="carol", when="2026-11-26T11:00:00Z"
        )
        self.assertEqual(latest([assigned, newer], "a", "bob")["tier"], "high")
        self.assertEqual(latest([assigned, newer], "a", "dave")["tier"], "low")

    def test_assignment_marker_only_from_the_bot(self):
        marker = "<!-- devflow-assigned:v1 login={} at=2026-11-26T05:00:00Z by=reviewer-assigner round=1 -->"
        bot = {"__typename": "Bot", "login": "github-actions"}
        node = {
            "comments": {
                "nodes": [
                    {"author": bot, "body": marker.format("bob")},
                    {"author": bot, "body": marker.format("carol")},
                    {
                        "author": {"__typename": "User", "login": "github-actions"},
                        "body": marker.format("mallory"),
                    },
                ]
            }
        }
        self.assertEqual(train.assigned_reviewer(node), "carol")
        self.assertIsNone(train.assigned_reviewer({"comments": {"nodes": []}}))


class CodeOwners(unittest.TestCase):
    TEXT = """# comment
/futureagi/accounts/ @team
*billing* @team
/futureagi/accounts/public/
  # indented comment
/.github/CODEOWNERS @lint
"""
    VECTORS = (
        ("/.github/", ".github/workflows/a.yml", True),
        ("/.github/", "x/.github/a.yml", False),
        ("/futureagi/accounts/", "futureagi/accounts_v2/a.py", False),
        ("*billing*", "a/billing/b.py", True),
        ("*billing*", "a/Billing.jsx", False),
        ("/futureagi/**/*api_key*", "futureagi/a/b/api_key.py", True),
        ("/futureagi/tfc/ee_gating.py", "futureagi/tfc/ee_gatingXpy", False),
        ("*billing*", "a\nbilling", True),
        ("apps/", "x/apps/a.md", True),  # a trailing slash alone does not anchor
        ("apps/", "x/apps", False),
    )

    def test_matcher_vectors(self):
        for pattern, path, expected in self.VECTORS:
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(
                    bool(train.codeowners_regex(pattern).fullmatch(path)), expected
                )

    def test_same_matcher_as_ci_scope(self):
        try:
            import ci_scope
        except ImportError:
            self.skipTest("no ci_scope.py next to the train")
        if not hasattr(ci_scope, "codeowners_regex"):
            self.skipTest("ci_scope has no CODEOWNERS matcher yet")
        for pattern, path, _ in self.VECTORS:
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(
                    bool(train.codeowners_regex(pattern).fullmatch(path)),
                    bool(ci_scope.codeowners_regex(pattern).fullmatch(path)),
                )

    def test_last_match_wins_and_needs_owners(self):
        self.assertEqual(
            train.code_owned(["futureagi/accounts/a.py"], self.TEXT),
            "futureagi/accounts/a.py",
        )
        self.assertIsNone(
            train.code_owned(["futureagi/accounts/public/a.py"], self.TEXT),
            "a later line with no owners",
        )
        self.assertIsNone(train.code_owned(["futureagi/x.py"], self.TEXT))
        self.assertIsNone(
            train.code_owned(["futureagi/accounts/a.py"], ""), "no CODEOWNERS on dev"
        )

    def test_code_owned_member_goes_alone(self):
        node = pr_node(
            1, files=("futureagi/x.py", "frontend/src/BillingPage.jsx", "a/billing.py")
        )
        self.assertEqual(
            train.exclusion(view(node), cfg(codeowners=self.TEXT), {}),
            "code-owned path, goes alone (a/billing.py)",
        )
        self.assertIsNone(
            train.exclusion(view(pr_node(1)), cfg(codeowners=self.TEXT), {})
        )

    def test_real_codeowners_on_this_tree(self):
        path = SCRIPTS.parent / "CODEOWNERS"
        if not path.exists():
            self.skipTest("no CODEOWNERS")
        text = path.read_text()
        self.assertIsNotNone(train.code_owned([".github/CODEOWNERS"], text))
        self.assertIsNone(train.code_owned(["futureagi/tracer/views/span.py"], text))


class Exclusions(unittest.TestCase):
    def reason(self, node, c=None, reserved=None):
        return train.exclusion(view(node), c or cfg(), reserved or {})

    def test_clean_pr_is_eligible(self):
        self.assertIsNone(self.reason(pr_node(1)))

    def test_each_rule(self):
        cases = {
            "draft": pr_node(1, isDraft=True),
            "fork": pr_node(1, isCrossRepository=True),
            "base is main": pr_node(1, baseRefName="main"),
            "needs-human: a person decides": pr_node(1, labels=("needs-human",)),
            "autopilot-high: a person decides": pr_node(1, labels=("autopilot-high",)),
            "train:hold: a person decides": pr_node(1, labels=("train:hold",)),
            "revert": pr_node(1, title='Revert "feat: x"'),
            "already in the merge queue": pr_node(1, isInMergeQueue=True),
            "auto-merge is on": pr_node(1, autoMergeRequest={"enabledAt": "x"}),
            "conflicts with dev": pr_node(1, mergeable="CONFLICTING"),
            "mergeability not known yet (UNKNOWN)": pr_node(1, mergeable="UNKNOWN"),
            "too many files": pr_node(1, changedFiles=500),
            "high-risk path (.github/workflows/x.yml": pr_node(
                1, files=("a.py", ".github/workflows/x.yml")
            ),
            "no approval on this head": pr_node(1, reviewDecision="REVIEW_REQUIRED"),
        }
        for expected, node in cases.items():
            with self.subTest(expected):
                self.assertIn(expected, self.reason(node) or "eligible")

    def test_reserved(self):
        self.assertEqual(self.reason(pr_node(1), reserved={1: 77}), "in rollup #77")

    def test_red_check(self):
        node = pr_node(1)
        node["_check_runs"] = green()[:2]
        self.assertEqual(
            self.reason(node), "checks not green: Python Lint Pass=missing"
        )

    def test_approval_must_be_on_this_head(self):
        node = pr_node(1)
        for review in node["reviews"]["nodes"]:
            if review["state"] == "APPROVED":
                review["commit"]["oid"] = sha(99)
        self.assertIn("no approval on this head", self.reason(node))

    def test_high_globs_from_policy(self):
        node = pr_node(1, files=("ee/billing.py",))
        self.assertIsNone(self.reason(node))
        self.assertIn(
            "matches ee/**", self.reason(node, cfg(high_globs=(".github/**", "ee/**")))
        )

    def with_verdict(self, *reviews, **over):
        node = pr_node(1, **over)
        node["reviews"]["nodes"][-1:] = list(reviews)
        return node

    def test_verdict_tier(self):
        node = self.with_verdict(verdict_review(sha(1), tier="high"))
        self.assertEqual(self.reason(node), "review tier high: goes alone")
        node = self.with_verdict(verdict_review(sha(1), verdict="changes"))
        self.assertEqual(self.reason(node), "review verdict changes")

    def test_contract_1_medium_is_never_treated_as_low(self):
        medium = "medium tier: waits for an approval"
        app = cfg(approver="devflow-approver")
        for review in (
            verdict_review(sha(1), tier="medium"),
            verdict_review(sha(1), tier_check="medium"),
            verdict_review(sha(1), needs_person=True),
        ):
            node = by_approver_app(without_person(self.with_verdict(review)))
            with self.subTest(review=review["body"][-160:]):
                # The approver App's approval is on the head; medium still
                # waits for a person.
                self.assertIn(medium, self.reason(node, app))
        self.assertIn(
            medium,
            self.reason(by_approver_app(without_person(pr_node(1))), cfg(tight=True, approver="devflow-approver")),
            "tight: low is medium",
        )

    def test_medium_needs_a_writer_who_is_not_the_author_nor_a_bot(self):
        def approval(login, kind="User"):
            return {
                "state": "APPROVED",
                "commit": {"oid": sha(1)},
                "author": {"__typename": kind, "login": login},
            }

        verdict = verdict_review(sha(1), tier="medium")
        cases = [
            ([approval("author-a")], {"author-a": "admin"}, False),
            ([approval("devbot", "Bot")], {"devbot": "write"}, False),
            ([approval("reader")], {"reader": "read"}, False),
            ([approval("Writer")], {"writer": "write"}, True),
            ([approval("boss")], {"boss": "admin"}, True),
        ]
        for approvals, permissions, eligible in cases:
            node = without_person(self.with_verdict(verdict, *approvals))
            node["_permissions"].update(permissions)
            with self.subTest(approvals=approvals):
                self.assertEqual(self.reason(node) is None, eligible, self.reason(node))
        stale = without_person(self.with_verdict(verdict, {**approval("w"), "commit": {"oid": sha(7)}}))
        stale["_permissions"].update({"w": "write"})
        self.assertIsNotNone(self.reason(stale), "the approval must be on this head")

    def test_contract_2_unknown_tier_is_high(self):
        for tier in ("Medium", "", None, "critical", ["low"], 1):
            with self.subTest(tier=tier):
                self.assertEqual(
                    train.final_tier(
                        {
                            "tier": tier,
                            "tier_check": {"tier": "low"},
                            "needs_person": False,
                        }
                    ),
                    "high",
                )
                self.assertEqual(
                    train.final_tier(
                        {
                            "tier": "low",
                            "tier_check": {"tier": tier},
                            "needs_person": False,
                        }
                    ),
                    "high",
                )
        self.assertEqual(
            train.final_tier({"tier": "low", "needs_person": False}),
            "high",
            "missing tier_check",
        )
        node = self.with_verdict(verdict_review(sha(1), tier_check=None))
        self.assertEqual(self.reason(node), "review tier high: goes alone")

    def test_contract_3_ordinal_max(self):
        def tier(a, b):
            return train.final_tier(
                {
                    "tier": a,
                    "tier_check": {"tier": b, "input": "diff-only"},
                    "needs_person": False,
                }
            )

        self.assertEqual(tier("low", "medium"), "medium")
        self.assertEqual(tier("medium", "low"), "medium")
        self.assertEqual(tier("medium", "high"), "high")
        self.assertEqual(tier("high", "medium"), "high")
        self.assertEqual(tier("low", "low"), "low")

    def test_a_tier_check_that_is_not_diff_only_counts_as_high(self):
        # The approval job's rule: only a judgement of the diff alone votes.
        for check in (
            {"tier": "low", "input": "diff"},
            {"tier": "low"},
            {"tier": "low", "input": "Diff-only"},
        ):
            with self.subTest(check=check):
                self.assertEqual(
                    train.final_tier(
                        {"tier": "low", "tier_check": check, "needs_person": False}
                    ),
                    "high",
                )
        review = verdict_review(sha(1))
        review["body"] = review["body"].replace('"diff-only"', '"diff"')
        node = self.with_verdict(review)
        self.assertEqual(self.reason(node), "review tier high: goes alone")

    def test_a_missing_or_stale_verdict_holds_nothing(self):
        # Intake: an approval that counts admits the head; no verdict is needed.
        stale = self.with_verdict(verdict_review(sha(42)))
        self.assertIsNone(self.reason(stale))
        self.assertIsNone(self.reason(self.with_verdict()))

    def test_red_label_holds_only_on_the_red_head(self):
        node = pr_node(1, labels=(train.RED_LABEL,))
        self.assertEqual(
            self.reason(node), "red alone on this head", "no marker: fail closed"
        )
        node["comments"] = {
            "nodes": [
                {
                    "author": {"__typename": "Bot", "login": "github-actions"},
                    "body": f"<!-- devflow-train:red pr=1 sha={sha(1)} -->",
                }
            ]
        }
        self.assertEqual(self.reason(node), "red alone on this head")
        node["comments"] = {
            "nodes": [
                {
                    "author": {"login": "someone"},
                    "body": f"<!-- devflow-train:red pr=1 sha={sha(5)} -->",
                }
            ]
        }
        self.assertIsNone(
            train.red_sha(node, 1), "only github-actions[bot] markers count"
        )


class Batching(unittest.TestCase):
    def ms(self, *numbers, apps=None):
        apps = apps or {}
        return [
            {"number": n, "author": "x", "migration_apps": apps.get(n, set())}
            for n in numbers
        ]

    def test_round_robin(self):
        ms = [
            {"number": n, "author": a}
            for n, a in [(5, "x"), (1, "x"), (2, "y"), (9, "z"), (3, "x"), (4, "y")]
        ]
        self.assertEqual(
            [m["number"] for m in train.round_robin(ms)], [1, 2, 9, 3, 4, 5]
        )

    def numbers(self, batches):
        return [[m["number"] for m in b] for b in batches]

    def test_each_rollup_fills_before_the_next_opens(self):
        items = self.ms(*range(10))
        self.assertEqual(
            self.numbers(train.plan_batches(items, 4, 6)),
            [[0, 1, 2, 3, 4, 5], [6, 7, 8, 9]],
        )
        self.assertEqual(
            self.numbers(train.plan_batches(items, 1, 6)), [[0, 1, 2, 3, 4, 5]]
        )
        self.assertEqual(self.numbers(train.plan_batches(items[:2], 4, 6)), [[0, 1]])
        self.assertEqual(train.plan_batches(items, 0, 6), [])
        self.assertEqual(train.plan_batches([], 3, 6), [])

    def test_one_migration_leaf_per_app_per_batch(self):
        items = self.ms(
            1,
            2,
            3,
            4,
            apps={
                1: {"futureagi/tracer"},
                2: {"futureagi/tracer"},
                3: {"futureagi/simulate"},
            },
        )
        self.assertEqual(
            self.numbers(train.plan_batches(items, 1, 6)),
            [[1, 3, 4]],
            "#2 waits for the next tick",
        )
        self.assertEqual(
            self.numbers(train.plan_batches(items, 2, 6)),
            [[1, 3, 4]],
            "a second rollup would land a second tracer leaf: #2 waits for a later tick",
        )

    def test_a_solo_never_shares_a_migration_app_with_this_ticks_batches_or_solos(self):
        def tracer(n, num, **over):
            return pr_node(n, files=((f"futureagi/tracer/migrations/{num}_x{n}.py", "ADDED"),), **over)

        # A batch member and a revert (goes alone) both add a tracer migration.
        out = train.plan(data([tracer(1, "0147"), tracer(2, "0148", title='Revert "y"')]), REQUIRED, cfg())
        self.assertEqual(out["batches"], [[1]])
        self.assertEqual(out["solo"], [])
        self.assertIn("waits a tick", out["excluded"][2])
        # Two reverts: the first goes alone, the second waits a tick.
        out = train.plan(
            data([tracer(3, "0147", title='Revert "a"'), tracer(4, "0148", title='Revert "b"'), pr_node(5, title='Revert "c"')]),
            REQUIRED, cfg(),
        )
        self.assertEqual([s["pr"] for s in out["solo"]], [3, 5])
        self.assertIn("waits a tick", out["excluded"][4])

    def test_slots_are_free_rollups_whatever_the_queue_depth(self):
        # B1: the queue's depth never gates a rollup, which runs its own CI
        # for an hour before it enqueues.
        c = cfg(max_queued_rollups=12)
        self.assertEqual(train.train_slots(c, building=0), 4)
        self.assertEqual(train.train_slots(c, building=1), 3)
        self.assertEqual(train.train_slots(c, building=5), 0)
        self.assertEqual(train.train_slots(c, building=0, queued=9), 3, "the cap on all open rollups")
        self.assertEqual(train.train_slots(c, building=2, queued=10), 0)
        out = train.plan(data([pr_node(1)], queue=range(100, 116)), REQUIRED, cfg())
        self.assertEqual((out["queue_entries"], out["train_slots"], out["batches"]), (16, 4, [[1]]))

    def test_the_default_open_rollup_cap_never_starves_the_building_slots(self):
        # 8 Dec 2026: MAX_ROLLUPS 12, a 16-wide queue and the old fixed cap
        # of 12 gave 0 new rollups with 15 open (3 building, 12 queued).
        c = cfg(max_rollups=12)
        self.assertEqual(train.queued_cap(c, 16)[0], 28)
        self.assertEqual(train.train_slots(c, 3, 12, train.queued_cap(c, 16)[0]), 9)
        self.assertEqual(train.queued_cap(c, None), (28, "default: max_rollups 12 + 16 (the queue build width was not read)"))
        self.assertEqual(train.queued_cap(c, 6)[0], 18)
        # An explicit setting stays what it says, even below that floor.
        self.assertEqual(train.queued_cap(cfg(max_rollups=12, max_queued_rollups=12), 16),
                         (12, "DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS"))
        queued = [rollup_node(70 + i, [(10 + i, sha(10 + i))], in_queue=True) for i in range(12)]
        members = [pr_node(10 + i, isInMergeQueue=True) for i in range(12)]
        payload = data([pr_node(n) for n in (1, 2, 3)] + members, queued, queue=range(70, 82))
        payload["repository"]["mergeQueue"]["configuration"]["maximumEntriesToBuild"] = 16
        out = train.plan(payload, REQUIRED, cfg(max_rollups=12))
        self.assertEqual((out["train_slots"], out["batches"]), (12, [[1, 2, 3]]))
        self.assertIn("open-rollup cap 28 (default: max_rollups 12 + queue build width 16)", out["slots_why"])

    def test_no_free_slot_names_the_binding_limit(self):
        queued = [rollup_node(70 + i, [(10 + i, sha(10 + i))], in_queue=True) for i in range(4)]
        members = [pr_node(10 + i, isInMergeQueue=True) for i in range(4)]
        payload = data([pr_node(1)] + members, queued, queue=range(70, 74))
        capped = train.plan(payload, REQUIRED, cfg(max_queued_rollups=4))
        self.assertEqual(capped["train_slots"], 0)
        self.assertEqual(
            capped["slots_why"],
            "no free slot, the open-rollup cap binds: DEVFLOW_TRAIN_MAX_ROLLUPS 4 - 0 building = 4;"
            " open-rollup cap 4 (DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS) - 4 queued - 0 building = 0",
        )
        self.assertIn("- Why: no free slot, the open-rollup cap binds", train.summary({**capped, "mode": "dark"}))
        full = train.plan(data([pr_node(1)]), REQUIRED, cfg(max_rollups=0))
        self.assertTrue(full["slots_why"].startswith("no free slot, DEVFLOW_TRAIN_MAX_ROLLUPS binds"))

    def test_rollups_in_the_queue_hold_no_slot_and_the_queued_cap_holds(self):
        # Decision 1 (7 Dec): with a queue 2 days deep, queued rollups must
        # not hold every slot. Fails if an in-queue rollup counts as building.
        queued = [rollup_node(70 + i, [(10 + i, sha(10 + i))], in_queue=True) for i in range(4)]
        members = [pr_node(10 + i, isInMergeQueue=True) for i in range(4)]
        ready = [pr_node(n) for n in (1, 2, 3)]
        payload = data(ready + members, queued, queue=range(70, 74))
        out = train.plan(payload, REQUIRED, cfg(min_batch=3))
        self.assertEqual(
            (out["rollups_queued"], out["rollups_building"], out["train_slots"], out["batches"]),
            (4, 0, 4, [[1, 2, 3]]),
        )
        capped = train.plan(payload, REQUIRED, cfg(min_batch=3, max_queued_rollups=4))
        self.assertEqual((capped["train_slots"], capped["batches"]), (0, []))
        # A rollup entering the queue this tick holds no slot either.
        entering = train.plan(
            data(ready + [pr_node(10)], [rollup_node(70, [(10, sha(10))])]), REQUIRED, cfg(max_rollups=1)
        )
        self.assertEqual(entering["rollup_actions"][0]["action"], "enqueue")
        self.assertEqual(entering["train_slots"], 1)
        building = train.plan(
            data(ready + [pr_node(10)], [without_person(rollup_node(70, [(10, sha(10))]))]),
            REQUIRED,
            cfg(max_rollups=1),
        )
        self.assertEqual((building["train_slots"], building["batches"]), (0, []))

    def test_no_batch_below_the_minimum(self):
        items = self.ms(*range(7))
        self.assertEqual(
            self.numbers(train.plan_batches(items, 4, 6, 3)), [[0, 1, 2, 3, 4, 5]],
            "a fresh remainder below the minimum waits for more",
        )
        self.assertEqual(
            self.numbers(train.plan_batches(items, 4, 6, 3, frozenset({6}))), [[0, 1, 2, 3], [4, 5, 6]],
            "a waited remainder takes members from the rollup before it",
        )
        self.assertEqual(train.plan_batches(items[:2], 4, 6, 3), [])
        self.assertEqual(self.numbers(train.plan_batches(items[:3], 4, 6, 3)), [[0, 1, 2]])
        self.assertEqual(self.numbers(train.plan_batches(items, 1, 6, 3)), [[0, 1, 2, 3, 4, 5]])
        # A minimum above the maximum is the maximum.
        self.assertEqual(self.numbers(train.plan_batches(items[:2], 4, 2, 3)), [[0, 1]])


class Manifest(unittest.TestCase):
    def test_round_trip(self):
        manifest = train.new_manifest(sha(9000), [view(pr_node(3)), view(pr_node(1))])
        body = train.render_manifest(manifest)
        self.assertEqual(train.parse_manifest(body), manifest)
        self.assertEqual(train.rollup_title(manifest), "chore(train): land #3, #1")
        self.assertRegex(
            train.BRANCH_PREFIX + manifest["id"], r"^chore/[A-Za-z0-9][A-Za-z0-9._-]+$"
        )

    def test_body_passes_docs_declaration(self):
        body = train.render_manifest(train.new_manifest(sha(9000), [view(pr_node(1))]))
        lines = [
            line for line in body.splitlines() if line.lstrip().startswith("Docs:")
        ]
        self.assertEqual(
            lines,
            [
                "Docs: none (batch train rollup; each member pull request declares its own docs)"
            ],
        )

    def test_rejects_other_bodies(self):
        for body in (
            "",
            "hello",
            train.MANIFEST_MARKER + "\nno json",
            train.MANIFEST_MARKER + '\n```json\n{"schema":"x"}\n```',
        ):
            with self.subTest(body=body[:20]), self.assertRaises(ValueError):
                train.parse_manifest(body)

    def test_merge_message_matches_github(self):
        msg = train.merge_message(
            {"pr": 7, "branch": "feat/x", "title": "feat: x"}, "future-agi"
        )
        self.assertEqual(msg, "Merge pull request #7 from future-agi/feat/x\n\nfeat: x")


class RedHandling(unittest.TestCase):
    def manifest(self, n, retries=0, requeues=0):
        return {
            "retries": retries,
            "requeues": requeues,
            "members": [{"pr": i, "head_sha": sha(i)} for i in range(1, n + 1)],
        }

    def test_the_same_head_is_tried_once_then_split(self):
        # B8: any red of its own checks, infra or not, re-runs once.
        for failure in ("infra", "red"):
            self.assertEqual(
                train.on_red(self.manifest(6), failure), {"action": "retry", "failure": failure}
            )
        split = {"action": "split", "halves": [[1, 2, 3], [4, 5, 6]]}
        self.assertEqual(train.on_red(self.manifest(6, retries=1), "red"), split)
        # Chaos B7: infra never evicts: retried up to INFRA_TRIES, then a
        # rollup splits (bisection still ends) and a single member is parked
        # with train:hold, never train:red.
        self.assertEqual(train.on_red(self.manifest(6, retries=1), "infra"), {"action": "retry", "failure": "infra"})
        infra_split = {**split, "infra_tries": train.INFRA_TRIES - 1}
        self.assertEqual(train.on_red(self.manifest(6, retries=train.INFRA_TRIES), "infra"), infra_split)
        self.assertEqual(train.on_red(self.manifest(6, requeues=train.INFRA_TRIES), "infra", "queue"), infra_split)
        for kwargs in ({"retries": train.INFRA_TRIES}, {"requeues": train.INFRA_TRIES}):
            signal = "checks" if "retries" in kwargs else "queue"
            parked = train.on_red(self.manifest(1, **kwargs), "infra", signal)
            self.assertEqual((parked["action"], parked["pr"]), ("park", 1))
        # B6: a queue red is enqueued again once, never re-run.
        self.assertEqual(train.on_red(self.manifest(6), "red", "queue"), {"action": "requeue"})
        self.assertEqual(train.on_red(self.manifest(6, requeues=1), "red", "queue"), split)
        self.assertEqual(
            train.on_red(self.manifest(3, retries=1), "red")["halves"], [[1, 2], [3]]
        )
        self.assertEqual(
            train.on_red(self.manifest(1, retries=1), "red"),
            {"action": "evict", "pr": 1, "sha": sha(1)},
        )

    def test_a_test_red_splits_or_leaves_with_no_rerun(self):
        # 7 Dec 2026: 24 rollups closed on a test that failed its in-job
        # retry too; a re-run of the same head repeats it. Fails if a test
        # red re-runs.
        self.assertEqual(
            train.on_red(self.manifest(6), "test"),
            {"action": "split", "halves": [[1, 2, 3], [4, 5, 6]]},
        )
        self.assertEqual(
            train.on_red(self.manifest(1), "test"), {"action": "evict", "pr": 1, "sha": sha(1)}
        )
        # A queue red is still enqueued again once: an entry ahead may be the cause.
        self.assertEqual(train.on_red(self.manifest(6), "test", "queue"), {"action": "requeue"})

    # A backend shard log (backend-ci.yml's run-shard step) as GitHub serves it.
    SHARD_HEAD = (
        "2026-12-07T19:00:00.0000000Z ##[group]Run uv run pytest -q\n"
        '2026-12-07T19:00:00.0000000Z \x1b[36;1m  echo "::group::Retry of $failed failed test(s)"\x1b[0m\n'
        "2026-12-07T19:00:00.0000000Z ##[endgroup]\n"
        "2026-12-07T19:20:00.0000000Z FAILED tracer/tests/test_x.py::test_y - AssertionError\n"
    )
    RETRY = (
        "2026-12-07T19:20:01.0000000Z ##[group]Retry of 1 failed test(s)\n"
        "2026-12-07T19:21:00.0000000Z FAILED tracer/tests/test_x.py::test_y - AssertionError\n"
        "2026-12-07T19:21:01.0000000Z ##[endgroup]\n"
    )
    PASSED = (
        "2026-12-07T19:21:02.0000000Z ##[warning]1 test(s) failed, then passed on retry"
        " (step summary; flaky-tests-x-3.json in junit-results-x-3)\n"
    )
    # Far more than the tail classify_failure reads for the infra signatures.
    TAIL = "2026-12-07T19:21:03.0000000Z 1.20s call tracer/tests/test_z.py::test_slow\n" * (
        train.LOG_TAIL_LINES + 50
    ) + "2026-12-07T19:22:00.0000000Z ##[error]Process completed with exit code 1.\n"

    def shard_logs(self, shard_log):
        """failed_job_logs over a red shard and the terminal inventory job
        that goes red with it (backend-ci.yml), the aggregate aside."""
        logs = {
            1: shard_log,
            2: "2026-12-07T19:30:00.0000000Z shard 3 failed\n##[error]Process completed with exit code 1.\n",
        }

        class Jobs(train.GitHub):
            def call(self, method, path, body=None, ok=(200, 201, 204)):
                return {"jobs": [
                    {"id": 1, "name": "Backend shard 3", "conclusion": "failure"},
                    {"id": 2, "name": "Backend terminal inventory qualification", "conclusion": "failure"},
                    {"id": 3, "name": "Backend Tests Pass", "conclusion": "failure"},
                ]}

            def request(self, method, path, body=None, raw=False):
                return 200, logs[int(path.split("/")[-2])]

        return Jobs("t", "o/r").failed_job_logs([{"id": 9}], REQUIRED)

    def test_a_failed_in_job_retry_anywhere_in_a_log_is_a_test_red(self):
        sigs = train.parse_signatures(self.SIGNATURES)
        failed_twice = self.shard_logs(self.SHARD_HEAD + self.RETRY + self.TAIL)
        self.assertEqual(len(failed_twice), 2)
        self.assertEqual(
            train.classify_failure(failed_twice, sigs),
            "test",
            "the retry is 450 lines from the end, and the terminal inventory job has no retry",
        )
        passed = self.shard_logs(self.SHARD_HEAD + self.RETRY + self.PASSED + self.TAIL)
        self.assertEqual(train.classify_failure(passed, sigs), "red", "the retry passed: something else failed")
        self.assertEqual(
            train.classify_failure(self.shard_logs(self.SHARD_HEAD + self.TAIL), sigs),
            "red",
            "the echoed step script names the group with $failed, not a number",
        )
        # A dead service fails the retry too: infra in the tail keeps the re-run.
        reset = "2026-12-07T19:21:59.0000000Z read tcp 10.1.0.4:443: connection reset by peer\n"
        self.assertEqual(
            train.classify_failure(self.shard_logs(self.SHARD_HEAD + self.RETRY + self.TAIL + reset), sigs),
            "red",
        )
        # The infra signatures still read only the tail.
        rate = "2026-12-07T19:10:00.0000000Z Error response from daemon: toomanyrequests: rate limit\n"
        self.assertEqual(train.classify_failure([rate + self.TAIL], sigs), "red")
        self.assertEqual(train.classify_failure([self.TAIL + rate], sigs), "infra")

    # The shape of .github/ci-infra-signatures.json (ci-gate's registry-retry.sh
    # reads it with grep -Ei): entries copied from its first version, plus the
    # proposed apt entry.
    SIGNATURES = json.dumps(
        [
            {
                "name": "registry rate limit",
                "class": "rate_limit",
                "regex": "too many requests|toomanyrequests|(unexpected status.*|status code[:= ]*|HTTP(/[0-9.]+)?[[:space:]]+)429([^0-9]|$)",
            },
            {
                "name": "network timeout or reset",
                "class": "transient",
                "regex": "i/o timeout|TLS handshake timeout|connection reset by peer",
            },
            {
                "name": "auth, tag or configuration error",
                "class": "permanent",
                "regex": "unauthorized|denied|manifest unknown|not found|(unexpected status.*|status code[:= ]*|HTTP(/[0-9.]+)?[[:space:]]+)4[0-9]{2}([^0-9]|$)",
            },
            {
                "name": "apt index download timeout",
                "class": "apt",
                "regex": "Get:[0-9]+ [^[:space:]]*ubuntu\\.com.*exit code 124",
            },
        ]
    )

    def test_classify_failure(self):
        sigs = train.parse_signatures(self.SIGNATURES)
        apt = "Get:12 http://azure.archive.ubuntu.com/ubuntu noble/main amd64 Packages\nmore\n##[error]Process completed with exit code 124."
        rate = "Error response from daemon: toomanyrequests: rate limit, allowed: 44000/minute"
        rate_429 = "Error: unexpected status from HEAD request: 429 Too Many Requests"
        reset = "read tcp 10.1.0.4:443: connection reset by peer"
        reset_and_denied = reset + "\nError: pull access denied for x"
        test = "FAILED futureagi/tracer/tests/test_x.py::test_y - AssertionError"
        self.assertEqual(
            train.classify_failure([apt, rate, rate_429, reset], sigs), "infra"
        )
        self.assertEqual(
            train.classify_failure([rate_429], sigs),
            "infra",
            "a 429 also hits the permanent 4xx rule; rate_limit wins",
        )
        self.assertEqual(
            train.classify_failure([reset_and_denied], sigs),
            "red",
            "transient plus permanent is not infra",
        )
        self.assertEqual(
            train.classify_failure([apt, test], sigs),
            "red",
            "one real failure makes it red",
        )
        self.assertEqual(
            train.classify_failure([], sigs),
            "red",
            "no failed job found: unknown is red",
        )
        self.assertEqual(
            train.classify_failure(["exit code 124 after pytest"], sigs), "red"
        )
        self.assertEqual(
            train.classify_failure([rate], []),
            "red",
            "without the file nothing is infra",
        )

    # A real job log: the step header echoes the script (here one that names
    # the rate-limit signature), then the step's output follows.
    ECHO = (
        "2026-11-26T16:55:22.4700000Z ##[group]Run set -eu\n"
        '2026-11-26T16:55:22.4769612Z \x1b[36;1m    red "Error response from daemon: toomanyrequests: rate limit"\x1b[0m\n'
        "2026-11-26T16:55:22.4800000Z shell: /usr/bin/bash -e {0}\n"
        "2026-11-26T16:55:22.4843742Z ##[endgroup]\n"
    )

    def logs_of(self, text):
        """failed_job_logs over one failed suite job whose log is `text`."""

        class OneJob(train.GitHub):
            def call(self, method, path, body=None, ok=(200, 201, 204)):
                return {
                    "jobs": [
                        {"id": 1, "name": "Backend suite", "conclusion": "failure"},
                        {
                            "id": 2,
                            "name": "Backend Tests Pass",
                            "conclusion": "failure",
                        },
                    ]
                }

            def request(self, method, path, body=None, raw=False):
                return 200, text

        return OneJob("t", "o/r").failed_job_logs([{"id": 9}], REQUIRED)

    def test_echoed_script_is_not_infra(self):
        sigs = train.parse_signatures(self.SIGNATURES)
        log = self.ECHO + (
            "2026-11-26T16:58:42.5093011Z fullfail/ present: the full suite is red\n"
            "2026-11-26T16:58:42.5108015Z ##[error]Process completed with exit code 1.\n"
        )
        self.assertEqual(
            train.classify_failure(self.logs_of(log), sigs),
            "red",
            "a signature in the echoed step script is source, not output",
        )

    def test_infra_output_after_an_echo_is_infra(self):
        sigs = train.parse_signatures(self.SIGNATURES)
        log = self.ECHO + (
            "2026-11-26T16:58:42.5093011Z Error response from daemon: toomanyrequests: rate limit\n"
            "2026-11-26T16:58:42.5108015Z ##[error]Process completed with exit code 1.\n"
        )
        self.assertEqual(train.classify_failure(self.logs_of(log), sigs), "infra")

    def test_infra_inside_another_group_is_kept(self):
        sigs = train.parse_signatures(self.SIGNATURES)
        log = (
            "2026-11-26T16:55:20.1000000Z ##[group]Fetching the repository\n"
            "2026-11-26T16:55:50.1000000Z Error: net/http: TLS handshake timeout\n"
            "2026-11-26T16:55:50.2000000Z ##[endgroup]\n"
            "2026-11-26T16:55:50.3000000Z ##[error]The process '/usr/bin/git' failed with exit code 128\n"
        )
        self.assertEqual(
            train.classify_failure(self.logs_of(log), sigs),
            "infra",
            "only the echoed Run header is dropped; a tool's own group is output",
        )

    def test_signature_lines(self):
        sigs = {name: rx for name, _, rx in train.parse_signatures(self.SIGNATURES)}
        spanning = "unexpected status from GET\nsomething else 429 x"
        self.assertIsNone(
            sigs["registry rate limit"].search(spanning),
            "grep semantics: .* stays within one line",
        )
        with self.assertRaises(ValueError):
            train.parse_signatures(
                json.dumps(
                    [{"name": "x", "class": "transient", "regex": "[[:blank:]]"}]
                )
            )
        self.assertEqual(train.parse_signatures(None), [])

    def test_removal_kind(self):
        # The reasons the dev queue writes (read 27 Nov 2026).
        self.assertEqual(train.removal_kind("merge_conflict"), "conflict")
        self.assertEqual(train.removal_kind("manual"), "manual")
        self.assertEqual(train.removal_kind("failed_checks"), "red")
        # Unknown is never red: a person decides and no member is marked red.
        for reason in (None, "", "CI_FAILURE", "something_new"):
            with self.subTest(reason=reason):
                self.assertEqual(train.removal_kind(reason), "manual")


class Plan(unittest.TestCase):
    MEMBERS = ((1, sha(1)), (2, sha(2)))

    def test_dark_tick_batches_eligible(self):
        prs = [
            pr_node(n, author=a)
            for n, a in [(1, "x"), (2, "x"), (3, "y"), (4, "needs")]
        ]
        prs[3]["labels"]["nodes"].append({"name": "needs-human"})
        out = train.plan(data(prs, queue=[50]), REQUIRED, cfg())
        self.assertEqual(out["eligible"], [1, 3, 2])
        self.assertEqual((out["train_slots"], out["batches"]), (4, [[1, 3, 2]]))
        self.assertIn("needs-human", out["excluded"][4])

    def test_a_member_whose_checks_run_again_waits_in_its_rollup(self):
        def member(*states):
            node = pr_node(1)
            node["_check_runs"] = [
                run(r["context"], conclusion, status)
                for r, (status, conclusion) in zip(REQUIRED, states)
            ]
            return node

        done, running = ("COMPLETED", "SUCCESS"), ("IN_PROGRESS", None)
        failed = ("COMPLETED", "FAILURE")
        for states, action in (
            ((done, running, running), "enqueue"),
            ((done, done, running), "enqueue"),
            ((done, failed, running), "rebuild"),
            ((done, done), "rebuild"),  # Python Lint Pass missing: no run started
        ):
            with self.subTest(states=states):
                result = train.plan(
                    data([member(*states), pr_node(2)], [rollup_node(70, self.MEMBERS)]), REQUIRED, cfg()
                )
                self.assertEqual(result["rollup_actions"][0]["action"], action)

    def test_open_rollup_reserves_its_members_and_a_building_one_uses_a_slot(self):
        prs = [pr_node(n) for n in (1, 2, 3)]
        out = train.plan(
            data(prs, [rollup_node(70, self.MEMBERS, in_queue=True)], queue=[70]),
            REQUIRED,
            cfg(),
        )
        self.assertEqual(out["rollup_actions"], [{"action": "wait", "rollup": 70}])
        self.assertEqual(out["excluded"], {1: "in rollup #70", 2: "in rollup #70"})
        self.assertEqual((out["train_slots"], out["batches"]), (4, [[3]]), "in the queue: no slot")
        out = train.plan(
            data(prs, [without_person(rollup_node(70, self.MEMBERS))]), REQUIRED, cfg()
        )
        self.assertEqual((out["train_slots"], out["batches"]), (3, [[3]]))

    def test_stale_member_rebuilds_and_frees_the_rest(self):
        moved = without_person(pr_node(1, head=sha(111)))
        moved["reviews"]["nodes"][0]["commit"]["oid"] = sha(
            1
        )  # dismissed: approval was on the old head
        prs = [moved, pr_node(2)]
        out = train.plan(
            data(prs, [rollup_node(70, self.MEMBERS, in_queue=True)], queue=[70]),
            REQUIRED,
            cfg(),
        )
        self.assertEqual(
            out["rollup_actions"], [{"action": "rebuild", "drop": [1], "rollup": 70}]
        )
        self.assertEqual(
            out["eligible"], [2], "#1's new head has no approval; #2 re-batches at once"
        )

    def test_member_gone_or_high_is_stale(self):
        out = train.plan(
            data([pr_node(2)], [rollup_node(70, self.MEMBERS)]), REQUIRED, cfg()
        )
        self.assertEqual(out["rollup_actions"][0]["drop"], [1])
        high = pr_node(1, labels=("needs-human",))
        out = train.plan(
            data([high, pr_node(2)], [rollup_node(70, self.MEMBERS)]), REQUIRED, cfg()
        )
        self.assertEqual(out["rollup_actions"][0]["drop"], [1])

    def test_a_member_whose_approval_was_withdrawn_is_stale(self):
        dismissed = pr_node(1)
        dismissed["reviews"]["nodes"][0]["state"] = "DISMISSED"
        dismissed["reviewDecision"] = "REVIEW_REQUIRED"
        changes = pr_node(1, reviewDecision="CHANGES_REQUESTED")
        for name, node in (("dismissed", dismissed), ("changes requested", changes)):
            with self.subTest(name):
                out = train.plan(
                    data([node, pr_node(2)], [rollup_node(70, self.MEMBERS)]),
                    REQUIRED,
                    cfg(),
                )
                self.assertEqual(
                    out["rollup_actions"][0],
                    {"action": "rebuild", "drop": [1], "rollup": 70},
                )

    def test_pushed_rollup_is_never_reapproved(self):
        moved = rollup_node(70, self.MEMBERS)
        moved["headRefOid"] = sha(7777)
        moved["reviews"]["nodes"][0]["commit"]["oid"] = sha(7777)
        out = train.plan(data([pr_node(1), pr_node(2)], [moved]), REQUIRED, cfg())
        self.assertEqual(out["rollup_actions"][0]["action"], "rebuild")
        foreign = rollup_node(70, self.MEMBERS)
        foreign["_chain"] = None  # a commit that is not a member merge
        out = train.plan(data([pr_node(1), pr_node(2)], [foreign]), REQUIRED, cfg())
        self.assertEqual(out["rollup_actions"][0]["action"], "rebuild")
        self.assertEqual(out["batches"], [[1, 2]])

    def test_red_own_checks_retry_once_then_split_without_the_queue(self):
        red = green()[:2] + [run("Python Lint Pass", "FAILURE")]
        first = train.plan(
            data([pr_node(1), pr_node(2)], [rollup_node(70, self.MEMBERS, checks=red)]),
            REQUIRED,
            cfg(),
            {70: "red"},
        )
        self.assertEqual(
            first["rollup_actions"][0],
            {"action": "retry", "failure": "red", "signal": "checks", "rollup": 70},
        )
        # Only a red that finished after the re-run splits.
        retried = "2026-11-26T10:00:00Z"
        rerun_red = red[:2] + [
            dict(red[2], completedAt="2026-11-26T09:58:00Z"),
            dict(run("Python Lint Pass", "FAILURE", started="2026-11-26T10:20:00Z"),
                 completedAt="2026-11-26T10:31:00Z"),
        ]
        node = rollup_node(70, self.MEMBERS, checks=rerun_red, retries=1, retried_at=retried)
        out = train.plan(
            data([pr_node(1), pr_node(2)], [node], now=train.iso_seconds("2026-11-26T10:32:00Z")),
            REQUIRED, cfg(), {70: "red"},
        )
        self.assertEqual(
            out["rollup_actions"][0],
            {"action": "split", "halves": [[1], [2]], "signal": "checks", "rollup": 70},
        )
        self.assertEqual(out["train_slots"], 2, "two halves take two of the four slots")

    def test_a_rerun_in_progress_waits_for_its_own_result(self):
        # 90 s after the re-run, GitHub has not created the required
        # aggregate check again: its newest run is still the old failure.
        retried = "2026-11-26T10:00:00Z"
        old_red = green()[:2] + [dict(run("Python Lint Pass", "FAILURE"), completedAt="2026-11-26T09:58:00Z")]
        prs = [pr_node(1), pr_node(2)]

        def act(checks, at, **over):
            node = rollup_node(70, self.MEMBERS, checks=checks, retries=1, retried_at=retried, **over)
            result = train.plan(data(prs, [node], now=train.iso_seconds(at)), REQUIRED, cfg(), {70: "red"})
            return result["rollup_actions"][0]

        waiting = act(old_red, "2026-11-26T10:01:30Z")
        self.assertEqual(waiting["action"], "wait")
        self.assertEqual(waiting["why"], "the rollup's required checks are running")
        # The re-run's aggregate exists and runs.
        running = old_red + [run("Python Lint Pass", status="IN_PROGRESS", started="2026-11-26T10:29:00Z")]
        self.assertEqual(act(running, "2026-11-26T10:29:30Z")["action"], "wait")
        # It passes: the rollup goes on, recorded as a pass on retry.
        passed = old_red + [dict(run("Python Lint Pass", started="2026-11-26T10:29:00Z"),
                                 completedAt="2026-11-26T10:31:00Z")]
        self.assertEqual(act(passed, "2026-11-26T10:32:00Z")["action"], "enqueue")
        # The re-run never reported (nothing re-ran): the old red counts.
        late = act(old_red, "2026-11-26T13:00:01Z")
        self.assertEqual((late["action"], late["signal"]), ("split", "checks"))
        # Before any re-run, a red waits while another required check runs,
        # so one re-run covers every failed job.
        partial = [run("Backend Tests Pass", status="IN_PROGRESS")] + old_red[1:]
        first = train.plan(data(prs, [rollup_node(70, self.MEMBERS, checks=partial)]), REQUIRED, cfg(), {70: "red"})
        self.assertEqual(first["rollup_actions"][0]["action"], "wait")
        missing = old_red[1:]
        first = train.plan(data(prs, [rollup_node(70, self.MEMBERS, checks=missing)]), REQUIRED, cfg(), {70: "red"})
        self.assertEqual(first["rollup_actions"][0]["action"], "wait")

    def test_queue_removal_retries_once_and_is_seen_once(self):
        prs = [pr_node(1), pr_node(2)]
        first = train.plan(
            data(prs, [rollup_node(70, self.MEMBERS, removals=1)]),
            REQUIRED,
            cfg(),
            {70: "infra"},
        )
        self.assertEqual(
            first["rollup_actions"][0],
            {"action": "requeue", "signal": "queue", "rollup": 70},
        )
        self.assertEqual(first["excluded"], {1: "in rollup #70", 2: "in rollup #70"})
        seen = train.plan(
            data(
                prs,
                [
                    rollup_node(
                        70, self.MEMBERS, requeues=1, removals=1, removals_seen=1
                    )
                ],
            ),
            REQUIRED,
            cfg(),
        )
        self.assertEqual(
            seen["rollup_actions"][0]["action"],
            "enqueue",
            "an already-handled removal is not red again",
        )
        again = train.plan(
            data(
                prs,
                [
                    rollup_node(
                        70, self.MEMBERS, requeues=1, removals=2, removals_seen=1
                    )
                ],
            ),
            REQUIRED,
            cfg(),
            {70: "red"},
        )
        self.assertEqual(again["rollup_actions"][0]["action"], "split")
        infra = train.plan(
            data(prs, [rollup_node(70, self.MEMBERS, requeues=1, removals=2, removals_seen=1)]),
            REQUIRED,
            cfg(),
            {70: "infra"},
        )
        self.assertEqual(infra["rollup_actions"][0]["action"], "requeue", "an infra queue red is enqueued again")

    def test_execute_requeue_counts_it_and_reruns_nothing(self):
        out = train.plan(
            data([pr_node(1), pr_node(2)], [rollup_node(70, self.MEMBERS, removals=1)]),
            REQUIRED,
            cfg(),
        )
        app, actions = FakeGitHub({}), FakeGitHub({})
        train.execute(out, train.Live("o/r", app, actions, cfg()), {70: [{"id": 5}]})
        manifest = train.parse_manifest(next(c[2]["body"] for c in app.calls if c[0] == "PATCH"))
        self.assertEqual((manifest["requeues"], manifest["removals_seen"]), (1, 1))
        self.assertEqual(actions.calls, [], "a queue red needs no re-run")

    def test_base_red_pauses_new_rollups_and_closes_red_ones(self):
        one = rollup_node(
            80,
            [(1, sha(1)), (2, sha(2))],
            checks=[run("Backend Tests Pass", "FAILURE")] + green()[1:],
        )
        solo = rollup_node(
            81,
            [(3, sha(3))],
            checks=[run("Backend Tests Pass", "FAILURE")] + green()[1:],
        )
        busy = rollup_node(82, [(4, sha(4))], checks=[run("Backend Tests Pass", status="IN_PROGRESS")] + green()[1:])
        members = [pr_node(n) for n in (1, 2, 3, 4, 5)]
        result = train.plan(
            data(members, [one, solo, busy], base_red=[900]),
            REQUIRED,
            cfg(),
            {80: "red", 81: "red"},
        )
        acts = {a["rollup"]: a["action"] for a in result["rollup_actions"]}
        self.assertEqual(acts, {80: "close-red", 81: "close-red", 82: "wait"})
        self.assertEqual(result["batches"], [], "no new rollups while paused")
        self.assertEqual(
            result["eligible"], [1, 2, 3, 5], "closed members stay eligible"
        )
        self.assertEqual(result["paused_by"], [900])
        resumed = train.plan(data(members, [], base_red=[]), REQUIRED, cfg())
        self.assertEqual(resumed["batches"], [[1, 2, 3, 4, 5]])

    def test_execute_close_red_neither_splits_nor_evicts(self):
        app, actions = FakeGitHub({}), FakeGitHub({})
        live = train.Live("o/r", app, actions, cfg())
        red = rollup_node(
            81,
            [(3, sha(3))],
            checks=[run("Backend Tests Pass", "FAILURE")] + green()[1:],
        )
        result = train.plan(
            data([pr_node(3)], [red], base_red=[900]), REQUIRED, cfg(), {81: "red"}
        )
        train.execute(result, live, {})
        writes = [(c[0], c[1]) for c in app.calls + actions.calls]
        self.assertIn(("PATCH", "repos/o/r/pulls/81"), writes)
        self.assertFalse(
            any("/merges" in w[1] or "/labels" in w[1] for w in writes), writes
        )
        comment = next(
            c[2]["body"] for c in app.calls if c[1].endswith("/issues/81/comments")
        )
        self.assertIn("#900", comment)

    def test_conflict_and_manual_removals(self):
        prs = [pr_node(1)]
        conflict = train.plan(
            data(
                prs,
                [rollup_node(70, [(1, sha(1))], removals=1, reason="MERGE_CONFLICT")],
            ),
            REQUIRED,
            cfg(),
        )
        self.assertEqual(conflict["rollup_actions"][0]["action"], "rebuild")
        self.assertEqual(conflict["batches"], [[1]])
        manual = train.plan(
            data(prs, [rollup_node(70, [(1, sha(1))], removals=1, reason="MANUAL")]),
            REQUIRED,
            cfg(),
        )
        self.assertEqual(manual["rollup_actions"][0]["action"], "release")

    def test_evicted_member_does_not_rebatch_in_the_same_tick(self):
        out = train.plan(
            data([pr_node(1)], [rollup_node(70, [(1, sha(1))], removals=1, requeues=1)]),
            REQUIRED,
            cfg(),
            {70: "red"},
        )
        self.assertEqual(out["rollup_actions"][0]["action"], "evict")
        self.assertEqual(out["excluded"], {1: "red alone on this head"})
        self.assertEqual(out["batches"], [])

    def test_red_label_cleared_on_new_head(self):
        node = pr_node(1, labels=(train.RED_LABEL,))
        node["comments"] = {
            "nodes": [
                {
                    "author": {"__typename": "Bot", "login": "github-actions"},
                    "body": f"<!-- devflow-train:red pr=1 sha={sha(5)} -->",
                }
            ]
        }
        out = train.plan(data([node]), REQUIRED, cfg())
        self.assertEqual(
            out["label_changes"],
            [{"pr": 1, "remove": train.RED_LABEL, "why": "new head since red"}],
        )
        self.assertEqual(out["batches"], [[1]])

    def test_foreign_rollup_is_ignored(self):
        fake = rollup_node(70, [(1, sha(1))], author="someone")
        out = train.plan(data([pr_node(1)], [fake]), REQUIRED, cfg())
        self.assertEqual((out["rollup_actions"], out["batches"]), ([], [[1]]))
        # A person who renamed to the App's plain login is not the App.
        renamed = rollup_node(70, [(1, sha(1))])
        renamed["author"]["__typename"] = "User"
        self.assertIsNone(train.rollup_view(renamed, cfg(), REQUIRED))
        self.assertIn("author { __typename login }", train.PR_FIELDS)

    def test_tree_parity(self):
        self.assertTrue(
            train.tree_parity({"tree": {"sha": "t"}}, {"tree": {"sha": "t"}})
        )
        self.assertFalse(
            train.tree_parity({"tree": {"sha": "t"}}, {"tree": {"sha": "u"}})
        )
        self.assertFalse(train.tree_parity({}, {}))


class FakeGitHub:
    """Records calls; answers from a routing table of (method, path prefix) -> (status, body)."""

    def __init__(self, routes, token="t"):
        self.routes, self.calls, self.token = routes, [], token

    def request(self, method, path, body=None, raw=False):
        self.calls.append((method, path, body))
        for (m, prefix), answer in self.routes.items():
            if m == method and path.startswith(prefix):
                return answer(body) if callable(answer) else answer
        return (204, None) if method == "DELETE" else (200, {})

    def call(self, method, path, body=None, ok=(200, 201, 204)):
        status, out = self.request(method, path, body)
        if status not in ok:
            raise RuntimeError(f"{method} {path}: {status}")
        return out

    def graphql(self, query, **variables):
        self.calls.append(
            ("GRAPHQL", re.search(r"\{\s*(\w+)", query).group(1), variables)
        )
        return {}

    def forget(self, sha):
        self.calls.append(("FORGET", sha, None))


class QueueWipe(unittest.TestCase):
    """TH-13800 (7 and 8 Dec 2026): pausing the queue ruleset empties the
    queue with no removal event. A rollup the train had enqueued is enqueued
    again; a person's dequeue (a removal event) still releases it."""

    def node(self, events, in_queue=False, approved=True):
        node = rollup_node(70, [(1, sha(1)), (2, sha(2))], in_queue=in_queue)
        node["timelineItems"] = {"nodes": events}
        return node if approved else without_person(node)

    ADDED = {"__typename": "AddedToMergeQueueEvent"}

    def act(self, node):
        return train.plan(data([pr_node(1), pr_node(2)], [node]), REQUIRED, cfg())["rollup_actions"][0]

    def test_a_wiped_rollup_is_enqueued_again_and_says_why(self):
        act = self.act(self.node([self.ADDED]))
        self.assertEqual(
            act, {"action": "enqueue", "rollup": 70, "why": "missing from the queue with no removal event: re-enqueued"}
        )
        result = train.plan(data([pr_node(1), pr_node(2)], [self.node([self.ADDED])]), REQUIRED, cfg())
        app = FakeGitHub({})
        with mock.patch("sys.stdout") as out:
            train.execute(result, train.Live("o/r", app, FakeGitHub({}), cfg()), {})
        self.assertIn(("GRAPHQL", "enqueuePullRequest", {"id": "PR_70", "head": sha(70)}), app.calls)
        printed = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("rollup #70: missing from the queue with no removal event: re-enqueued", printed)

    def test_a_wiped_rollup_that_lost_its_approval_waits_and_says_so(self):
        act = self.act(self.node([self.ADDED], approved=False))
        self.assertEqual(act["action"], "wait")
        self.assertEqual(
            act["why"], "missing from the queue with no removal event: waits for an approval of the rollup head"
        )

    def test_in_the_queue_or_never_enqueued_is_not_missing(self):
        self.assertEqual(self.act(self.node([self.ADDED], in_queue=True)), {"action": "wait", "rollup": 70})
        self.assertEqual(self.act(self.node([])), {"action": "enqueue", "rollup": 70})

    def test_a_persons_dequeue_still_releases_with_train_hold(self):
        person = {"__typename": "RemovedFromMergeQueueEvent", "reason": "manual",
                  "actor": {"__typename": "User", "login": "maria"}}
        node = self.node([self.ADDED, person])
        self.assertEqual(self.act(node)["action"], "release")
        # Enqueued again by the train after an earlier dequeue it rebuilt
        # from, then wiped: the newest event decides.
        node = self.node([self.ADDED, person, self.ADDED])
        node["body"] = train.render_manifest({**train.parse_manifest(node["body"]), "removals_seen": 1})
        self.assertEqual(self.act(node)["why"], "missing from the queue with no removal event: re-enqueued")



class StaleQueueRuns(unittest.TestCase):
    """TH-13800 (8 Dec 2026): a wiped queue's merge_group runs kept running
    ahead of live groups. A run whose head is no queue entry's group commit
    is cancelled; a branch that still exists proves nothing."""

    NOW = 1_800_000_000

    def made(self, minutes_ago):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.NOW - minutes_ago * 60))

    def runs(self):
        def r(i, head, minutes_ago, status="in_progress", event="merge_group"):
            return {"id": i, "head_sha": head, "created_at": self.made(minutes_ago), "status": status,
                    "event": event, "head_branch": f"gh-readonly-queue/dev/pr-{i}-x"}
        return [
            r(1, "live", 60),
            r(2, "gone", 60),
            r(3, "gone", 2),  # too young: a group built after the read
            r(4, "gone", 90, status="completed"),
            r(5, "gone", 120, status="queued"),
            r(6, "gone", 60, event="push"),
            {**r(7, "gone", 60), "head_branch": "gh-readonly-queue/main/pr-7-x"},  # another queue
        ]

    def test_only_old_unfinished_runs_of_no_current_group_and_oldest_first(self):
        stale = train.stale_queue_runs(self.runs(), {"live"}, self.NOW)
        self.assertEqual([r["id"] for r in stale], [5, 2])
        self.assertEqual([r["id"] for r in train.stale_queue_runs(self.runs(), {"live"}, self.NOW, limit=1)], [5])
        self.assertEqual(train.stale_queue_runs(self.runs(), {"live", "gone"}, self.NOW), [])

    class Actions(FakeGitHub):
        def __init__(self, pages, routes):
            super().__init__(routes)
            self.pages = list(pages)

        def graphql(self, query, **variables):
            self.calls.append(("GRAPHQL", "mergeQueue", variables))
            page = self.pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return page

    @staticmethod
    def page(oids, more=False):
        return {"repository": {"mergeQueue": {"entries": {
            "pageInfo": {"hasNextPage": more, "endCursor": "c" if more else None},
            "nodes": [{"headCommit": {"oid": o} if o else None} for o in oids]}}}}

    def live(self, pages):
        runs = self.runs()
        queued = {"workflow_runs": [r for r in runs if r["status"] == "queued"]}
        running = {"workflow_runs": [r for r in runs if r["status"] != "queued"]}
        actions = self.Actions(pages, {
            ("GET", "repos/o/r/actions/runs?event=merge_group&status=queued"): (200, queued),
            ("GET", "repos/o/r/actions/runs?event=merge_group&status=in_progress"): (200, running),
            ("GET", "repos/o/r/actions/runs?event=merge_group&status=in_progress&created"): (200, running),
            ("POST", "repos/o/r/actions/runs/"): (202, None),
        })
        return train.Live("o/r", FakeGitHub({}), actions, cfg()), actions

    def test_it_reads_the_queue_now_every_page_and_cancels_the_stale(self):
        live, actions = self.live([self.page(["x"], more=True), self.page(["live", None])])
        with mock.patch("sys.stdout"):
            self.assertEqual(live.cancel_stale_queue_runs(self.NOW), 2)
        self.assertEqual([c[2]["after"] for c in actions.calls if c[0] == "GRAPHQL"], [None, "c"])
        cancels = [c[1] for c in actions.calls if c[0] == "POST"]
        self.assertEqual(cancels, ["repos/o/r/actions/runs/5/cancel", "repos/o/r/actions/runs/2/cancel"])
        cutoff = self.made(train.STALE_RUN_MINUTES)
        listed = [c[1] for c in actions.calls if c[0] == "GET"]
        self.assertEqual(listed, [
            f"repos/o/r/actions/runs?event=merge_group&status={s}&created=%3C{cutoff}&per_page=100&page=1"
            for s in ("queued", "in_progress")
        ])

    def test_live_runs_filling_a_page_do_not_hide_the_stale_ones(self):
        live_page = {"workflow_runs": [
            {"id": 100 + i, "head_sha": "live", "created_at": self.made(30), "status": "in_progress",
             "event": "merge_group", "head_branch": "gh-readonly-queue/dev/pr-1-x"} for i in range(100)]}
        stale_page = {"workflow_runs": [
            {"id": 9, "head_sha": "gone", "created_at": self.made(60), "status": "in_progress",
             "event": "merge_group", "head_branch": "gh-readonly-queue/dev/pr-9-x"}]}

        def listing(body=None, pages={"n": 0}):
            pages["n"] += 1
            return (200, live_page if pages["n"] == 1 else stale_page)

        actions = self.Actions([self.page(["live"])], {
            ("GET", "repos/o/r/actions/runs?event=merge_group&status=queued"): (200, {"workflow_runs": []}),
            ("GET", "repos/o/r/actions/runs?event=merge_group&status=in_progress"): listing,
            ("POST", "repos/o/r/actions/runs/"): (202, None),
        })
        live = train.Live("o/r", FakeGitHub({}), actions, cfg())
        with mock.patch("sys.stdout"):
            self.assertEqual(live.cancel_stale_queue_runs(self.NOW), 1)
        self.assertEqual([c[1] for c in actions.calls if c[0] == "POST"], ["repos/o/r/actions/runs/9/cancel"])
        self.assertTrue(any(c[1].endswith("&page=2") for c in actions.calls if c[0] == "GET"))

    def test_an_unread_or_partial_queue_cancels_nothing(self):
        cases = {
            "no queue": [{"repository": {"mergeQueue": None}}],
            "forbidden entries": [{"repository": {"mergeQueue": {"entries": None}}}],
            "error": [RuntimeError("GraphQL errors: FORBIDDEN")],
            "too many pages": [self.page(["x"], more=True)] * train.QUEUE_OID_PAGES,
        }
        for name, pages in cases.items():
            with self.subTest(name), mock.patch("sys.stdout"):
                live, actions = self.live(pages)
                self.assertEqual(live.cancel_stale_queue_runs(self.NOW), 0)
                self.assertFalse([c for c in actions.calls if c[0] in ("GET", "POST")], "no listing, no cancel")

    def test_an_empty_queue_is_read_and_every_old_run_is_stale(self):
        live, actions = self.live([self.page([])])
        with mock.patch("sys.stdout"):
            self.assertEqual(live.cancel_stale_queue_runs(self.NOW), 3)

    def test_a_failed_listing_or_cancel_only_warns(self):
        live, actions = self.live([self.page(["live"])])
        actions.routes[("GET", "repos/o/r/actions/runs?event=merge_group&status=queued")] = (500, "down")
        with mock.patch("sys.stdout"):
            self.assertEqual(live.cancel_stale_queue_runs(self.NOW), 0)
        live, actions = self.live([self.page(["live"])])
        actions.routes[("POST", "repos/o/r/actions/runs/")] = (403, "no")
        with mock.patch("sys.stdout"):
            self.assertEqual(live.cancel_stale_queue_runs(self.NOW), 0)

    def test_a_live_tick_runs_it_and_a_dark_tick_does_not(self):
        payload = data([pr_node(1)])
        live = train.Live("o/r", RedReader({}, []), FakeGitHub({}), cfg())
        live.open_rollup = lambda members, parent=None: {}
        with mock.patch.object(train.Live, "cancel_stale_queue_runs", return_value=4) as janitor:
            out = train.tick(RedReader(payload, []), REQUIRED, cfg(), live)
            self.assertEqual((janitor.call_count, out["stale_queue_runs_cancelled"]), (1, 4))
            dark = train.tick(RedReader(payload, []), REQUIRED, cfg(), None)
            self.assertEqual(janitor.call_count, 1)
        self.assertIn("Stale merge_group runs cancelled: not run", train.summary({**dark, "mode": "dark"}))



class CountingApp:
    """The train App for tick(): counts calls like GitHub, logs them like FakeGitHub."""

    def __init__(self, fail=()):
        self.calls, self.log, self.limits, self.token, self.fail = 0, [], {}, "t", fail

    def request(self, method, path, body=None, raw=False):
        self.calls += 1
        self.log.append((method, path, body))
        if any(path.startswith(f) for f in self.fail):
            return 502, "bad gateway"
        return (204, None) if method == "DELETE" else (200, {})

    call = FakeGitHub.call

    def graphql(self, query, **variables):
        self.calls += 1
        self.log.append(("GRAPHQL", re.search(r"\{\s*(\w+)", query).group(1), variables))
        return {}


class UnmergeableInTheQueue(unittest.TestCase):
    """TH-13800 (8 Dec 2026): rollups #7507 and #7529, enqueued by a person,
    sat UNMERGEABLE in the queue (no group commit) with the conflict check on
    and a base-red issue open. The rule rebuilds them whoever enqueued them;
    the loop remembers the first sighting from the time it read the queue."""

    def payload(self):
        node = rollup_node(70, [(1, sha(1)), (2, sha(2))], in_queue=True)
        node["timelineItems"] = {"nodes": [
            {"__typename": "AddedToMergeQueueEvent"},  # the train's, then wiped
            {"__typename": "AddedToMergeQueueEvent"},  # a person's
        ]}
        payload = data([pr_node(1), pr_node(2)], [node], base_red=[7540])
        payload["repository"]["mergeQueue"]["entries"]["nodes"] = [
            {"position": 1, "state": "AWAITING_CHECKS", "headCommit": {"oid": "g9"},
             "pullRequest": {"number": 9, "headRefOid": sha(9), "files": {"nodes": []}}},
            {"position": 6, "state": "UNMERGEABLE", "headCommit": None,
             "pullRequest": {"number": 70, "headRefOid": sha(70), "files": {"nodes": []}}},
        ]
        return payload

    def test_a_person_enqueued_unmergeable_rollup_is_rebuilt_on_the_second_sighting(self):
        app = CountingApp()
        live = train.Live("o/r", app, FakeGitHub({}), cfg(conflict_check="on"))
        clock = [1_800_000_000.0]
        with mock.patch.object(train.time, "time", lambda: clock[0]), mock.patch("sys.stdout"):
            first = train.tick(RedReader(self.payload(), []), REQUIRED, cfg(conflict_check="on"), live)
            self.assertEqual(first["rollup_actions"], [{"action": "wait", "rollup": 70}])
            self.assertEqual(live.unmergeable, {70: clock[0]}, "the time the tick read the queue")
            clock[0] += train.UNMERGEABLE_SECONDS
            second = train.tick(RedReader(self.payload(), []), REQUIRED, cfg(conflict_check="on"), live)
        self.assertEqual(second["rollup_actions"], [
            {"action": "rebuild", "drop": [], "why": "unmergeable in the merge queue for 3 min", "rollup": 70}
        ])
        self.assertIn(("GRAPHQL", "dequeuePullRequest", {"id": "PR_70"}), app.log)
        self.assertIn(("PATCH", "repos/o/r/pulls/70", {"state": "closed"}), app.log)

    def test_the_clock_starts_when_the_queue_was_read_not_after_the_reads(self):
        live = train.Live("o/r", CountingApp(), FakeGitHub({}), cfg(conflict_check="on"))
        clock = [1_800_000_000.0]

        class Slow(RedReader):
            def attach_checks(self, data, required, cfg):
                clock[0] += 400  # a slow tick: minutes of reads after the queue read

        with mock.patch.object(train.time, "time", lambda: clock[0]), mock.patch("sys.stdout"):
            train.tick(Slow(self.payload(), []), REQUIRED, cfg(conflict_check="on"), live)
        self.assertEqual(live.unmergeable, {70: 1_800_000_000.0})

    def test_unmergeable_with_head_commit_is_not_tracked_or_rebuilt(self):
        payload = self.payload()
        payload["repository"]["mergeQueue"]["entries"]["nodes"][1]["headCommit"] = {"oid": "g70"}
        app = CountingApp()
        live = train.Live("o/r", app, FakeGitHub({}), cfg(conflict_check="on"))
        clock = [1_800_000_000.0]
        with mock.patch.object(train.time, "time", lambda: clock[0]), mock.patch("sys.stdout"):
            first = train.tick(RedReader(payload, []), REQUIRED, cfg(conflict_check="on"), live)
            self.assertEqual(first["rollup_actions"], [{"action": "wait", "rollup": 70}])
            self.assertEqual(live.unmergeable, {})
            clock[0] += train.UNMERGEABLE_SECONDS * 2
            second = train.tick(RedReader(payload, []), REQUIRED, cfg(conflict_check="on"), live)
        self.assertEqual(second["rollup_actions"], [{"action": "wait", "rollup": 70}])
        self.assertEqual(live.unmergeable, {})
        self.assertEqual(app.log, [])

    def test_head_commit_dropping_to_none_starts_timer_on_none_sighting(self):
        with_commit = self.payload()
        with_commit["repository"]["mergeQueue"]["entries"]["nodes"][1]["headCommit"] = {"oid": "g70"}
        without_commit = self.payload()
        app = CountingApp()
        live = train.Live("o/r", app, FakeGitHub({}), cfg(conflict_check="on"))
        clock = [1_800_000_000.0]
        with mock.patch.object(train.time, "time", lambda: clock[0]), mock.patch("sys.stdout"):
            t0 = train.tick(RedReader(with_commit, []), REQUIRED, cfg(conflict_check="on"), live)
            self.assertEqual(t0["rollup_actions"], [{"action": "wait", "rollup": 70}])
            self.assertEqual(live.unmergeable, {})
            clock[0] += train.UNMERGEABLE_SECONDS * 2
            t1_at = clock[0]
            t1 = train.tick(RedReader(without_commit, []), REQUIRED, cfg(conflict_check="on"), live)
            self.assertEqual(t1["rollup_actions"], [{"action": "wait", "rollup": 70}])
            self.assertEqual(live.unmergeable, {70: t1_at})
            clock[0] += train.UNMERGEABLE_SECONDS - 1
            t2 = train.tick(RedReader(without_commit, []), REQUIRED, cfg(conflict_check="on"), live)
            self.assertEqual(t2["rollup_actions"], [{"action": "wait", "rollup": 70}])
            clock[0] += 1
            t3 = train.tick(RedReader(without_commit, []), REQUIRED, cfg(conflict_check="on"), live)
        self.assertEqual(t3["rollup_actions"], [
            {"action": "rebuild", "drop": [], "why": "unmergeable in the merge queue for 3 min", "rollup": 70}
        ])
        self.assertIn(("GRAPHQL", "dequeuePullRequest", {"id": "PR_70"}), app.log)
        self.assertIn(("PATCH", "repos/o/r/pulls/70", {"state": "closed"}), app.log)

    def test_a_failed_rollup_write_does_not_stop_the_next_rollup_or_the_batches(self):
        nodes = [rollup_node(70, [(1, sha(1))], in_queue=True), rollup_node(71, [(2, sha(2))], in_queue=True)]
        now = 1_800_000_000
        payload = data([pr_node(1), pr_node(2), pr_node(5)], nodes, now=now)
        payload["unmergeable_since"] = {70: now - 600, 71: now - 600}  # both rebuild
        result = train.plan(payload, REQUIRED, cfg(conflict_check="on"))
        self.assertEqual([a["action"] for a in result["rollup_actions"]], ["rebuild", "rebuild"])
        self.assertEqual(sorted(pr for b in result["batches"] for pr in b), [1, 2, 5])
        app = CountingApp(fail=("repos/o/r/issues/70/comments",))
        live = train.Live("o/r", app, FakeGitHub({}), cfg())
        opened = []
        live.open_rollup = lambda members, parent=None: opened.append([m["number"] for m in members]) or {}
        with mock.patch("sys.stdout"), self.assertRaisesRegex(RuntimeError, r"rollup #70 \(rebuild\)"):
            train.execute(result, live, {})
        self.assertIn(("PATCH", "repos/o/r/pulls/71", {"state": "closed"}), app.log, "the next rollup still acts")
        self.assertNotIn(("PATCH", "repos/o/r/pulls/70", {"state": "closed"}), app.log)
        self.assertEqual(sorted(pr for b in opened for pr in b), [2, 5], "#70's member waits: it is still in #70")



class ConflictCheckSeesEveryEntry(unittest.TestCase):
    """TH-13800: the conflict check simulates every queue entry, whoever
    enqueued it: a person's own pull request, a train rollup a person
    enqueued, and the train's solos."""

    def test_every_queued_entry_is_ahead_of_a_new_batch(self):
        def entry(pos, state, number, group=None):
            return {"position": pos, "state": state, "headCommit": {"oid": group} if group else None,
                    "pullRequest": {"number": number, "headRefOid": sha(number), "files": {"nodes": []}}}

        payload = data([pr_node(1), pr_node(2)], [rollup_node(70, [(10, sha(10))], in_queue=True)])
        payload["repository"]["admitted"]["nodes"].append(pr_node(10, isInMergeQueue=True))
        payload["repository"]["mergeQueue"]["entries"]["nodes"] = [
            entry(1, "AWAITING_CHECKS", 9, "g9"),
            entry(2, "QUEUED", 97),  # a person's pull request, not a candidate
            entry(3, "QUEUED", 70),  # a train rollup a person enqueued
            entry(4, "QUEUED", 98),  # sent alone by the train
        ]
        result = train.plan(payload, REQUIRED, cfg())
        tip, ahead = train.queue_units(payload["repository"], result)
        self.assertEqual(tip[1], "g9")
        self.assertEqual(ahead[:3], [("queued #97", sha(97)), ("queued #70", sha(70)), ("queued #98", sha(98))])


class LiveStatus(unittest.TestCase):
    """TH-13800 (8 Dec 2026): the loop's job log is not readable while it
    runs, so each tick rewrites ONE status record (an issue body)."""

    def live(self, routes=None):
        actions = FakeGitHub(routes or {})
        return train.Live("o/r", FakeGitHub({}), actions, cfg()), actions

    def test_the_body_says_when_what_and_when_next_and_links_no_pull_request(self):
        result = train.plan(data([pr_node(1)], queue=[{"number": 70}]), REQUIRED, cfg())
        text = train.summary({**result, "mode": "live"})
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "77"}):
            body = train.status_body(text, 1_765_190_000, 1_765_190_090)
        head, fenced = body.split("```text\n", 1)
        self.assertIn("Updated 2025-12-08T10:33:20Z (16:03 IST) by https://github.com/o/r/actions/runs/77", head)
        self.assertIn("Next tick due by 2025-12-08T10:34:50Z", head)
        self.assertNotRegex(head, r"#\d", "a number outside the code block links its pull request")
        self.assertTrue(fenced.endswith("\n```\n"))
        self.assertIn("Queue entries (position, pull request, state): [[None, 70, None]]", fenced)
        self.assertIn("free train slots: 4", fenced)
        self.assertIn("- Why: DEVFLOW_TRAIN_MAX_ROLLUPS 4", fenced)

    def test_the_body_keeps_its_code_block_and_its_size(self):
        body = train.status_body("a ```fence``` and more\n" + "x" * 70_000, 0)
        self.assertEqual(body.count("```"), 2)
        self.assertLessEqual(len(body), train.STATUS_LIMIT)
        self.assertIn("cut: an issue body has a size limit", body)

    def test_one_issue_is_found_once_then_one_write_a_tick(self):
        listing = [{"number": 9, "pull_request": {}}, {"number": 41}, {"number": 40}]
        live, actions = self.live({("GET", "repos/o/r/issues?labels="): (200, listing)})
        self.assertTrue(live.publish_status("tick 1"))
        self.assertTrue(live.publish_status("tick 2"))
        self.assertEqual(
            actions.calls,
            [
                ("GET", "repos/o/r/issues?labels=devflow%3Atrain-status&state=all&per_page=20", None),
                ("PATCH", "repos/o/r/issues/40", {"body": "tick 1"}),
                ("PATCH", "repos/o/r/issues/40", {"body": "tick 2"}),
            ],
        )
        self.assertEqual(live.app.calls, [], "GITHUB_TOKEN writes it, not the train App")

    def test_no_issue_files_one_with_its_label(self):
        live, actions = self.live({
            ("GET", "repos/o/r/issues?labels="): (200, []),
            ("POST", "repos/o/r/labels"): (422, {"message": "already_exists"}),
            ("POST", "repos/o/r/issues"): (201, {"number": 55}),
        })
        self.assertTrue(live.publish_status("first"))
        self.assertEqual(live.status_issue, 55)
        filed = [c for c in actions.calls if c[:2] == ("POST", "repos/o/r/issues")]
        self.assertEqual(filed, [("POST", "repos/o/r/issues",
                                  {"title": train.STATUS_TITLE, "labels": [train.STATUS_LABEL], "body": "first"})])

    def test_a_failed_write_only_warns(self):
        live, actions = self.live({("GET", "repos/o/r/issues?labels="): (500, "down")})
        with mock.patch("sys.stdout"):
            self.assertFalse(live.publish_status("x"))
        self.assertIsNone(live.status_issue, "found again on the next tick")
        live, actions = self.live({("PATCH", "repos/o/r/issues/40"): (404, "gone")})
        live.status_issue = 40
        with mock.patch("sys.stdout"):
            self.assertFalse(live.publish_status("x"))
        self.assertIsNone(live.status_issue, "a deleted issue is found or filed again")

    def test_the_live_loop_publishes_at_start_after_each_tick_and_on_a_failure(self):
        clock, bodies, outcomes = [0.0], [], [None, RuntimeError("GitHub 502"), None]

        class Reader(RedReader):
            def __init__(self, token, repo):
                super().__init__(data([pr_node(1)]), [])

            def file_text(self, path):
                return None

            def required_checks(self):
                return REQUIRED

        class Token:
            minted = 1

            def __init__(self, *args):
                pass

            def get(self):
                return "ghs"

            def revoke(self):
                pass

        def tick(*args):
            outcome = outcomes.pop(0) if outcomes else None
            if outcome:
                raise outcome
            return train.plan(data([pr_node(1)]), REQUIRED, cfg())

        def sleep(seconds):
            clock[0] += seconds

        env = {"REPO": "o/r", "GH_TOKEN": "t", "TRAIN_APP_ID": "1", "TRAIN_APP_PRIVATE_KEY": "k"}
        with (
            mock.patch.dict("os.environ", env, clear=True),
            mock.patch.object(train, "GitHub", Reader),
            mock.patch.object(train, "AppToken", Token),
            mock.patch.object(train, "devflow_tick", None),
            mock.patch.object(train, "tick", tick),
            mock.patch.object(train.Live, "publish_status", lambda self, body: bodies.append(body)),
            mock.patch.object(train.time, "monotonic", lambda: clock[0]),
            mock.patch.object(train.time, "sleep", sleep),
            mock.patch("sys.stdout"),
        ):
            rc = train.run_cmd(train.parse_args(["tick", "--mode", "live", "--loop-minutes", "4"]))
        self.assertEqual(rc, 0)
        self.assertIn("The loop started; its first tick is running.", bodies[0])
        self.assertIn("Batch train (live)", bodies[1])
        self.assertIn("Next tick due by", bodies[1])
        self.assertIn("Tick failed (1 in a row, 1 not transient; the loop stops at 3): GitHub 502", bodies[2])
        self.assertIn("Batch train (live)", bodies[3])
        self.assertEqual(len(bodies), 1 + 3, "one write at the start, then one a tick")

    def test_a_dark_run_publishes_nothing(self):
        clock = [0.0]

        class Reader(RedReader):
            def __init__(self, token, repo):
                super().__init__(data([pr_node(1)]), [])

            def file_text(self, path):
                return None

            def required_checks(self):
                return REQUIRED

        with (
            mock.patch.dict("os.environ", {"REPO": "o/r", "GH_TOKEN": "t"}, clear=True),
            mock.patch.object(train, "GitHub", Reader),
            mock.patch.object(train.Live, "publish_status", side_effect=AssertionError("published")),
            mock.patch.object(train.time, "monotonic", lambda: clock[0]),
            mock.patch("sys.stdout"),
        ):
            self.assertEqual(train.run_cmd(train.parse_args(["tick"])), 0)


def backend_runs(*prs, repo="o/r", metrics="success", run="success", attempt=1):
    """Routes for Live.solo's full-run read: one Backend CI run on each pull
    request's head (run id = pull request number). `metrics`: the conclusion
    of its Metrics leg, or None for a run without the Metrics legs."""
    runs = [
        {"id": n, "head_sha": sha(n), "status": "completed", "conclusion": run,
         "run_attempt": attempt, "created_at": "2026-12-08T10:00:00Z"}
        for n in prs
    ]
    routes = {("GET", f"repos/{repo}/actions/workflows/backend-ci.yml/runs"): (200, {"workflow_runs": runs})}
    for n in prs:
        jobs = [{"name": "pytest shard 1", "conclusion": "success"}]
        if metrics:
            jobs.append({"name": "metrics shard 1", "conclusion": metrics})
        routes[("GET", f"repos/{repo}/actions/runs/{n}/attempts/{attempt}/jobs")] = (200, {"jobs": jobs})
        routes[("POST", f"repos/{repo}/actions/runs/{n}/rerun")] = (201, {})
        routes[("GET", f"repos/{repo}/pulls/{n}")] = (200, {"head": {"sha": sha(n)}})
    return routes


class Liveness(unittest.TestCase):
    def test_the_loop_runs_to_its_deadline_busy_or_idle(self):
        keep = train.keep_looping
        self.assertTrue(keep(now=100, deadline=19800, interval=90))
        self.assertTrue(keep(now=19710, deadline=19800, interval=90), "idle is no reason to stop")
        self.assertFalse(keep(now=19750, deadline=19800, interval=90), "deadline")
        self.assertFalse(keep(now=0, deadline=0, interval=90), "loop 0: one tick")

    def test_app_token_is_minted_for_this_repo_and_again_before_it_expires(self):
        clock, signed, made = [1_800_000_000.0], [], []

        class Client:
            def __init__(self, token, repo):
                self.token, self.repo = token, repo
                made.append(self)
                self.calls = []

            def call(self, method, path, body=None):
                self.calls.append((method, path, body))
                if path.endswith("/installation"):
                    return {"id": 42}
                expires = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock[0] + 3600)
                )
                return {"token": f"ghs_{len(made)}", "expires_at": expires}

            def request(self, method, path, body=None):
                self.calls.append((method, path, body))
                return 204, None

        def sign(data, key):
            signed.append((data, key))
            return b"sig"

        minter = train.AppToken(
            "123", "KEY", "o/r", sign=sign, client=Client, now=lambda: clock[0]
        )
        self.assertEqual(minter.get(), "ghs_1")
        jwt = made[0].token
        head, body, _sig = jwt.split(".")
        claims = json.loads(base64.urlsafe_b64decode(body + "=="))
        self.assertEqual(
            claims,
            {"iat": 1_800_000_000 - 60, "exp": 1_800_000_000 + 540, "iss": "123"},
        )
        self.assertEqual(
            json.loads(base64.urlsafe_b64decode(head + "==")),
            {"alg": "RS256", "typ": "JWT"},
        )
        self.assertEqual(signed, [(f"{head}.{body}".encode(), "KEY")])
        self.assertEqual(
            made[0].calls[1],
            ("POST", "app/installations/42/access_tokens", {"repositories": ["r"]}),
        )
        clock[0] += 2999  # 601 s left: keep it
        self.assertEqual(minter.get(), "ghs_1")
        clock[0] += 2  # under 10 min left: mint again
        self.assertEqual(minter.get(), "ghs_2")
        self.assertEqual(minter.minted, 2)
        minter.revoke()
        self.assertEqual(made[-1].token, "ghs_2")
        self.assertEqual(made[-1].calls, [("DELETE", "installation/token", None)])

    def test_a_live_crash_posts_one_slack_line_only_when_the_heartbeat_is_live(self):
        import os
        from unittest import mock

        env = {
            "REPO": "o/r",
            "GH_TOKEN": "t",
            "SLACK_WEBHOOK_URL": "https://hooks.example/x",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_RUN_ID": "77",
        }
        cases = (
            (["tick", "--mode", "live"], {"DEVFLOW_HEARTBEAT": "live"}, 1),
            (["tick", "--mode", "live"], {}, 0),
            (["tick", "--mode", "live"], {"DEVFLOW_HEARTBEAT": "dry"}, 0),
            (["tick"], {"DEVFLOW_HEARTBEAT": "live"}, 0),  # dark mode
        )
        for argv, extra, posts in cases:
            with (
                self.subTest(argv=argv, env=extra),
                mock.patch.dict(os.environ, {**env, **extra}, clear=True),
                mock.patch.object(
                    train, "GitHub", side_effect=ValueError("bad policy file")
                ),
                mock.patch.object(train, "post_slack") as post,
            ):
                with self.assertRaisesRegex(ValueError, "bad policy file"):
                    train.main(argv)
                self.assertEqual(post.call_count, posts)
                if posts:
                    url, text = post.call_args.args
                    self.assertEqual(url, "https://hooks.example/x")
                    self.assertEqual(len(text.splitlines()), 1)
                    self.assertIn("ValueError: bad policy file", text)
                    self.assertIn("https://github.com/o/r/actions/runs/77", text)

        def down(url, text):
            raise OSError("slack is down")

        with (
            mock.patch.dict(
                os.environ, {**env, "DEVFLOW_HEARTBEAT": "live"}, clear=True
            ),
            mock.patch.object(
                train, "GitHub", side_effect=ValueError("bad policy file")
            ),
            mock.patch.object(train, "post_slack", down),
            self.assertRaisesRegex(ValueError, "bad policy file"),
        ):
            train.main(["tick", "--mode", "live"])

    def test_the_live_job_passes_the_heartbeat_and_the_webhook(self):
        text = (SCRIPTS.parent / "workflows" / "devflow-train.yml").read_text()
        live = text.split("\n  live:\n", 1)[1]
        self.assertIn("SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}", live)
        self.assertIn("DEVFLOW_HEARTBEAT: ${{ vars.DEVFLOW_HEARTBEAT }}", live)
        plan = text.split("\n  plan:\n", 1)[1].split("\n  live:\n", 1)[0]
        self.assertNotIn("SLACK_WEBHOOK_URL", plan, "a pull request run gets no secret")

    def test_workflow_loops_past_the_token_hour_from_dev_only(self):
        text = (SCRIPTS.parent / "workflows" / "devflow-train.yml").read_text()
        live = text.split("\n  live:\n", 1)[1].split("\n  approve:\n", 1)[0]
        self.assertNotIn("create-github-app-token", live, "the script mints its own tokens")
        self.assertIn("timeout-minutes: 345", live)
        self.assertIn("DEVFLOW_TRAIN_LOOP_MINUTES || 330", live)
        self.assertIn("environment: devflow-train", live)
        self.assertNotIn("--idle-minutes", live, "the loop is the heartbeat: it never idles out")

    def test_redirected_job_log_http_errors_return_status_and_retry_only_5xx(self):
        def http_error(url, code, msg, body=b"", location=None):
            hdrs = email.message.Message()
            if location:
                hdrs["Location"] = location
            return urllib.error.HTTPError(url, code, msg, hdrs, io.BytesIO(body))

        class RedirectOpener:
            def open(self, req, timeout=60):
                raise http_error(
                    req.full_url,
                    302,
                    "Found",
                    location="https://blob.example/job.log?sig=x",
                )

        # 302 -> 404 (missing Azure log blob): returns empty log without retrying.
        urlopen_404 = mock.Mock(
            side_effect=http_error(
                "https://blob.example/job.log",
                404,
                "The specified blob does not exist.",
                b"BlobNotFound",
            )
        )
        gh_404 = train.GitHub("t", "o/r")
        with (
            mock.patch.object(train.urllib.request, "build_opener", return_value=RedirectOpener()),
            mock.patch.object(train.urllib.request, "urlopen", urlopen_404),
            mock.patch.object(train.time, "sleep") as sleep_404,
        ):
            self.assertEqual(gh_404.job_logs([{"id": 148803335376}]), [""])
        self.assertEqual(urlopen_404.call_count, 1)
        self.assertEqual(sleep_404.call_count, 0)
        self.assertNotIn(148803335376, gh_404.log_cache)

        # 302 -> 503 then 200: transient 5xx on the blob URL still retries cleanly.
        class OkResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b"2026-12-10T00:00:00Z ok log\n"

        urlopen_503 = mock.Mock(
            side_effect=[
                http_error("https://blob.example/job.log", 503, "Service Unavailable", b"busy"),
                OkResp(),
            ]
        )
        gh_503 = train.GitHub("t", "o/r")
        with (
            mock.patch.object(train.urllib.request, "build_opener", return_value=RedirectOpener()),
            mock.patch.object(train.urllib.request, "urlopen", urlopen_503),
            mock.patch.object(train.time, "sleep") as sleep_503,
            mock.patch("builtins.print"),
        ):
            self.assertEqual(
                gh_503.job_logs([{"id": 148803335377}]),
                ["2026-12-10T00:00:00Z ok log"],
            )
        self.assertEqual(urlopen_503.call_count, 2)
        self.assertEqual(sleep_503.call_count, 1)

    def test_transient_error_rejects_4xx_http_errors_and_accepts_5xx(self):
        def http_error(code, msg):
            return urllib.error.HTTPError(
                "https://blob.example/job.log", code, msg, email.message.Message(), io.BytesIO(b"")
            )

        self.assertFalse(train.transient_error(http_error(404, "The specified blob does not exist.")))
        self.assertFalse(train.transient_error(http_error(403, "Forbidden")))
        self.assertTrue(train.transient_error(http_error(502, "Bad Gateway")))
        self.assertTrue(train.transient_error(http_error(503, "Service Unavailable")))
        self.assertTrue(train.transient_error(TimeoutError("timed out")))
        self.assertTrue(train.transient_error(urllib.error.URLError("connection reset")))


class RunnerChoice(unittest.TestCase):
    """DEVFLOW_TRAIN_RUNNER_LABELS may move live, and its own
    DEVFLOW_TRAIN_APPROVE_RUNNER_LABELS may move approve, to a self-hosted
    runner, never for a pull request run and never off dev."""

    LABELS = '["self-hosted","fagi-train"]'
    VARS = {"live": "DEVFLOW_TRAIN_RUNNER_LABELS", "approve": "DEVFLOW_TRAIN_APPROVE_RUNNER_LABELS"}

    @staticmethod
    def jobs():
        try:
            import yaml
        except ImportError:  # the hosted runners ship PyYAML; a bare python skips
            raise unittest.SkipTest("PyYAML is not installed") from None
        return yaml.safe_load((SCRIPTS.parent / "workflows" / "devflow-train.yml").read_text())["jobs"]

    @staticmethod
    def runner(expr, event, ref, **variables):
        # GitHub's && and || return an operand, like Python's and/or; an unset
        # variable reads as an empty string.
        inner = re.fullmatch(r"\$\{\{ fromJSON\((.*)\) \}\}", expr)[1]
        py = inner.replace("&&", " and ").replace("||", " or ")
        ctx = {
            "github": mock.Mock(event_name=event, ref=ref),
            "vars": mock.Mock(**{name: variables.get(name, "") for name in RunnerChoice.VARS.values()}),
        }
        return json.loads(eval(py, {}, ctx))

    def test_plan_stays_on_the_hosted_runner(self):
        self.assertEqual(self.jobs()["plan"]["runs-on"], "ubuntu-latest")

    def test_live_and_approve_share_the_guard_with_a_variable_each(self):
        jobs = self.jobs()
        for job, variable in self.VARS.items():
            expr = jobs[job]["runs-on"]
            self.assertEqual(
                expr.replace(variable, "X"), jobs["live"]["runs-on"].replace(self.VARS["live"], "X"), job
            )
            for part in ("github.event_name != 'pull_request'", "github.event_name != 'pull_request_target'",
                         "github.ref == 'refs/heads/dev'", f"vars.{variable} ||"):
                self.assertIn(part, expr)
            self.assertTrue(expr.endswith("""|| '"ubuntu-latest"') }}"""), "an unset variable falls back")

    def test_approve_never_waits_for_the_loops_runner(self):
        # 8 Dec 2026: on the loop's labels with one runner, the approve job
        # sat queued behind the 345-minute loop and no rollup was approved.
        expr = self.jobs()["approve"]["runs-on"]
        loop_only = {"DEVFLOW_TRAIN_RUNNER_LABELS": self.LABELS}
        self.assertEqual(self.runner(expr, "workflow_dispatch", "refs/heads/dev", **loop_only), "ubuntu-latest")
        own = {"DEVFLOW_TRAIN_APPROVE_RUNNER_LABELS": '["self-hosted","fagi-approve"]'}
        self.assertEqual(
            self.runner(expr, "workflow_dispatch", "refs/heads/dev", **own), ["self-hosted", "fagi-approve"]
        )

    def test_only_a_non_pull_request_run_on_dev_reads_the_variable(self):
        want = ["self-hosted", "fagi-train"]
        for job, variable in self.VARS.items():
            expr = self.jobs()[job]["runs-on"]
            labels = {variable: self.LABELS}
            for event in ("push", "workflow_dispatch"):
                self.assertEqual(self.runner(expr, event, "refs/heads/dev", **labels), want)
                self.assertEqual(self.runner(expr, event, "refs/heads/dev"), "ubuntu-latest", "unset")
                self.assertEqual(self.runner(expr, event, "refs/heads/feature", **labels), "ubuntu-latest")
            for event in ("pull_request", "pull_request_target"):
                for ref in ("refs/heads/dev", "refs/pull/1/merge"):
                    self.assertEqual(self.runner(expr, event, ref, **labels), "ubuntu-latest")


class LiveWrites(unittest.TestCase):
    REPO = "future-agi/canary"

    def members(self, *numbers):
        return [view(pr_node(n)) for n in numbers]

    def test_open_rollup_merges_in_order_skips_conflicts_and_never_approves(self):
        heads = iter(["c1", "c3"])

        def merge(body):
            if body["head"] == sha(2):
                return 409, {"message": "Merge conflict"}
            return 201, signed_merge(next(heads))

        app = FakeGitHub(
            {
                ("GET", f"repos/{self.REPO}/branches/dev"): (
                    200,
                    {"commit": {"sha": "base"}},
                ),
                ("POST", f"repos/{self.REPO}/merges"): merge,
                ("POST", f"repos/{self.REPO}/pulls"): (
                    201,
                    {"number": 80, "node_id": "PR_80", "head": {"sha": "c3"}},
                ),
            }
        )
        actions = FakeGitHub({})
        out = train.Live(self.REPO, app, actions, cfg()).open_rollup(self.members(1, 2, 3))
        self.assertEqual((out["opened"], out["conflicts"]), (80, [2]))
        self.assertNotIn(2, out["included"])
        merges = [c[2] for c in app.calls if c[1].endswith("/merges")]
        self.assertEqual([m["head"] for m in merges], [sha(1), sha(2), sha(3)])
        self.assertTrue(all(m["base"].startswith(train.BRANCH_PREFIX) for m in merges))
        self.assertEqual(
            merges[0]["commit_message"],
            "Merge pull request #1 from future-agi/feat/change-1\n\nfeat: change 1",
        )
        body = next(
            c[2] for c in app.calls if c[:2] == ("POST", f"repos/{self.REPO}/pulls")
        )
        manifest = train.parse_manifest(body["body"])
        self.assertEqual(
            ([m["pr"] for m in manifest["members"]], manifest["head_sha"]),
            ([1, 3], "c3"),
        )
        self.assertIn(
            (
                "POST",
                f"repos/{self.REPO}/issues/2/labels",
                {"labels": [train.CONFLICT_LABEL]},
            ),
            app.calls,
        )
        # A person approves the rollup; it is enqueued only once green.
        self.assertFalse([c for c in app.calls + actions.calls if c[1].endswith("/reviews")])
        self.assertFalse([c for c in app.calls if c[0] == "GRAPHQL"], "no auto-merge, no enqueue")
        # Its one GraphQL read (a query, never a mutation): the members'
        # heads and hold labels again (chaos B9).
        self.assertEqual(
            [c for c in actions.calls if c[:2] != ("GRAPHQL", "repository")], [], "GITHUB_TOKEN writes nothing here"
        )

    def test_open_rollup_refuses_a_moved_branch(self):
        app = FakeGitHub(
            {
                ("GET", f"repos/{self.REPO}/branches/dev"): (
                    200,
                    {"commit": {"sha": "base"}},
                ),
                ("POST", f"repos/{self.REPO}/merges"): (201, signed_merge("c1")),
                ("POST", f"repos/{self.REPO}/pulls"): (
                    201,
                    {"number": 80, "node_id": "PR_80", "head": {"sha": "evil"}},
                ),
            }
        )
        actions = FakeGitHub({})
        with self.assertRaises(RuntimeError):
            train.Live(self.REPO, app, actions, cfg()).open_rollup(self.members(1))
        self.assertFalse([c for c in actions.calls if c[1].endswith("/reviews")])
        self.assertIn(
            ("PATCH", f"repos/{self.REPO}/pulls/80", {"state": "closed"}), app.calls
        )

    def test_all_conflicts_delete_the_branch(self):
        app = FakeGitHub(
            {
                ("GET", f"repos/{self.REPO}/branches/dev"): (
                    200,
                    {"commit": {"sha": "base"}},
                ),
                ("POST", f"repos/{self.REPO}/merges"): (409, {}),
            }
        )
        out = train.Live(self.REPO, app, FakeGitHub({}), cfg()).open_rollup(self.members(1))
        self.assertEqual(out, {"opened": None, "conflicts": [1], "refused": []})
        self.assertTrue(
            any(
                c[0] == "DELETE" and "/git/refs/heads/chore/devflow-train-" in c[1]
                for c in app.calls
            )
        )
        self.assertFalse([c for c in app.calls if c[1] == f"repos/{self.REPO}/pulls"])

    def test_open_rollup_refuses_a_merge_github_did_not_sign_for_the_train(self):
        # B9: without it merge_chain reads the rollup as pushed to, and it
        # would be closed and rebuilt every tick, each after a full CI run.
        for bad in ({"sha": "c1"}, {**signed_merge("c1"), "author": {"login": "someone"}}):
            app = FakeGitHub({
                ("GET", f"repos/{self.REPO}/branches/dev"): (200, {"commit": {"sha": "base"}}),
                ("POST", f"repos/{self.REPO}/merges"): (201, bad),
            })
            with self.assertRaisesRegex(RuntimeError, "not signed"):
                train.Live(self.REPO, app, FakeGitHub({}), cfg()).open_rollup(self.members(1))
            self.assertFalse([c for c in app.calls if c[1] == f"repos/{self.REPO}/pulls"])
            self.assertTrue(any(c[0] == "DELETE" for c in app.calls), "the branch goes")

    def refusing(self, refused=(2,), status=403, answer=None):
        """The train App's client: GitHub refuses the merge of `refused`."""
        heads = iter(["c1", "c2", "c3"])

        def merge(body):
            if int(body["head"], 16) in refused:
                return status, answer or {"message": "Resource not accessible by integration"}
            return 201, signed_merge(next(heads))

        return FakeGitHub({
            ("GET", f"repos/{self.REPO}/branches/dev"): (200, {"commit": {"sha": "base"}}),
            ("POST", f"repos/{self.REPO}/merges"): merge,
            ("POST", f"repos/{self.REPO}/pulls"): (201, {"number": 80, "node_id": "PR_80", "head": {"sha": "c2"}}),
        })

    def test_a_refused_member_goes_alone_and_the_rest_ride(self):
        nodes = [pr_node(n) for n in (1, 2, 3)]
        result = train.plan(data(nodes), REQUIRED, cfg(max_rollups=1))
        self.assertEqual(result["batches"], [[1, 2, 3]])
        app = self.refusing()
        live = train.Live(self.REPO, app, FakeGitHub(backend_runs(2, repo=self.REPO)), cfg())
        train.execute(result, live, {})  # no error: the loop goes on
        body = next(c[2] for c in app.calls if c[:2] == ("POST", f"repos/{self.REPO}/pulls"))
        self.assertEqual([m["pr"] for m in train.parse_manifest(body["body"])["members"]], [1, 3])
        self.assertIn(("GRAPHQL", "enablePullRequestAutoMerge", {"id": "PR_2", "head": sha(2)}), app.calls)
        solo = next(c[2]["body"] for c in app.calls if c[1] == f"repos/{self.REPO}/issues/2/comments")
        self.assertIn("GitHub refused the train's merge (403): goes alone", solo)
        self.assertFalse([c for c in app.calls if "/git/refs/" in c[1] and c[0] == "DELETE"], "the rollup opened")
        # The next tick does not batch it again on this head.
        nodes[1]["comments"]["nodes"] = [comment_by_train(solo)]
        again = train.plan(data(nodes[1:2]), REQUIRED, cfg())
        self.assertEqual(again["batches"], [])
        self.assertIn("sent to the queue alone", again["excluded"][2])

    def test_a_refusal_below_the_minimum_deletes_the_branch(self):
        live = train.Live(self.REPO, self.refusing(refused=(2, 3)), FakeGitHub({}), cfg(min_batch=2))
        out = live.open_rollup(self.members(1, 2, 3))
        self.assertEqual(out, {"opened": None, "conflicts": [], "refused": [2, 3]})
        self.assertTrue(any(c[0] == "DELETE" and "/git/refs/heads/" in c[1] for c in live.app.calls))
        self.assertFalse([c for c in live.app.calls if c[1] == f"repos/{self.REPO}/pulls"])

    def test_every_member_refused_fails_the_tick_and_deletes_the_branch(self):
        for status in train.REFUSED_MERGE:
            app = self.refusing(refused=(1, 2), status=status)
            live = train.Live(self.REPO, app, FakeGitHub(backend_runs(1, 2, repo=self.REPO)), cfg())
            # The loop counts a RuntimeError as a failed tick (MAX_FAILED_TICKS).
            with self.assertRaisesRegex(RuntimeError, r"refused the train's merge of every member \[1, 2\]"):
                live.open_rollup(self.members(1, 2))
            self.assertTrue(any(c[0] == "DELETE" and "/git/refs/heads/" in c[1] for c in app.calls))
            self.assertFalse([c for c in app.calls if c[1] == f"repos/{self.REPO}/pulls"])
            # Each goes alone first: a batch of real refusals is not tried again.
            self.assertEqual([c[2]["id"] for c in app.calls if c[0] == "GRAPHQL"], ["PR_1", "PR_2"])

    def test_a_refused_adoptee_stays_in_the_queue(self):
        members = self.members(1, 2, 3)
        members[1]["in_queue"] = True
        live = train.Live(self.REPO, self.refusing(), FakeGitHub({}), cfg())
        out = live.open_rollup(members)
        self.assertEqual((out["opened"], out["refused"], out["included"]), (80, [2], [1, 3]))
        self.assertEqual(live.adopt_conflicts, {2: (sha(2), "base")}, "not tried again here")
        self.assertFalse([c for c in live.app.calls if c[0] == "GRAPHQL"], "not sent alone")
        entry = {"pr": 2, "id": "PR_2", "head_sha": sha(2)}
        live.take_adopted(out, [entry])
        self.assertEqual(entry["done"], "left in the queue: GitHub refused its merge into the rollup")

    def test_a_failed_solo_still_opens_the_rollup(self):
        app = self.refusing()
        app.graphql = mock.Mock(side_effect=RuntimeError("auto-merge refused"))
        out = train.Live(self.REPO, app, FakeGitHub({}), cfg()).open_rollup(self.members(1, 2, 3))
        self.assertEqual((out["opened"], out["refused"]), (80, [2]))

    def test_a_server_error_or_rate_limit_fails_the_tick_and_deletes_the_branch(self):
        for status, answer in ((502, {"message": "Bad Gateway"}),
                               (403, {"message": "You have exceeded a secondary rate limit"})):
            app = self.refusing(refused=(2,), status=status, answer=answer)
            with self.assertRaisesRegex(RuntimeError, f"merging #2 into .*: {status}"):
                train.Live(self.REPO, app, FakeGitHub({}), cfg()).open_rollup(self.members(1, 2, 3))
            self.assertTrue(any(c[0] == "DELETE" and "/git/refs/heads/" in c[1] for c in app.calls))
            self.assertFalse([c for c in app.calls if c[0] == "GRAPHQL"])

    def test_retry_reruns_failed_jobs_for_own_checks(self):
        app, actions = FakeGitHub({}), FakeGitHub({})
        node = rollup_node(70, [(1, sha(1))])
        rollup = train.rollup_view(node, cfg(), REQUIRED)
        train.Live(self.REPO, app, actions, cfg()).retry(rollup, [{"id": 555}], "red")
        self.assertIn(
            ("POST", f"repos/{self.REPO}/actions/runs/555/rerun-failed-jobs", None),
            actions.calls,
        )
        patched = train.parse_manifest(
            next(c[2]["body"] for c in app.calls if c[0] == "PATCH")
        )
        self.assertEqual((patched["retries"], patched["retried"]), (1, "flake"))
        self.assertIsNotNone(train.iso_seconds(patched["retried_at"]), "red_signal reads it")

    def test_execute_split_opens_halves_then_closes(self):
        node = rollup_node(
            70,
            [(1, sha(1)), (2, sha(2))],
            checks=green()[:2] + [run("Python Lint Pass", "FAILURE")],
            retries=1,
        )
        result = train.plan(
            data([pr_node(1), pr_node(2)], [node]), REQUIRED, cfg(), {70: "red"}
        )
        opened = []

        class Recorder(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                opened.append(([m["number"] for m in members], parent))

        app = FakeGitHub({})
        train.execute(result, Recorder(self.REPO, app, FakeGitHub({}), cfg()), {})
        self.assertEqual(opened, [([1], "r70"), ([2], "r70")])
        self.assertIn(
            ("PATCH", f"repos/{self.REPO}/pulls/70", {"state": "closed"}), app.calls
        )

    def test_a_non_infra_red_reruns_once_then_splits_with_no_rerun(self):
        red = green()[:2] + [run("Python Lint Pass", "FAILURE")]
        app, actions = FakeGitHub({}), FakeGitHub({})

        class Recorder(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                pass

        first = train.plan(
            data([pr_node(1), pr_node(2)], [rollup_node(70, [(1, sha(1)), (2, sha(2))], checks=red)]),
            REQUIRED, cfg(), {70: "red"},
        )
        train.execute(first, Recorder(self.REPO, app, actions, cfg()), {70: [{"id": 5}]})
        self.assertEqual([c[1] for c in actions.calls], [f"repos/{self.REPO}/actions/runs/5/rerun-failed-jobs"])
        node = rollup_node(70, [(1, sha(1)), (2, sha(2))], checks=red, retries=1)
        result = train.plan(data([pr_node(1), pr_node(2)], [node]), REQUIRED, cfg(), {70: "red"})
        self.assertEqual(result["rollup_actions"][0]["action"], "split")
        app, actions = FakeGitHub({}), FakeGitHub({})
        train.execute(result, Recorder(self.REPO, app, actions, cfg()), {70: [{"id": 5}]})
        self.assertFalse(
            [c for c in app.calls + actions.calls if "rerun" in str(c[1])],
            "one re-run per head",
        )

    def runs_route(self, runs):
        return {("GET", f"repos/{self.REPO}/actions/runs?head_sha="): (200, {"workflow_runs": runs})}

    def test_close_cancels_the_unfinished_runs_on_the_rollup_head(self):
        # 7 Dec 2026: 237 job-hours ran after their rollup was closed.
        actions = FakeGitHub({
            **self.runs_route([
                {"id": 1, "status": "in_progress", "path": ".github/workflows/backend-ci.yml"},
                {"id": 2, "status": "queued", "path": ".github/workflows/e2e-ci.yml"},
                {"id": 3, "status": "completed", "conclusion": "failure", "path": ".github/workflows/backend-ci.yml"},
                # The train's own run is never cancelled.
                {"id": 4, "status": "in_progress", "path": ".github/workflows/devflow-train.yml"},
            ]),
            ("POST", f"repos/{self.REPO}/actions/runs/"): (202, None),
        })
        app = FakeGitHub({})
        rollup = train.rollup_view(rollup_node(70, [(1, sha(1))]), cfg(), REQUIRED)
        train.Live(self.REPO, app, actions, cfg()).close(rollup, "Closed.")
        self.assertIn(("PATCH", f"repos/{self.REPO}/pulls/70", {"state": "closed"}), app.calls)
        self.assertEqual(
            [c[1] for c in actions.calls],
            [f"repos/{self.REPO}/actions/runs?head_sha={sha(70)}&per_page=100"]
            + [f"repos/{self.REPO}/actions/runs/{n}/cancel" for n in (1, 2)],
        )

    def test_a_failed_cancel_only_warns(self):
        def timeout(body):
            raise OSError("timed out")

        running = [{"id": 1, "status": "in_progress"}, {"id": 2, "status": "queued"}]
        cases = {
            "listing refused": {("GET", f"repos/{self.REPO}/actions/runs?head_sha="): (500, "down")},
            "listing timed out": {("GET", f"repos/{self.REPO}/actions/runs?head_sha="): timeout},
            "one cancel refused": {
                **self.runs_route(running),
                ("POST", f"repos/{self.REPO}/actions/runs/1/cancel"): (403, "no"),
                ("POST", f"repos/{self.REPO}/actions/runs/2/cancel"): (202, None),
            },
            "already finished": {
                **self.runs_route(running),
                ("POST", f"repos/{self.REPO}/actions/runs/"): (409, None),
            },
        }
        for name, routes in cases.items():
            with self.subTest(name):
                app, actions = FakeGitHub({}), FakeGitHub(routes)
                rollup = train.rollup_view(rollup_node(70, [(1, sha(1))]), cfg(), REQUIRED)
                with mock.patch("builtins.print") as printed:
                    train.Live(self.REPO, app, actions, cfg()).close(rollup, "Closed.")
                self.assertIn(("PATCH", f"repos/{self.REPO}/pulls/70", {"state": "closed"}), app.calls)
                warned = [c.args[0] for c in printed.call_args_list if "train cancel #70" in c.args[0]]
                self.assertEqual(len(warned), 0 if name == "already finished" else 1, warned)
                if name == "one cancel refused":
                    self.assertIn(("POST", f"repos/{self.REPO}/actions/runs/2/cancel", None), actions.calls)

    def test_a_test_red_splits_in_its_first_tick_with_no_rerun(self):
        red = green()[:2] + [run("Python Lint Pass", "FAILURE")]
        opened = []

        class Recorder(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                opened.append([m["number"] for m in members])

        node = rollup_node(70, [(1, sha(1)), (2, sha(2))], checks=red)
        result = train.plan(data([pr_node(1), pr_node(2)], [node]), REQUIRED, cfg(), {70: "test"})
        self.assertEqual(result["rollup_actions"][0]["action"], "split")
        app, actions = FakeGitHub({}), FakeGitHub({})
        train.execute(result, Recorder(self.REPO, app, actions, cfg()), {70: [{"id": 5}]})
        self.assertEqual(opened, [[1], [2]])
        self.assertFalse([c for c in app.calls + actions.calls if "rerun" in str(c[1])], "no re-run")

    def test_a_pass_on_retry_is_recorded_once_in_the_rollup_and_the_summary(self):
        node = rollup_node(70, [(1, sha(1)), (2, sha(2))], retries=1)
        manifest = train.parse_manifest(node["body"])
        node["body"] = train.render_manifest({**manifest, "retried": "flake"})
        out = train.plan(data([pr_node(1), pr_node(2)], [node]), REQUIRED, cfg())
        act = out["rollup_actions"][0]
        self.assertEqual((act["action"], act["passed_on_retry"]), ("enqueue", "flake"))
        app = FakeGitHub({})
        train.execute(out, train.Live(self.REPO, app, FakeGitHub({}), cfg()), {})
        body = next(c[2]["body"] for c in app.calls if c[0] == "PATCH")
        self.assertIn("Passed on retry", body)
        self.assertEqual(train.parse_manifest(body)["passed_on_retry"], "flake")
        self.assertTrue(any("Passed on retry" in c[2]["body"] for c in app.calls if c[1].endswith("/issues/70/comments")))
        self.assertIn("Rollup #70: passed on retry (flake)", train.summary({**out, "mode": "live"}))
        node["body"] = train.render_manifest({**manifest, "retried": "flake", "passed_on_retry": "flake"})
        again = train.plan(data([pr_node(1), pr_node(2)], [node]), REQUIRED, cfg())
        self.assertNotIn("passed_on_retry", again["rollup_actions"][0], "recorded once")
        red = rollup_node(70, [(1, sha(1)), (2, sha(2))], retries=1, checks=RED_CHECKS)
        red["body"] = train.render_manifest({**manifest, "retried": "flake"})
        self.assertNotIn("passed_on_retry", train.plan(data([pr_node(1), pr_node(2)], [red]), REQUIRED, cfg())["rollup_actions"][0])

    def test_execute_evict_labels_red_and_links_the_failing_run(self):
        node = rollup_node(
            70, [(1, sha(1))], checks=green()[:2] + [run("Python Lint Pass", "FAILURE")], retries=1
        )
        result = train.plan(data([pr_node(1)], [node]), REQUIRED, cfg(), {70: "red"})
        app, actions = FakeGitHub({}), FakeGitHub({})
        url = f"https://github.com/{self.REPO}/actions/runs/555"
        train.execute(
            result,
            train.Live(self.REPO, app, actions, cfg()),
            {70: [{"id": 555, "html_url": url}]},
        )
        self.assertIn(
            (
                "POST",
                f"repos/{self.REPO}/issues/1/labels",
                {"labels": [train.RED_LABEL]},
            ),
            app.calls,
        )
        comment = next(
            c[2]["body"] for c in app.calls if c[1].endswith("/issues/1/comments")
        )
        self.assertIn(url, comment)
        self.assertIn(f"<!-- devflow-train:red pr=1 sha={sha(1)} -->", comment)


SHARD = "pytest shard 3"
RED_CHECKS = [run("Backend Tests Pass", "FAILURE")] + green()[1:]


def held_on(*pairs):
    return [{"workflow": w, "job": j} for w, j in pairs]


class RedReader(train.GitHub):
    """tick()'s reader: the GraphQL payload is given, and REST answers come
    from (path prefix, body) routes, first match wins."""

    def __init__(self, payload, routes):
        super().__init__("t", "o/r")
        self.payload, self.routes, self.paths = payload, routes, []

    def gather(self):
        return json.loads(json.dumps(self.payload))

    def base_red(self):
        return list(self.payload["base_red"])

    def attach_reviewer_permissions(self, data):
        pass

    def attach_permissions(self, data):
        pass

    def attach_chains(self, data, train_login):
        pass  # the payload carries each rollup's _chain

    def attach_members(self, data):
        pass  # the payload carries every member

    def attach_dev_migrations(self, data):
        data.setdefault("dev_migrations", {})

    def attach_checks(self, data, required, cfg):
        pass

    def request(self, method, path, body=None, raw=False):
        self.paths.append(path)
        for prefix, answer in self.routes:
            if path.startswith(prefix):
                return 200, answer
        raise AssertionError(path)


# GET repos/o/r/rules/branches/dev: dev's active rules, the merge queue's among them.
MERGE_RULES = [
    {"type": "deletion"},
    {"type": "merge_queue", "parameters": {"merge_method": "MERGE", "max_entries_to_build": 6}},
]


class QueueReader(RedReader):
    """tick()'s reader with the real gather() and graphql(): the GraphQL
    pages and the rules API answer from here."""

    gather = train.GitHub.gather

    def __init__(self, rules, queue_errors=()):
        super().__init__(data([pr_node(1), pr_node(2), pr_node(3)]), [])
        self.rules, self.queue_errors = rules, list(queue_errors)

    def request(self, method, path, body=None, raw=False):
        self.paths.append(path)
        if path.startswith("repos/o/r/rules/branches/dev"):
            if isinstance(self.rules, Exception):
                raise self.rules
            return self.rules
        query = body["query"]
        empty = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}
        if "mergeQueue" in query:
            # GitHub answers a FORBIDDEN field as null and keeps the rest.
            queue = {"entries": None if self.queue_errors else empty}
            out = {"data": {"repository": {"dev": {"target": {"oid": DEV}}, "mergeQueue": queue}}}
            return 200, {**out, "errors": self.queue_errors} if self.queue_errors else out
        if "search(" in query:
            return 200, {"data": {"search": {**empty, "nodes": self.payload["repository"]["admitted"]["nodes"]}}}
        return 200, {"data": {"repository": {"pullRequests": empty}}}


class QueueSettings(unittest.TestCase):
    """The live loop's GITHUB_TOKEN gets FORBIDDEN on GraphQL's
    mergeQueue.configuration: the merge method and build size come from the
    branch rules API, and an unreadable queue pauses the train, never crashes it."""

    def tick(self, reader):
        return train.tick(reader, REQUIRED, cfg(), None)

    def test_the_merge_method_comes_from_the_rules_api(self):
        reader = QueueReader((200, MERGE_RULES))
        out = self.tick(reader)
        self.assertEqual((out["queue_method"], sorted(pr for b in out["batches"] for pr in b)), ("MERGE", [1, 2, 3]))
        self.assertIn("repos/o/r/rules/branches/dev?per_page=100", reader.paths)

    def test_anything_but_a_merge_queue_rule_with_merge_pauses(self):
        squash = [{"type": "merge_queue", "parameters": {"merge_method": "SQUASH", "max_entries_to_build": 6}}]
        cases = {
            "squash": ((200, squash), "SQUASH"),
            "no merge_queue rule": ((200, [{"type": "deletion"}]), None),
            "refused": ((403, {"message": "Resource not accessible by integration"}), None),
            "network": (TimeoutError("timed out"), None),
        }
        for name, (rules, method) in cases.items():
            with self.subTest(name):
                out = self.tick(QueueReader(rules))
                self.assertEqual((out["queue_method"], out["batches"], out["solo"]), (method, [], []))
                self.assertIn("paused: not MERGE", train.summary({**out, "mode": "dark"}))

    def test_a_forbidden_queue_field_pauses_and_any_other_still_raises(self):
        forbidden = {"type": "FORBIDDEN", "message": "Resource not accessible by integration"}
        out = self.tick(QueueReader((200, MERGE_RULES), [{**forbidden, "path": ["repository", "mergeQueue", "entries"]}]))
        self.assertTrue(out["no_queue"])
        self.assertEqual((out["batches"], out["solo"]), ([], []))
        with self.assertRaisesRegex(RuntimeError, "FORBIDDEN"):
            self.tick(QueueReader((200, MERGE_RULES), [{**forbidden, "path": ["repository", "dev"]}]))


def failed_job(i, name):
    return {"id": i, "name": name, "conclusion": "failure"}


def dev_push(conclusion, run_id=600):
    """The listing of dev's finished push runs of backend-ci.yml, newest first:
    a cancelled run, then one that finished."""
    return [
        (
            "repos/o/r/actions/workflows/backend-ci.yml/runs?event=push",
            {
                "workflow_runs": [
                    {"id": 601, "conclusion": "cancelled"},
                    {"id": run_id, "conclusion": conclusion},
                ]
            },
        ),
        (
            f"repos/o/r/actions/runs/{run_id}/jobs",
            {
                "jobs": [
                    failed_job(61, SHARD),
                    failed_job(62, "Backend Tests Pass"),
                ]
            },
        ),
    ]


PR_RUN_RED = [
    (
        "repos/o/r/actions/runs?event=pull_request",
        {
            "workflow_runs": [
                {
                    "id": 500,
                    "head_sha": sha(81),
                    "head_repository": {"full_name": "O/R"},
                    "conclusion": "failure",
                    "path": ".github/workflows/backend-ci.yml",
                    "html_url": "https://github.com/o/r/actions/runs/500",
                },
                {
                    "id": 501,
                    "head_sha": sha(81),
                    "head_repository": {"full_name": "fork/r"},
                    "pull_requests": [{"number": 9}],
                    "conclusion": "failure",
                    "path": ".github/workflows/backend-ci.yml",
                }
            ]
        },
    ),
    (
        "repos/o/r/actions/runs/500/jobs",
        {
            "jobs": [
                failed_job(1, SHARD),
                failed_job(2, "pytest shard 4"),
                failed_job(3, "Backend Tests Pass"),
            ]
        },
    ),
    ("repos/o/r/actions/jobs/", "FAILED tests/test_x.py::test_y\n"),
]



PLAN = "plan"


def dev_window(*runs):
    """Dev's finished push runs of backend-ci.yml, newest first, as
    (id, created, conclusion, failed job names); then each failed run's jobs."""
    routes = [(
        "repos/o/r/actions/workflows/backend-ci.yml/runs?event=push",
        {"workflow_runs": [{"id": i, "created_at": made, "conclusion": c} for i, made, c, _ in runs]},
    )]
    routes += [
        (f"repos/o/r/actions/runs/{i}/jobs",
         {"jobs": [failed_job(i * 10 + k, n) for k, n in enumerate(names)] + [failed_job(i * 10 + 9, "Backend Tests Pass")]})
        for i, _, c, names in runs if c == "failure"
    ]
    return routes


def pr_red(started, job=PLAN):
    return [
        ("repos/o/r/actions/runs?event=pull_request", {"workflow_runs": [{
            "id": 500, "conclusion": "failure", "created_at": started,
            "head_repository": {"full_name": "o/r"},
            "path": ".github/workflows/backend-ci.yml", "html_url": "https://github.com/o/r/actions/runs/500"}]}),
        ("repos/o/r/actions/runs/500/jobs", {"jobs": [failed_job(1, job), failed_job(3, "Backend Tests Pass")]}),
        ("repos/o/r/actions/jobs/", "Error: plan failed\n"),
    ]


# 8 Dec 2026, as dev had it: the commits that broke `plan` (from about
# 10:03Z) had only cancelled push runs; the next finished run (10:39Z)
# failed `plan`; #7539 fixed it (11:25Z, green).
DEV_8_DEC = dev_window(
    (603, "2026-12-08T11:25:16Z", "success", ()),
    (602, "2026-12-08T10:39:57Z", "failure", (PLAN,)),
    (601, "2026-12-08T10:32:18Z", "cancelled", ()),
    (600, "2026-12-08T09:09:28Z", "success", ()),
)


class RedOnTheBase(unittest.TestCase):
    """TH-13800 (8 Dec 2026): while dev was red on `plan`, healthy rollups
    went red on `plan` too. Once dev passes it, such a rollup is rebuilt on
    the new dev with nothing dropped: no re-run, split or eviction."""

    def pair(self, **over):
        return rollup_node(81, [(3, sha(3)), (4, sha(4))], checks=RED_CHECKS, **over)

    def tick(self, rollup, routes):
        reader = RedReader(data([pr_node(3), pr_node(4)], [rollup]), routes)
        return train.tick(reader, REQUIRED, cfg(), None)["rollup_actions"][0], reader

    def test_a_red_dev_had_when_the_run_started_rebuilds_once_dev_passes(self):
        # The run started at 10:20Z: the run before (09:09Z) passed, the
        # next finished one (10:39Z) failed plan, and dev passes it now.
        for name, node in (("first red: no re-run", self.pair()), ("after the re-run: no split", self.pair(retries=1)),
                           ("one member: no eviction", rollup_node(81, [(3, sha(3))], checks=RED_CHECKS, retries=1))):
            with self.subTest(name):
                act, _ = self.tick(node, pr_red("2026-12-08T10:20:00Z") + DEV_8_DEC)
                self.assertEqual(act, {
                    "action": "rebuild", "drop": [], "signal": "checks", "rollup": 81,
                    "why": "red on plan, which dev also failed when it ran; dev passes it now",
                })
        act, _ = self.tick(self.pair(), pr_red("2026-12-08T11:00:00Z") + DEV_8_DEC)
        self.assertEqual(act["action"], "rebuild", "started after the red run: it is the one before")

    def test_a_red_dev_did_not_have_takes_the_normal_path(self):
        cases = {
            "dev green around the start": (pr_red("2026-12-08T11:40:00Z"), "retry"),
            "another job": (pr_red("2026-12-08T10:20:00Z", job="pytest shard 3"), "retry"),
        }
        for name, (red, want) in cases.items():
            with self.subTest(name):
                act, _ = self.tick(self.pair(), red + DEV_8_DEC)
                self.assertEqual(act["action"], want)
        # A rebuilt rollup red again with dev green then: split, no rebuild loop.
        act, _ = self.tick(self.pair(retries=1), pr_red("2026-12-08T11:40:00Z") + DEV_8_DEC)
        self.assertEqual(act["action"], "split")

    def test_still_red_on_dev_now_is_todays_path(self):
        still = dev_window(
            (603, "2026-12-08T11:25:16Z", "failure", (PLAN,)),
            (600, "2026-12-08T09:09:28Z", "success", ()),
        )
        act, _ = self.tick(self.pair(), pr_red("2026-12-08T10:20:00Z") + still)
        self.assertEqual(act["action"], "retry")
        act, _ = self.tick(rollup_node(81, [(3, sha(3))], checks=RED_CHECKS, retries=1),
                           pr_red("2026-12-08T10:20:00Z") + still)
        self.assertEqual((act["action"], act["jobs"]), ("hold", held_on(("backend-ci.yml", PLAN))))

    def test_a_run_with_no_start_time_reads_no_dev_window(self):
        red = pr_red("2026-12-08T10:20:00Z")
        del red[0][1]["workflow_runs"][0]["created_at"]
        act, reader = self.tick(self.pair(), red + DEV_8_DEC)
        self.assertEqual(act["action"], "retry")
        self.assertFalse(any("event=push" in p for p in reader.paths))

    def test_a_queue_red_maps_to_devs_backend_run(self):
        queue_red = [
            ("repos/o/r/actions/runs?event=merge_group", {"workflow_runs": [{
                "id": 700, "conclusion": "failure", "created_at": "2026-12-08T10:20:00Z", "head_sha": sha(700),
                "head_repository": {"full_name": "o/r"},
                "head_branch": f"gh-readonly-queue/dev/pr-81-{sha(9000)}",
                "path": ".github/workflows/backend-queue-ci.yml"}]}),
            ("repos/o/r/actions/runs/700/jobs", {"jobs": [
                failed_job(7, f"backend / {PLAN}"), failed_job(8, "backend / Backend Tests Pass")]}),
            ("repos/o/r/actions/jobs/", "Error: plan failed\n"),
        ]
        node = rollup_node(81, [(3, sha(3)), (4, sha(4))], removals=1, requeues=1)
        act, _ = self.tick(node, queue_red + DEV_8_DEC)
        self.assertEqual((act["action"], act["signal"], act["drop"]), ("rebuild", "queue", []))
        self.assertIn("red on backend / plan", act["why"])
        first = rollup_node(81, [(3, sha(3)), (4, sha(4))], removals=1)
        act, _ = self.tick(first, queue_red + DEV_8_DEC)
        self.assertEqual(act["action"], "requeue", "the first queue red still enqueues the same head again")

    def test_plan_rebuilds_on_the_then_red_alone(self):
        then = held_on(("backend-ci.yml", PLAN))
        out = train.plan(data([pr_node(3), pr_node(4)], [self.pair()]), REQUIRED, cfg(), {81: "red"}, {}, {81: then})
        self.assertEqual(out["rollup_actions"][0]["action"], "rebuild")
        self.assertEqual(sorted(pr for b in out["batches"] for pr in b), [3, 4], "its members re-batch on the new dev this tick")
        paused = train.plan(data([pr_node(3), pr_node(4)], [self.pair()], base_red=[900]), REQUIRED, cfg(),
                            {81: "red"}, {}, {81: then})
        self.assertEqual(paused["rollup_actions"][0]["action"], "close-red", "base red open: today's close")


class HeldOnRedBase(unittest.TestCase):
    """A lone red member is not evicted while dev's own push run is red on
    the same job (the breaker may not have tripped yet): it is held, and its
    rollup is rebuilt once dev is green."""

    def solo(self, **over):
        return rollup_node(81, [(3, sha(3))], checks=RED_CHECKS, retries=1, **over)

    def test_a_lone_red_with_dev_red_on_the_same_job_is_held_not_evicted(self):
        jobs = held_on(("backend-ci.yml", SHARD))
        out = train.plan(
            data([pr_node(3)], [self.solo()]),
            REQUIRED,
            cfg(),
            {81: "red"},
            {81: jobs},
        )
        self.assertEqual(
            out["rollup_actions"],
            [
                {
                    "action": "hold",
                    "rollup": 81,
                    "signal": "checks",
                    "jobs": jobs,
                    "new": True,
                }
            ],
        )
        self.assertEqual(out["excluded"], {3: "held: base red (rollup #81)"})
        self.assertEqual(out["batches"], [])
        green_dev = train.plan(
            data([pr_node(3)], [self.solo()]), REQUIRED, cfg(), {81: "red"}, {}
        )
        self.assertEqual(green_dev["rollup_actions"][0]["action"], "evict")

    def test_a_held_rollup_waits_then_rebuilds_once_dev_is_green(self):
        jobs = held_on(("backend-ci.yml", SHARD))
        node = self.solo(held=jobs)
        still = train.plan(data([pr_node(3)], [node]), REQUIRED, cfg(), {}, {81: jobs})
        self.assertEqual(
            still["rollup_actions"],
            [{"action": "hold", "rollup": 81, "jobs": jobs}],
            "no new write while it stays held",
        )
        fixed = train.plan(data([pr_node(3)], [node]), REQUIRED, cfg(), {}, {})
        self.assertEqual(fixed["rollup_actions"][0]["action"], "rebuild")
        self.assertEqual(fixed["batches"], [[3]], "never evicted on the old red")
        self.assertNotIn(3, fixed["excluded"])

    def test_base_red_still_closes_a_held_rollup(self):
        node = self.solo(held=held_on(("backend-ci.yml", SHARD)))
        out = train.plan(
            data([pr_node(3)], [node], base_red=[900]), REQUIRED, cfg(), {}, {}
        )
        self.assertEqual(out["rollup_actions"][0]["action"], "close-red")

    def test_execute_hold_writes_the_manifest_once_and_never_labels_red(self):
        jobs = held_on(("backend-ci.yml", SHARD))
        result = train.plan(
            data([pr_node(3)], [self.solo()]), REQUIRED, cfg(), {81: "red"}, {81: jobs}
        )
        app, actions = FakeGitHub({}), FakeGitHub({})
        train.execute(result, train.Live("o/r", app, actions, cfg()), {})
        patch = next(c for c in app.calls if c[:2] == ("PATCH", "repos/o/r/pulls/81"))
        manifest = train.parse_manifest(patch[2]["body"])
        self.assertEqual(manifest["held"], jobs)
        self.assertEqual(manifest["removals_seen"], 0)
        self.assertFalse(any("/labels" in c[1] for c in app.calls + actions.calls))
        self.assertFalse(any("state" in (c[2] or {}) for c in app.calls), "stays open")
        comment = next(
            c[2]["body"] for c in app.calls if c[1].endswith("/issues/81/comments")
        )
        self.assertIn(SHARD, comment)
        again = train.plan(
            data([pr_node(3)], [self.solo(held=jobs)]), REQUIRED, cfg(), {}, {81: jobs}
        )
        app, actions = FakeGitHub({}), FakeGitHub({})
        train.execute(again, train.Live("o/r", app, actions, cfg()), {})
        self.assertEqual(app.calls + actions.calls, [], "held: no write per tick")

    def tick(self, rollup, routes):
        reader = RedReader(data([pr_node(3)], [rollup]), routes)
        return train.tick(reader, REQUIRED, cfg(), None), reader

    def test_tick_holds_on_a_shared_job_and_reads_only_dev_while_held(self):
        # The rollup fails shards 3 and 4; dev's newest finished push run
        # fails shard 3. One shared job is enough to hold.
        out, _ = self.tick(self.solo(), PR_RUN_RED + dev_push("failure"))
        act = out["rollup_actions"][0]
        self.assertEqual(
            (act["action"], act["jobs"]),
            ("hold", held_on(("backend-ci.yml", SHARD))),
        )
        held = self.solo(held=act["jobs"])
        out, reader = self.tick(held, dev_push("failure"))
        self.assertEqual(out["rollup_actions"][0]["action"], "hold")
        self.assertFalse(
            any("event=pull_request" in p or "/logs" in p for p in reader.paths),
            "a held rollup's logs are not read again",
        )
        out, _ = self.tick(held, dev_push("success"))
        self.assertEqual(out["rollup_actions"][0]["action"], "rebuild")

    def test_tick_evicts_when_dev_has_no_red_run_on_that_job(self):
        no_run = [
            (
                "repos/o/r/actions/workflows/backend-ci.yml/runs?event=push",
                {"workflow_runs": []},
            )
        ]
        other_job = dev_push("failure")
        other_job[1] = (
            other_job[1][0],
            {"jobs": [failed_job(61, "pytest shard 9")]},
        )
        for name, dev in (
            ("dev green", dev_push("success")),
            ("dev red elsewhere", other_job),
            ("no finished dev run", no_run),
        ):
            with self.subTest(name):
                out, _ = self.tick(self.solo(), PR_RUN_RED + dev)
                self.assertEqual(out["rollup_actions"][0]["action"], "evict")

    def test_tick_maps_a_queue_red_to_devs_backend_run(self):
        queue_red = [
            (
                "repos/o/r/actions/runs?event=merge_group",
                {
                    "workflow_runs": [
                        {
                            "id": 700,
                            "conclusion": "failure",
                            "created_at": "2026-11-26T11:00:00Z",
                            "head_sha": sha(700),
                            "head_repository": {"full_name": "o/r"},
                            "head_branch": f"gh-readonly-queue/dev/pr-81-{sha(9000)}",
                            "path": ".github/workflows/backend-queue-ci.yml",
                        }
                    ]
                },
            ),
            (
                "repos/o/r/actions/runs/700/jobs",
                {
                    "jobs": [
                        failed_job(7, f"backend / {SHARD}"),
                        failed_job(8, "backend / Backend Tests Pass"),
                    ]
                },
            ),
            ("repos/o/r/actions/jobs/", "FAILED tests/test_x.py::test_y\n"),
        ]
        node = rollup_node(81, [(3, sha(3))], removals=1, requeues=1)
        out, _ = self.tick(node, queue_red + dev_push("failure"))
        act = out["rollup_actions"][0]
        self.assertEqual(
            (act["action"], act["signal"], act["jobs"]),
            ("hold", "queue", held_on(("backend-queue-ci.yml", f"backend / {SHARD}"))),
        )

    def gce_queue_red(self, gce_runs, marker="success", shard=None):
        """Constructed listings (no GCE run exists yet): queue run 700 was
        routed to the GCE pool (its watchdog succeeded, with its marker step
        `marker`: success when it chose the pool, skipped when it chose
        hosted) and failed; the shard failed only in its GCE shard run 701,
        under the hosted name (or as `shard` gives that job)."""
        watchdog = {
            "id": 5,
            "name": "backend / GCE shards",
            "conclusion": "success",
            "steps": [
                {
                    "name": "Decide where the shards run (any doubt runs them hosted)",
                    "conclusion": "success",
                },
                {"name": "Shards run on the GCE pool", "conclusion": marker},
            ],
        }
        return [
            (
                "repos/o/r/actions/runs?event=merge_group",
                {
                    "workflow_runs": [
                        {
                            "id": 700,
                            "run_attempt": 1,
                            "conclusion": "failure",
                            "created_at": "2026-11-26T11:00:00Z",
                            "head_sha": sha(700),
                            "head_repository": {"full_name": "o/r"},
                            "head_branch": f"gh-readonly-queue/dev/pr-81-{sha(9000)}",
                            "path": ".github/workflows/backend-queue-ci.yml",
                        }
                    ]
                },
            ),
            (
                "repos/o/r/actions/runs/700/jobs",
                {
                    "jobs": [
                        watchdog,
                        {"id": 6, "name": "backend / GCE shard results", "conclusion": "success"},
                        failed_job(8, "backend / Backend Tests Pass"),
                    ]
                },
            ),
            (
                "repos/o/r/actions/workflows/backend-queue-gce.yml/runs",
                {
                    "workflow_runs": [
                        {"head_repository": {"full_name": "o/r"}, **r} for r in gce_runs
                    ]
                },
            ),
            (
                "repos/o/r/actions/runs/701/jobs",
                {
                    "jobs": [
                        {"id": 9, "name": "relay", "conclusion": "success"},
                        {"id": 10, "name": "pickup", "conclusion": "success"},
                        shard or failed_job(11, f"backend / {SHARD}"),
                    ]
                },
            ),
            ("repos/o/r/actions/jobs/", "FAILED tests/test_x.py::test_y\n"),
        ]

    def test_tick_maps_a_gce_shard_red_to_devs_backend_run(self):
        gce = {"id": 701, "display_title": "Backend GCE shards for run 700 attempt 1"}
        other = {"id": 702, "display_title": "Backend GCE shards for run 700 attempt 2"}
        node = rollup_node(81, [(3, sha(3))], removals=1, requeues=1)
        out, reader = self.tick(node, self.gce_queue_red([other, gce]) + dev_push("failure"))
        act = out["rollup_actions"][0]
        # The same hold as for a hosted shard: the name maps to dev's run.
        self.assertEqual(
            (act["action"], act["signal"], act["jobs"]),
            ("hold", "queue", held_on(("backend-queue-ci.yml", f"backend / {SHARD}"))),
        )
        self.assertIn(
            f"repos/o/r/actions/workflows/backend-queue-gce.yml/runs"
            f"?event=workflow_dispatch&head_sha={sha(700)}&per_page=100",
            reader.paths,
        )
        self.assertNotIn("repos/o/r/actions/runs/702/jobs?filter=latest&per_page=100", reader.paths)

    def test_a_preempted_gce_shard_is_not_held_on_dev(self):
        # The shard's pool runner was lost mid-shard (spot preemption: GitHub
        # failed the job with a step unfinished and no step failed). Dev's run
        # fails the same job name, but preemption is not that red: no hold.
        lost = {
            **failed_job(11, f"backend / {SHARD}"),
            "status": "completed",
            "runner_name": "fagi-11-82",
            "steps": [
                {"name": "Set up job", "status": "completed", "conclusion": "success"},
                {"name": "Run shard", "status": "in_progress", "conclusion": None},
            ],
        }
        from unittest import mock

        self.assertTrue(train.gce_route.runner_lost(lost))
        gce = {"id": 701, "display_title": "Backend GCE shards for run 700 attempt 1"}
        node = rollup_node(81, [(3, sha(3))], removals=1, requeues=1)
        with mock.patch("builtins.print") as printed:
            out, reader = self.tick(
                node, self.gce_queue_red([gce], shard=lost) + dev_push("failure")
            )
        self.assertIn("repos/o/r/actions/runs/701/jobs?filter=latest&per_page=100", reader.paths)
        # Counted on its own line, as preempted (infra), never as a failure.
        counted = [
            str(c.args[0])
            for c in printed.call_args_list
            if c.args and "preempted (infra), not as failures" in str(c.args[0])
        ]
        self.assertTrue(counted)
        self.assertTrue(all("queue run 700: 1 GCE shard job(s) preempted" in line for line in counted))
        self.assertFalse(any(a.get("action") == "hold" for a in out["rollup_actions"]))
        # What it does instead: no failed job is left, so the red classifies
        # as "red" (no signature matches a lost runner) and the one member is
        # evicted, as it was before whenever dev passed that job.
        self.assertEqual(
            [(a["action"], a["signal"]) for a in out["rollup_actions"]],
            [("evict", "queue")],
        )
        # The same job, failed in a step (a real red), is held as before.
        failed = {
            **lost,
            "steps": [
                dict(lost["steps"][0]),
                {"name": "Run shard", "status": "completed", "conclusion": "failure"},
            ],
        }
        self.assertFalse(train.gce_route.runner_lost(failed))
        node = rollup_node(81, [(3, sha(3))], removals=1, requeues=1)
        out, _ = self.tick(
            node, self.gce_queue_red([gce], shard=failed) + dev_push("failure")
        )
        act = out["rollup_actions"][0]
        self.assertEqual(
            (act["action"], act["jobs"]),
            ("hold", held_on(("backend-queue-ci.yml", f"backend / {SHARD}"))),
        )

    def test_a_missing_gce_run_is_warned_about_not_silently_skipped(self):
        from unittest import mock

        node = rollup_node(81, [(3, sha(3))], removals=1, requeues=1)
        with mock.patch("builtins.print") as printed:
            out, _ = self.tick(node, self.gce_queue_red([]) + dev_push("failure"))
        self.assertTrue(
            any("GCE shard run was not found" in str(c.args[0]) for c in printed.call_args_list)
        )
        # Without the GCE run's shard failure nothing is shared with dev: no hold.
        self.assertFalse(any(a.get("action") == "hold" for a in out["rollup_actions"]))

    def test_a_watchdog_that_chose_hosted_reads_no_gce_run_and_warns_nothing(self):
        # The watchdog also succeeds when it chose hosted (marker skipped):
        # the shards ran in the queue run, so there is no GCE run to read.
        from unittest import mock

        gce = {"id": 701, "display_title": "Backend GCE shards for run 700 attempt 1"}
        node = rollup_node(81, [(3, sha(3))], removals=1, requeues=1)
        with mock.patch("builtins.print") as printed:
            out, reader = self.tick(
                node, self.gce_queue_red([gce], marker="skipped") + dev_push("failure")
            )
        warned = [
            c
            for c in printed.call_args_list
            if c.args and "GCE shard run was not found" in str(c.args[0])
        ]
        self.assertEqual(warned, [])
        self.assertFalse(any("backend-queue-gce.yml" in p for p in reader.paths))
        self.assertFalse(any(a.get("action") == "hold" for a in out["rollup_actions"]))

    def test_gce_names_match_the_breakers(self):
        for name in (
            "GCE_WORKFLOW",
            "GCE_WATCHDOG",
            "GCE_MARKER_STEP",
            "GCE_TITLE",
            "GCE_SHARD_PREFIX",
        ):
            self.assertEqual(getattr(train, name), getattr(train.devflow_tick, name), name)

    def test_chose_gce_is_the_breakers_rule(self):
        def watchdog(conclusion="success", marker="success", steps=True):
            job = {"name": "backend / GCE shards", "conclusion": conclusion}
            if steps:
                job["steps"] = [
                    {"name": "Shards run on the GCE pool", "conclusion": marker}
                ]
            return job

        for jobs in (
            [watchdog()],
            [watchdog(marker="skipped")],
            [watchdog("failure", "skipped")],
            [watchdog("skipped", "skipped")],
            [watchdog(steps=False)],
            [watchdog(), watchdog()],
            [],
        ):
            with self.subTest(jobs=jobs):
                self.assertEqual(train.chose_gce(jobs), train.devflow_tick.routed_to_gce(jobs))
        self.assertTrue(train.chose_gce([watchdog()]))
        self.assertFalse(train.chose_gce([watchdog(marker="skipped")]))


class WakeAfterBaseRed(unittest.TestCase):
    """B10: the live loop is the heartbeat. It runs dev's copy only (a push
    or a dispatch on dev), keeps ticking while paused or idle, and hands over
    to the next run on dev when it ends."""

    def test_a_paused_loop_keeps_ticking_and_batches_once_it_closes(self):
        from unittest import mock

        clock, ticks = [0.0], []

        class Reader(RedReader):
            def __init__(self, token, repo):
                super().__init__(data([pr_node(1)]), [])

            def file_text(self, path):
                return None

            def required_checks(self):
                return REQUIRED

            def base_red(self):
                # Open for 12 ticks of 90 s: 18 min, past the 10 min idle stop.
                return [100] if len(ticks) < 12 else []

        real_tick = train.tick

        def tick(*args):
            ticks.append(real_tick(*args))
            return ticks[-1]

        def sleep(seconds):
            clock[0] += seconds

        with (
            mock.patch.dict(
                "os.environ", {"REPO": "o/r", "GH_TOKEN": "t", "DEVFLOW_TRAIN_MIN_BATCH": "1"}, clear=True
            ),
            mock.patch.object(train, "GitHub", Reader),
            mock.patch.object(train, "tick", tick),
            mock.patch.object(train.time, "monotonic", lambda: clock[0]),
            mock.patch.object(train.time, "sleep", sleep),
            mock.patch("sys.stdout"),
        ):
            rc = train.run_cmd(train.parse_args(["tick", "--loop-minutes", "30"]))
        self.assertEqual(rc, 0)
        self.assertGreater(len(ticks), 12, "the paused loop kept ticking")
        self.assertEqual(
            {(tuple(t["paused_by"]), str(t["batches"])) for t in ticks[:12]},
            {((100,), "[]")},
        )
        self.assertEqual(ticks[12]["batches"], [[1]], "batches on the first clear tick")

    def test_only_dev_code_runs_the_live_loop_and_it_hands_over_on_dev(self):
        text = (SCRIPTS.parent / "workflows" / "devflow-train.yml").read_text()
        triggers = text.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
        push = triggers.split("  push:\n", 1)[1].split("\n  pull_request:\n", 1)[0]
        self.assertEqual(push.strip(), "branches: [dev]", "no path filter on the push")
        # These run main's copy (or the pull request's): never the live job.
        for event in ("issues:", "schedule:", "pull_request_target:", "pull_request_review:", "workflow_run:"):
            self.assertNotIn(event, triggers)
        self.assertIn("workflow_dispatch:", triggers)
        live = text.split("\n  live:\n", 1)[1].split("\n  approve:\n", 1)[0]
        cond = live.split("if: >-", 1)[1].split("runs-on:", 1)[0]
        self.assertIn("github.ref == 'refs/heads/dev'", cond)
        self.assertIn("github.event_name == 'push'", cond)
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.rollup == ''", cond)
        self.assertNotIn("pull_request", cond)
        self.assertIn("group: devflow-train-dev", live)
        self.assertIn("cancel-in-progress: false", live, "a newer run waits its turn")
        self.assertIn("gh workflow run devflow-train.yml --repo \"$REPO\" --ref dev", live)
        self.assertIn("actions: write", live)

    def test_the_plan_job_runs_only_for_the_trains_own_labels(self):
        # B11: the labeller labels most pull requests; those start nothing.
        text = (SCRIPTS.parent / "workflows" / "devflow-train.yml").read_text()
        plan = text.split("\n  plan:\n", 1)[1].split("\n  live:\n", 1)[0]
        cond = plan.split("if: >-", 1)[1].split("runs-on:", 1)[0]
        labels = json.loads(re.search(r"fromJSON\('(\[[^']*\])'\)", cond)[1])
        # Nothing the train does to a rollup starts it: its check would sit
        # on the rollup head (decision 2, 7 Dec).
        self.assertEqual(
            set(labels),
            {train.HOLD_LABEL, train.RED_LABEL, train.CONFLICT_LABEL,
             train.STALE_LABEL, train.CLASH_LABEL, "needs-human"},
        )
        self.assertIn("github.event.label.name", cond)
        self.assertNotIn("dequeued", text)
        self.assertNotIn("devflow:rollup", cond)


class Adoption(unittest.TestCase):
    """Decision 3 (7 Dec): approved, green pull requests their authors
    enqueued alone ride rollups, back of the queue first."""

    BACK = list(range(113, 121))  # positions 13..20: behind one more build round

    def payload(self, extra=(), adopted=(), build=6):
        normal = [pr_node(n) for n in (1, 2, 3)]
        queued = [pr_node(n, isInMergeQueue=True) for n in range(107, 121)]
        payload = data(normal + queued + list(extra))
        entries = [(p, "AWAITING_CHECKS") for p in range(1, 7)] + [(p, "QUEUED") for p in range(7, 21)]
        payload["repository"]["mergeQueue"] = {
            "configuration": {"mergeMethod": "MERGE", "maximumEntriesToBuild": build},
            "entries": {
                "nodes": [
                    {"position": p, "state": s, "jump": False, "solo": False,
                     "pullRequest": {"number": 100 + p, "files": {"nodes": []}}}
                    for p, s in entries
                ]
            },
        }
        return payload

    def config(self, **over):
        return cfg(**{"adopt_queued": True, "max_adopt": 2, "min_batch": 3, **over})

    def test_defaults(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {}, clear=True):
            c = train.Config()
            self.assertEqual((c.adopt_queued, c.max_adopt), (False, 12))
        for value, on in (("true", True), ("1", False), ("TRUE", False), ("false", False)):
            with mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_ADOPT_QUEUED": value}):
                self.assertEqual(train.Config().adopt_queued, on, value)

    def test_only_queued_entries_far_from_the_head_back_first(self):
        repo = self.payload()["repository"]
        self.assertEqual([n for n, _ in train.adoptable(repo)], list(range(120, 112, -1)))
        nodes = repo["mergeQueue"]["entries"]["nodes"]
        nodes[19]["jump"] = True  # position 20
        nodes[18]["solo"] = True  # position 19
        nodes[8]["state"] = "LOCKED"  # position 9: the busy zone ends at 9, the floor is 15
        self.assertEqual([n for n, _ in train.adoptable(repo)], [118, 117, 116])
        repo["mergeQueue"]["configuration"]["maximumEntriesToBuild"] = None
        self.assertEqual(train.adoptable(repo), [], "unknown build size: none")

    def test_plan_adopts_into_batches_and_respects_holds(self):
        held = pr_node(120, isInMergeQueue=True, labels=(train.HOLD_LABEL,))
        once = pr_node(119, isInMergeQueue=True)
        once["comments"]["nodes"] = [
            comment_by_train(f"<!-- devflow-train:adopted pr=119 sha={sha(119)} -->")
        ]
        payload = self.payload()
        nodes = payload["repository"]["admitted"]["nodes"]
        nodes[:] = [n for n in nodes if n["number"] not in (119, 120)] + [held, once]
        out = train.plan(payload, REQUIRED, self.config())
        self.assertEqual(out["batches"], [[1, 2, 3, 118, 117]])
        self.assertEqual([(a["pr"], a["position"], a["queue"]) for a in out["adopt"]], [(118, 18, 20), (117, 17, 20)])
        self.assertNotIn(118, out["excluded"])
        self.assertIn("train:hold", out["excluded"][120])
        self.assertEqual(out["excluded"][119], "already in the merge queue", "adopted once per head")
        self.assertEqual(out["excluded"][113], "already in the merge queue", "over the per-tick cap")
        off = train.plan(self.payload(), REQUIRED, self.config(adopt_queued=False))
        self.assertEqual((off["batches"], off["adopt"]), ([[1, 2, 3]], []))
        self.assertIn("off", off["adoption"])

    @staticmethod
    def spy(included=None, conflicts=(), opened=None):
        """A Live whose open_rollup opens #80 with `included` (default: all)."""

        class Spy(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                if opened is not None:
                    opened.append([m["number"] for m in members])
                return {
                    "opened": 80,
                    "id": "PR_80",
                    "branch": "chore/devflow-train-r80",
                    "conflicts": list(conflicts),
                    "included": included or [m["number"] for m in members],
                }

        return Spy

    @staticmethod
    def names(app):
        return [(c[1], c[2]["id"]) for c in app.calls if c[0] == "GRAPHQL"]

    def test_unknown_mergeability_is_adopted_and_conflicting_is_not(self):
        # GitHub stops working out mergeability for a queued pull request
        # once dev moves (127 of 128 queued entries were UNKNOWN, 7 Dec).
        payload = self.payload()
        nodes = payload["repository"]["admitted"]["nodes"]
        nodes[:] = [n for n in nodes if n["number"] not in (119, 120)] + [
            pr_node(120, isInMergeQueue=True, mergeable="UNKNOWN"),
            pr_node(119, isInMergeQueue=True, mergeable="CONFLICTING"),
            pr_node(4, mergeable="UNKNOWN"),
        ]
        out = train.plan(payload, REQUIRED, self.config())
        self.assertEqual([a["pr"] for a in out["adopt"]], [120, 118])
        self.assertEqual(out["excluded"][119], "already in the merge queue")
        self.assertEqual(out["excluded"][4], "mergeability not known yet (UNKNOWN)", "intake keeps its rule")
        self.assertEqual(train.GitHub.adoption_window(payload, REQUIRED, self.config()), {120, 118})

    def test_an_adoptee_with_a_migration_clash_is_not_adopted(self):
        payload = self.payload()
        nodes = payload["repository"]["admitted"]["nodes"]
        nodes[:] = [n for n in nodes if n["number"] != 120] + [
            pr_node(120, isInMergeQueue=True, files=(("futureagi/tracer/migrations/0147_mine.py", "ADDED"),))
        ]
        payload["dev_migrations"] = {"futureagi/tracer": ["0147_theirs.py"]}
        out = train.plan(payload, REQUIRED, self.config())
        self.assertEqual([a["pr"] for a in out["adopt"]], [119, 118])

    def test_a_conflict_while_building_leaves_an_adoptee_queued_with_no_label(self):
        def merge(body):
            if body["head"] == sha(120):
                return 409, {"message": "Merge conflict"}
            return 201, signed_merge("c" + body["head"][-2:])

        app = FakeGitHub({
            ("GET", "repos/o/r/branches/dev"): (200, {"commit": {"sha": DEV}}),
            ("POST", "repos/o/r/merges"): merge,
            ("POST", "repos/o/r/pulls"): (201, {"number": 80, "node_id": "PR_80", "head": {"sha": "c77"}}),
        })
        live = train.Live("o/r", app, Queued([120, 119]), self.config())
        out = train.plan(self.payload(), REQUIRED, self.config())
        train.execute(out, live, {})
        writes_on_120 = [c for c in app.calls if "/issues/120/" in c[1]]
        self.assertEqual(writes_on_120, [], "no train:conflict, no comment on a queued pull request")
        self.assertEqual(self.names(app), [("dequeuePullRequest", "PR_119")], "120 stays in the queue")
        self.assertEqual(out["adopt"][0]["done"], "left in the queue: it conflicts with dev or its batch")
        self.assertEqual(out["adopt"][1]["done"], "rollup #80")
        self.assertEqual(live.adopt_conflicts, {120: (sha(120), DEV)})
        # Not tried again on this head and dev; tried again once either moves.
        nxt = self.payload()
        nxt["adopt_conflicts"] = dict(live.adopt_conflicts)
        self.assertNotIn(120, [a["pr"] for a in train.plan(nxt, REQUIRED, self.config())["adopt"]])
        self.assertNotIn(120, train.GitHub.adoption_window(nxt, REQUIRED, self.config()))
        nxt["repository"]["dev"]["target"]["oid"] = sha(9001)
        self.assertIn(120, [a["pr"] for a in train.plan(nxt, REQUIRED, self.config())["adopt"]])

    def test_a_kill_after_the_rollup_opens_leaves_every_adoptee_queued(self):
        # A workflow cancel kills the script with no finally. Built first,
        # dequeued after: the rollup holds members that are still queued.
        class Killed(Queued):
            def graphql(self, query, **variables):
                if any(c[0] == "GRAPHQL" for c in self.calls):
                    raise KeyboardInterrupt("cancelled")
                return super().graphql(query, **variables)

        opened = []
        app = FakeGitHub({})
        out = train.plan(self.payload(), REQUIRED, self.config())
        with self.assertRaises(KeyboardInterrupt):
            train.execute(out, self.spy(opened=opened)("o/r", app, Killed([120, 119]), self.config()), {})
        self.assertEqual(opened, [[1, 2, 3, 120, 119]])
        self.assertEqual(self.names(app), [], "nothing dequeued")
        self.assertFalse([c for c in app.calls if c[0] != "GET"], "no write after the rollup")
        # The next tick finishes dequeueing the adoptable queued members in
        # place instead of closing and wasting rollup #80; when a member is not
        # adoptable (e.g., adoption off or at the front of the queue), the
        # rollup still closes cleanly with no train:stale on queued members.
        nxt = self.payload()
        nxt["repository"]["rollups"]["nodes"] = [
            rollup_node(80, [(n, sha(n)) for n in (1, 2, 3, 120, 119)])
        ]
        planned = train.plan(nxt, REQUIRED, self.config())
        act = planned["rollup_actions"][0]
        self.assertEqual(act["action"], "enqueue")
        self.assertEqual(sorted(e["pr"] for e in act["dequeue_members"]), [119, 120])
        app = FakeGitHub({})
        train.execute({**planned, "batches": [], "adopt": []}, train.Live("o/r", app, Queued([120, 119]), self.config()), {})
        self.assertEqual(
            self.names(app),
            [
                ("dequeuePullRequest", "PR_120"),
                ("dequeuePullRequest", "PR_119"),
                ("enqueuePullRequest", "PR_80"),
            ],
        )
        # With adoption off, the queued members drop and #80 closes with no label.
        off_plan = train.plan(nxt, REQUIRED, cfg(adopt_queued=False))
        off_act = off_plan["rollup_actions"][0]
        self.assertEqual((off_act["action"], sorted(off_act["drop"])), ("rebuild", [119, 120]))
        app = FakeGitHub({})
        train.execute({**off_plan, "batches": [], "adopt": []}, train.Live("o/r", app, Queued([]), cfg(adopt_queued=False)), {})
        self.assertIn(("PATCH", "repos/o/r/pulls/80", {"state": "closed"}), app.calls)
        self.assertFalse([c for c in app.calls if "/labels" in c[1]], "no train:stale on a queued member")
        self.assertEqual([a["pr"] for a in train.plan(self.payload(), REQUIRED, self.config())["adopt"]], [120, 119])

    def test_a_refused_dequeue_gives_back_the_taken_then_closes_the_rollup(self):
        # Fails if the rollup closes before the taken one is back in the
        # queue, or if a refusal stops the tick.
        class Refused(FakeGitHub):
            def graphql(self, query, **variables):
                super().graphql(query, **variables)
                if "dequeuePullRequest" in query and variables["id"] == "PR_119":
                    raise RuntimeError("Resource not accessible by integration")
                return {}

        app = Refused({})
        out = train.plan(self.payload(), REQUIRED, self.config())
        live = self.spy()("o/r", app, Queued([120, 119]), self.config())
        train.execute(out, live, {})
        self.assertEqual(
            self.names(app),
            [("dequeuePullRequest", "PR_120"), ("dequeuePullRequest", "PR_119"), ("enqueuePullRequest", "PR_120")],
        )
        enqueue = app.calls.index(("GRAPHQL", "enqueuePullRequest", {"id": "PR_120", "head": sha(120)}))
        close = app.calls.index(("PATCH", "repos/o/r/pulls/80", {"state": "closed"}))
        self.assertLess(enqueue, close, "back in the queue before the rollup closes")
        self.assertTrue(out["adopt"][0]["done"].startswith("given back: #119 of its batch"))
        self.assertEqual(out["adopt"][1]["done"], "left in the queue")
        self.assertIn("refused", live.adoption_paused())
        # The next ticks plan as with adoption off.
        paused = self.payload()
        paused["adopt_paused"] = live.adoption_paused()
        nxt = train.plan(paused, REQUIRED, self.config())
        off = train.plan(self.payload(), REQUIRED, self.config(adopt_queued=False))
        self.assertEqual((nxt["batches"], nxt["solo"], nxt["adopt"]), (off["batches"], off["solo"], []))
        self.assertTrue(nxt["adoption"].startswith("paused: dequeue of #119 refused"))
        self.assertEqual(train.GitHub.adoption_window(paused, REQUIRED, self.config()), set())

    def test_a_network_error_in_a_dequeue_never_strands_a_pull_request(self):
        class TimesOut(FakeGitHub):
            def graphql(self, query, **variables):
                super().graphql(query, **variables)
                if "dequeuePullRequest" in query and variables["id"] == "PR_119":
                    raise TimeoutError("The read operation timed out")
                return {}

        both = [120, 119]
        cases = {
            # 119's state after the timeout: still queued, dequeued, unknown.
            "still queued": ([both, both, both], ["PR_120"], True),
            "dequeued after all": ([both, both, [120]], ["PR_120", "PR_119"], True),
            "not read": ([both, both, OSError("reset")], [], False),
        }
        for name, (answers, given_back, closed) in cases.items():
            with self.subTest(name):
                app = TimesOut({})
                out = train.plan(self.payload(), REQUIRED, self.config())
                live = self.spy()("o/r", app, Reads(*answers), self.config())
                train.execute(out, live, {})
                self.assertEqual([i for n, i in self.names(app) if n == "enqueuePullRequest"], given_back)
                self.assertEqual(("PATCH", "repos/o/r/pulls/80", {"state": "closed"}) in app.calls, closed)
                self.assertIn("dequeue of #119 failed", live.adoption_paused())
                if not closed:  # the rollup stays open: 120 rides it, 119 waits for the stale rule
                    self.assertEqual(out["adopt"][0]["done"], "rollup #80")
                    self.assertIn("devflow-train:adopted pr=120", str(app.calls))
                    self.assertTrue(out["adopt"][1]["done"].startswith("dequeue not confirmed"))

    def test_an_adoptee_that_left_the_queue_while_building_closes_the_rollup(self):
        # The queue is read again after the build. One adoptee left it (or
        # moved) meanwhile, first or last: nothing is dequeued, so the other
        # keeps its place, and the rollup closes.
        gone = "not taken: it left the queue or moved while the rollup was built"
        for still, done in (([119], [gone, "left in the queue"]), ([120], ["left in the queue", gone])):
            with self.subTest(still=still):
                app = FakeGitHub({})
                out = train.plan(self.payload(), REQUIRED, self.config())
                train.execute(out, self.spy()("o/r", app, Reads([120, 119], still), self.config()), {})
                self.assertEqual(self.names(app), [])
                self.assertIn(("PATCH", "repos/o/r/pulls/80", {"state": "closed"}), app.calls)
                self.assertEqual([a["done"] for a in out["adopt"]], done)

    def test_a_network_error_reading_the_queue_still_opens_the_batch(self):
        opened = []
        app = FakeGitHub({})
        out = train.plan(self.payload(), REQUIRED, self.config())
        train.execute(out, self.spy(opened=opened)("o/r", app, Reads(OSError("reset")), self.config()), {})
        self.assertEqual(opened, [[1, 2, 3]])
        self.assertEqual(self.names(app), [])
        self.assertEqual([a["done"] for a in out["adopt"]], ["left in the queue"] * 2)

    def test_a_failed_give_back_keeps_the_rollup_open(self):
        # #120 is out of the queue and its enqueue fails: closing the rollup
        # would leave it in neither place.
        class Stuck(FakeGitHub):
            def graphql(self, query, **variables):
                super().graphql(query, **variables)
                if "dequeuePullRequest" in query and variables["id"] == "PR_119":
                    raise RuntimeError("Resource not accessible by integration")
                if "enqueuePullRequest" in query:
                    raise RuntimeError("Something went wrong")
                return {}

        app = Stuck({})
        out = train.plan(self.payload(), REQUIRED, self.config())
        train.execute(out, self.spy()("o/r", app, Queued([120, 119]), self.config()), {})
        self.assertIn(("enqueuePullRequest", "PR_120"), self.names(app))
        self.assertFalse([c for c in app.calls if c[0] == "PATCH" and c[1] == "repos/o/r/pulls/80"])
        self.assertEqual(out["adopt"][0]["done"], "rollup #80: could not enqueue it again")
        self.assertEqual(out["adopt"][1]["done"], "left in the queue")

    def test_tick_hands_the_loops_conflict_memory_to_the_plan(self):
        # Without it the live loop would pick a conflicting adoptee every tick.
        app = RedReader(self.payload(), [("graphql", {"data": {}}), ("repos/o/r/issues/", {})])
        live = self.spy()("o/r", app, Queued([120, 119]), self.config())
        live.adopt_conflicts[120] = (sha(120), DEV)
        out = train.tick(RedReader(self.payload(), []), REQUIRED, self.config(), live)
        self.assertEqual([a["pr"] for a in out["adopt"]], [119, 118])

    def test_give_back_survives_a_network_error(self):
        class Down(FakeGitHub):
            def graphql(self, query, **variables):
                raise ConnectionResetError("reset by peer")

            def request(self, method, path, body=None, raw=False):
                raise TimeoutError("timed out")

        entry = {"pr": 120, "id": "PR_120", "head_sha": sha(120)}
        train.Live("o/r", Down({}), FakeGitHub({}), self.config()).give_back(entry, "a test")

    def test_a_dequeued_pull_request_rides_or_stays_in_the_queue(self):
        out = train.plan(self.payload(), REQUIRED, self.config())
        app = FakeGitHub({})
        Spy = self.spy(included=[1, 2, 3, 119], conflicts=[120])
        train.execute(out, Spy("o/r", app, Queued([120, 119]), self.config()), {})
        self.assertEqual(self.names(app), [("dequeuePullRequest", "PR_119")])
        comments = {c[1]: c[2]["body"] for c in app.calls if c[0] == "POST" and c[1].endswith("/comments")}
        self.assertIn("rollup #80", comments["repos/o/r/issues/119/comments"])
        self.assertIn(f"devflow-train:adopted pr=119 sha={sha(119)}", comments["repos/o/r/issues/119/comments"])
        self.assertNotIn("repos/o/r/issues/120/comments", comments)
        self.assertEqual(out["adopt"][0]["done"], "left in the queue: it conflicts with dev or its batch")

        # Building the rollup fails: nothing was taken out of the queue.
        class Broken(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                raise RuntimeError("merge is not signed")

        app = FakeGitHub({})
        with self.assertRaisesRegex(RuntimeError, "not signed"):
            train.execute(train.plan(self.payload(), REQUIRED, self.config()),
                          Broken("o/r", app, Queued([120, 119]), self.config()), {})
        self.assertEqual(self.names(app), [])

    def test_an_entry_that_moved_since_the_read_is_left_alone(self):
        out = train.plan(self.payload(), REQUIRED, self.config())
        app = FakeGitHub({})

        class Spy(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                return {"opened": 80, "conflicts": [], "included": [m["number"] for m in members]}

        train.execute(out, Spy("o/r", app, Queued([120]), self.config()), {})
        dequeued = [c[2]["id"] for c in app.calls if c[:2] == ("GRAPHQL", "dequeuePullRequest")]
        self.assertEqual(dequeued, ["PR_120"])

    def test_checks_are_read_for_at_most_the_cap_and_never_with_every_slot_building(self):
        payload = self.payload()
        self.assertEqual(train.GitHub.adoption_window(payload, REQUIRED, self.config()), {120, 119})
        busy = [without_person(rollup_node(70 + i, [(10 + i, sha(10 + i))])) for i in range(4)]
        payload["repository"]["rollups"]["nodes"] = busy
        self.assertEqual(train.GitHub.adoption_window(payload, REQUIRED, self.config()), set())
        self.assertEqual(train.GitHub.adoption_window(self.payload(), REQUIRED, self.config(adopt_queued=False)), set())


class Queued(FakeGitHub):
    """A reader whose GraphQL says these pull requests are still QUEUED at their head."""

    def __init__(self, numbers):
        super().__init__({})
        self.numbers = numbers

    def graphql(self, query, **variables):
        super().graphql(query, **variables)
        return {
            "repository": {
                f"pr{n}": {"number": n, "headRefOid": sha(n), "mergeQueueEntry": {"state": "QUEUED"}}
                for n in self.numbers
            }
        }


class Reads(FakeGitHub):
    """A reader whose still_queued answers in turn: the QUEUED numbers, or an error."""

    def __init__(self, *answers):
        super().__init__({})
        self.answers = list(answers)

    def graphql(self, query, **variables):
        super().graphql(query, **variables)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return {"repository": {
            f"pr{n}": {"number": n, "headRefOid": sha(n), "mergeQueueEntry": {"state": "QUEUED"}}
            for n in answer
        }}


class StuckQueue(unittest.TestCase):
    """7 Dec 2026: two entries whose runs ended startup_failure never reported
    their checks, and the queue sat 3 h 52 min until a person removed them."""

    NOW = train.iso_seconds("2026-12-07T23:00:00Z")
    SLACK = {"DEVFLOW_HEARTBEAT": "live", "SLACK_WEBHOOK_URL": "https://hooks.example/x"}

    def plan(self, minutes, state="AWAITING_CHECKS"):
        """An entry whose group's CI started `minutes` ago."""
        payload = data(now=self.NOW)
        payload["repository"]["mergeQueue"]["entries"]["nodes"] = [
            {"state": state, "headCommit": {"oid": sha(800), "committedDate": "2026-12-07T10:00:00Z"},
             "pullRequest": {"number": 6449}},
            # Not built yet: GitHub gives no group commit.
            {"state": "QUEUED", "headCommit": None, "pullRequest": {"number": 7262}},
        ]
        payload["ci_started"] = {sha(800): self.NOW - minutes * 60}
        return train.plan(payload, REQUIRED, cfg())

    def read(self, runs, committed_min_ago=120, entries=1):
        """attach_ci_starts over a queue whose group commits are old, with the
        runs API answering `runs` (created_at strings)."""
        made = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.NOW - committed_min_ago * 60))
        payload = data(now=self.NOW)
        payload["repository"]["mergeQueue"]["entries"]["nodes"] = [
            {"state": "AWAITING_CHECKS", "headCommit": {"oid": sha(800 + i), "committedDate": made},
             "pullRequest": {"number": 6449 + i}}
            for i in range(entries)
        ] + [{"state": "QUEUED", "headCommit": None, "pullRequest": {"number": 9}}]
        reader = train.GitHub("t", "o/r")
        reader.call = mock.Mock(return_value={"workflow_runs": [{"created_at": t} for t in runs]})
        reader.attach_ci_starts(payload, self.NOW)
        return payload, reader

    def alerts(self, payload):
        return train.plan(payload, REQUIRED, cfg())["stuck"]

    def ago(self, minutes):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.NOW - minutes * 60))

    def test_an_old_group_commit_whose_ci_started_50_min_ago_does_not_alert(self):
        # 8 Dec 2026, #7433: commit made 2 h before, runs created 50 min before.
        payload, _ = self.read([self.ago(50)])
        self.assertEqual(self.alerts(payload), [])

    def test_ci_started_95_min_ago_alerts_from_the_earliest_run(self):
        payload, _ = self.read([self.ago(40), self.ago(95)], committed_min_ago=200)
        self.assertEqual(self.alerts(payload), [{"pr": 6449, "oid": sha(800), "minutes": 95}])

    def test_no_run_on_the_group_commit_does_not_alert(self):
        payload, _ = self.read([])
        self.assertEqual(payload["ci_started"], {sha(800): None})
        self.assertEqual(self.alerts(payload), [])

    def test_one_read_per_old_building_commit_and_none_for_a_young_one(self):
        _, reader = self.read([], entries=3)
        self.assertEqual(reader.call.call_count, 3)
        _, reader = self.read([], committed_min_ago=30, entries=3)
        reader.call.assert_not_called()
        payload, reader = self.read([])
        nodes = payload["repository"]["mergeQueue"]["entries"]["nodes"]
        nodes.append(dict(nodes[0]))
        reader.call.reset_mock()
        reader.attach_ci_starts(payload, self.NOW)
        self.assertEqual(reader.call.call_count, 1, "the same commit is read once")

    def test_a_failed_read_never_alerts(self):
        payload, reader = self.read([])
        reader.call = mock.Mock(side_effect=RuntimeError("502"))
        with mock.patch("builtins.print"):
            reader.attach_ci_starts(payload, self.NOW)
        self.assertEqual(payload["ci_started"], {sha(800): None})
        self.assertEqual(self.alerts(payload), [])

    def test_95_min_alerts_once_and_30_min_does_not(self):
        out = self.plan(95)
        self.assertEqual(out["stuck"], [{"pr": 6449, "oid": sha(800), "minutes": 95}])
        self.assertEqual(self.plan(30)["stuck"], [])
        self.assertEqual(self.plan(95, "MERGEABLE")["stuck"], [], "only an entry waiting for its checks")
        self.assertIn("#6449 has waited 95 min", train.summary({**out, "mode": "dark"}))
        live = train.Live("o/r", FakeGitHub({}), FakeGitHub({}), cfg())
        with mock.patch.dict(os.environ, self.SLACK), mock.patch.object(train, "post_slack") as post:
            train.execute(self.plan(30), live, {})
            train.execute(out, live, {})
            train.execute(self.plan(97), live, {})
        self.assertEqual(post.call_count, 1, "once per entry")
        url, text = post.call_args.args
        self.assertEqual(url, self.SLACK["SLACK_WEBHOOK_URL"])
        self.assertIn("#6449 has waited 95 min", text)
        self.assertIn("https://github.com/o/r/pull/6449", text)
        # Without DEVFLOW_HEARTBEAT=live: no post.
        with mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": "x"}), mock.patch.object(train, "post_slack") as post:
            train.execute(out, train.Live("o/r", FakeGitHub({}), FakeGitHub({}), cfg()), {})
        post.assert_not_called()

    def test_a_failed_post_only_warns(self):
        live = train.Live("o/r", FakeGitHub({}), FakeGitHub({}), cfg())
        with (
            mock.patch.dict(os.environ, self.SLACK),
            mock.patch.object(train, "post_slack", side_effect=OSError("slack is down")),
            mock.patch("builtins.print") as printed,
        ):
            train.execute(self.plan(95), live, {})
        self.assertTrue(any("stuck alert #6449 not posted" in c.args[0] for c in printed.call_args_list))
        # A broken HTTP answer is not an OSError: it must not stop the loop either.
        live = train.Live("o/r", FakeGitHub({}), FakeGitHub({}), cfg())
        with (
            mock.patch.dict(os.environ, self.SLACK),
            mock.patch.object(train, "post_slack", side_effect=train.http.client.IncompleteRead(b"")),
            mock.patch("builtins.print"),
        ):
            train.execute(self.plan(95), live, {})

    def test_the_queue_query_reads_the_group_commit(self):
        self.assertIn("headCommit { oid committedDate }", train.queue_query())


class ReviewFixes(unittest.TestCase):
    """Each test fails without its fix (review items 3, 4b, 5, 6, 8d)."""

    MEMBERS = [(1, sha(1)), (2, sha(2))]

    def plan(self, admitted, rollups=(), **kw):
        return train.plan(data(admitted, rollups), REQUIRED, kw.pop("config", cfg()), **kw)

    def action(self, rollup, admitted=None, **kw):
        admitted = admitted if admitted is not None else [pr_node(1), pr_node(2)]
        return self.plan(admitted, [rollup], **kw)["rollup_actions"][0]

    # 6a: red non-required checks count
    def test_a_red_check_that_is_not_required_excludes_a_member(self):
        node = pr_node(1)
        node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
        self.assertEqual(train.exclusion(view(node), cfg(), {}), "checks not green: all checks=FAILURE")
        node["commits"] = {"nodes": []}
        self.assertEqual(train.exclusion(view(node), cfg(), {}), "checks not green: all checks=none")

    def test_a_red_check_that_is_not_required_makes_a_rollup_wait(self):
        # B7: only a required check splits or blames a member. Unread (no
        # red_outside_required for its head), the rollup waits.
        rollup = rollup_node(70, self.MEMBERS)
        rollup["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
        self.assertIsNone(train.red_signal(train.rollup_view(rollup, cfg(), REQUIRED)))
        act = self.action(rollup, failures={70: "red"})
        self.assertEqual(act["action"], "wait")
        self.assertIn("not required", act["why"])

    NOW = train.iso_seconds("2026-12-07T12:00:00Z")

    def red_rollup(self, approved=True, **manifest):
        node = rollup_node(70, self.MEMBERS)
        node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
        body = train.parse_manifest(node["body"])
        node["body"] = train.render_manifest({**body, **manifest})
        return node if approved else without_person(node)

    def nonrequired(self, node, red):
        payload = data([pr_node(1), pr_node(2)], [node], now=self.NOW)
        payload["nonrequired_red"] = {70: red}
        return train.plan(payload, REQUIRED, cfg())

    @staticmethod
    def red(failed=({"id": 501, "name": "Frontend CI"},), own_red=False, running=False):
        return {
            "failed": list(failed),
            "running": running,
            "own_red": own_red,
            "checks": ["Frontend CI / Frontend Develop Pass"] if failed else [],
        }

    def test_a_red_check_that_is_not_required_enqueues_in_the_same_tick_with_one_alert(self):
        # 7 Dec 2026: a re-run of such a check was red again 21 times of 21,
        # and the re-run plus the 30 min grace held rollups a median 80 min.
        # Fails if the rollup waits or re-runs anything.
        first = self.nonrequired(self.red_rollup(), self.red())
        act = first["rollup_actions"][0]
        self.assertEqual(
            (act["action"], act["nonrequired_alert"]),
            ("enqueue", "Frontend CI / Frontend Develop Pass"),
        )
        self.assertEqual(act["why"], "a check that is not required is red: Frontend CI / Frontend Develop Pass")
        self.assertNotIn("retry_nonrequired", act)
        self.assertIn("Rollup #70: enqueue", train.summary({**first, "mode": "dark"}))
        self.assertIn("Frontend CI / Frontend Develop Pass", train.summary({**first, "mode": "dark"}))
        # Still running another non-required workflow: enqueues immediately with
        # the already-failed non-required check named (never stalls behind it).
        running = self.nonrequired(self.red_rollup(), self.red(running=True))["rollup_actions"][0]
        self.assertEqual(
            (running["action"], running["nonrequired_alert"]),
            ("enqueue", "Frontend CI / Frontend Develop Pass"),
        )
        unapproved = self.nonrequired(self.red_rollup(approved=False), self.red())["rollup_actions"][0]
        self.assertEqual(unapproved, {"action": "wait", "why": "an approval of the rollup head", "rollup": 70})
        again = self.nonrequired(self.red_rollup(nonrequired_alerted=True), self.red())["rollup_actions"][0]
        self.assertEqual(again["action"], "enqueue")
        self.assertNotIn("nonrequired_alert", again, "one alert per rollup")
        # A required red still splits: only a check GitHub does not require goes in red.
        red_required = self.red_rollup()
        red_required["_check_runs"] = green()[:2] + [run("Python Lint Pass", conclusion="FAILURE")]
        self.assertNotEqual(self.nonrequired(red_required, self.red())["rollup_actions"][0]["action"], "enqueue")

    def test_the_trains_own_plan_run_never_holds_a_rollup(self):
        own_only = self.red(failed=(), own_red=True)
        act = self.nonrequired(self.red_rollup(), own_only)["rollup_actions"][0]
        self.assertEqual(act, {"action": "enqueue", "rollup": 70})
        runs = [
            {"id": 1, "workflow_id": 9, "event": "pull_request", "path": ".github/workflows/devflow-train.yml",
             "status": "completed", "conclusion": "failure", "created_at": "2026-12-07T10:00:00Z",
             "updated_at": "2026-12-07T10:01:00Z"},
            {"id": 2, "workflow_id": 7, "event": "pull_request", "path": ".github/workflows/frontend.yml",
             "status": "completed", "conclusion": "failure", "created_at": "2026-12-07T09:00:00Z",
             "updated_at": "2026-12-07T09:30:00Z"},
            # A newer run of the same workflow passed: the old red is gone.
            {"id": 3, "workflow_id": 7, "event": "pull_request", "path": ".github/workflows/frontend.yml",
             "status": "completed", "conclusion": "success", "created_at": "2026-12-07T10:00:00Z",
             "updated_at": "2026-12-07T10:40:00Z"},
            {"id": 4, "workflow_id": 8, "event": "pull_request", "path": ".github/workflows/go.yml",
             "status": "completed", "conclusion": "timed_out", "created_at": "2026-12-07T10:00:00Z",
             "updated_at": "2026-12-07T10:50:00Z"},
        ]
        red = train.red_outside_required(runs)
        self.assertEqual(([r["id"] for r in red["failed"]], red["own_red"], red["running"]), ([4], True, False))

        class Reader(train.GitHub):
            def call(self, method, path, body=None, ok=(200, 201, 204)):
                if "/jobs" in path:
                    return {"jobs": [{"name": "build", "conclusion": "timed_out"},
                                     {"name": "lint", "conclusion": "success"}]}
                linked = [
                    dict(r, name=f"wf{r['id']}", pull_requests=[{"number": 70}])
                    for r in runs
                ]
                fork_green = dict(
                    linked[-1],
                    id=5,
                    created_at="2026-12-07T12:00:00Z",
                    conclusion="success",
                    head_repository={"full_name": "fork/r"},
                    pull_requests=[{"number": 17}],
                )
                return {"workflow_runs": [fork_green, *linked]}

        red = Reader("t", "o/r").red_outside_required(sha(70), 70)
        self.assertEqual(red["checks"], ["wf4 / build"])

    def test_execute_enqueues_with_one_alert_and_reruns_nothing(self):
        actions, app = FakeGitHub({}), FakeGitHub({})
        first = self.nonrequired(self.red_rollup(), self.red())
        train.execute(first, train.Live("o/r", app, actions, cfg()), {})
        self.assertEqual(actions.calls, [], "no re-run")
        self.assertIn(("GRAPHQL", "enqueuePullRequest", {"id": "PR_70", "head": sha(70)}), app.calls)
        comments = [c[2]["body"] for c in app.calls if c[:2] == ("POST", "repos/o/r/issues/70/comments")]
        self.assertEqual(len(comments), 1)
        self.assertIn("Frontend CI / Frontend Develop Pass", comments[0])
        body = [c[2]["body"] for c in app.calls if c[:2] == ("PATCH", "repos/o/r/pulls/70")][-1]
        self.assertIn('"nonrequired_alerted": true', body)

    # 6b: enqueue with expectedHeadOid once required checks are green (never
    # stalled on a running non-required check)
    def test_enqueue_only_when_approved_and_every_check_is_green(self):
        pending = rollup_node(70, self.MEMBERS, checks=green()[:2] + [run("Python Lint Pass", status="IN_PROGRESS")])
        self.assertEqual(self.action(pending)["action"], "wait")
        other = rollup_node(70, self.MEMBERS)
        other["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "PENDING"
        self.assertEqual(self.action(other)["action"], "enqueue")
        result = self.plan([pr_node(1), pr_node(2)], [rollup_node(70, self.MEMBERS)])
        self.assertEqual(result["rollup_actions"][0]["action"], "enqueue")
        app = FakeGitHub({})
        train.execute(result, train.Live("o/r", app, FakeGitHub({}), cfg()), {})
        self.assertIn(("GRAPHQL", "enqueuePullRequest", {"id": "PR_70", "head": sha(70)}), app.calls)
        live = pathlib.Path(train.__file__).read_text()
        self.assertIn("expectedHeadOid: $head", live)

    # 6d: never plain auto-merge; no queue pauses the train
    def test_no_merge_queue_builds_and_enqueues_nothing(self):
        payload = data([pr_node(1), pr_node(2), pr_node(3)], [rollup_node(70, self.MEMBERS)])
        payload["repository"]["mergeQueue"] = None
        payload["repository"]["admitted"]["nodes"].append(pr_node(4, title='Revert "x"'))
        out = train.plan(payload, REQUIRED, cfg())
        self.assertEqual(out["batches"], [])
        self.assertEqual(out["rollup_actions"][0]["action"], "wait")
        self.assertTrue(out["no_queue"])
        self.assertEqual(out["solo"], [], "with no queue, auto-merge would merge at once")

    def test_a_queue_that_does_not_merge_with_merge_commits_pauses_the_train(self):
        # Members show as merged only when the rollup lands as merge commits.
        for config in ({"mergeMethod": "SQUASH"}, {"mergeMethod": "REBASE"}, None):
            with self.subTest(config=config):
                payload = data([pr_node(1), pr_node(2), pr_node(3)], [rollup_node(70, self.MEMBERS)])
                payload["repository"]["mergeQueue"]["configuration"] = config
                payload["repository"]["admitted"]["nodes"].append(pr_node(4, title='Revert "x"'))
                out = train.plan(payload, REQUIRED, cfg())
                self.assertEqual((out["batches"], out["solo"]), ([], []))
                self.assertEqual(out["rollup_actions"][0]["action"], "wait")
                self.assertIn("paused: not MERGE", train.summary({**out, "mode": "dark"}))
        # GITHUB_TOKEN cannot read it (FORBIDDEN): GitHub.queue_settings reads the rules API.
        self.assertNotIn("configuration", train.queue_query())

    # 6c: a member that turns red after batching is dropped
    def test_a_member_that_turns_red_is_dropped_and_a_running_one_waits(self):
        red = pr_node(1)
        red["_check_runs"] = green()[:2] + [run("Python Lint Pass", "FAILURE")]
        self.assertEqual(self.action(rollup_node(70, self.MEMBERS), [red, pr_node(2)]),
                         {"action": "rebuild", "drop": [1], "rollup": 70})
        verdict = pr_node(1)
        verdict["reviews"]["nodes"][-1] = verdict_review(sha(1), verdict="changes")
        self.assertEqual(self.action(rollup_node(70, self.MEMBERS), [verdict, pr_node(2)])["drop"], [1])
        running = pr_node(1)
        running["_check_runs"] = green()[:2] + [run("Python Lint Pass", status="IN_PROGRESS")]
        self.assertEqual(self.action(rollup_node(70, self.MEMBERS), [running, pr_node(2)])["action"], "enqueue")

    # 6e: members come from the merge commits, never the editable body
    def test_a_member_removed_from_the_body_is_still_monitored(self):
        rollup = rollup_node(70, [(2, sha(2))])
        rollup["_chain"] = list(self.MEMBERS)  # git still has #1
        moved = pr_node(1, head=sha(111))
        self.assertEqual(self.action(rollup, [moved, pr_node(2)]), {"action": "rebuild", "drop": [1], "rollup": 70})
        view_ = train.rollup_view(rollup, cfg(), REQUIRED)
        self.assertEqual([m["pr"] for m in view_["manifest"]["members"]], [1, 2])

    def test_the_chain_is_read_from_git_once_per_head(self):
        commits = {
            sha(70): {"parents": [{"sha": sha(60)}, {"sha": sha(2)}], "commit": {"message": "Merge pull request #2 from o/b"}},
            sha(60): {"parents": [{"sha": sha(9000)}, {"sha": sha(1)}], "commit": {"message": "Merge pull request #1 from o/a"}},
        }
        reads = []

        class Git(train.GitHub):
            def call(self, method, path, body=None, ok=(200, 201, 204)):
                reads.append(path)
                if "/compare/" in path:
                    return {"merge_base_commit": {"sha": sha(9000)}}
                return commits[path.rsplit("/", 1)[1]]

        for c in commits.values():
            c.update(signed_merge("x"), commit={**c["commit"], "verification": {"verified": True}})
        gh, payload = Git("t", "o/r"), data([], [rollup_node(70, self.MEMBERS)])
        gh.attach_chains(payload, APP)
        gh.attach_chains(payload, APP)
        self.assertEqual(payload["repository"]["rollups"]["nodes"][0]["_chain"], [(1, sha(1)), (2, sha(2))])
        self.assertEqual(len(reads), 3, "a head's chain never changes")
        # B9: a merge a person made (or GitHub made for anyone else) breaks it.
        commits[sha(60)]["author"] = {"login": "mallory"}
        gh.chains.clear()
        gh.attach_chains(payload, APP)
        self.assertIsNone(payload["repository"]["rollups"]["nodes"][0]["_chain"])
        commits[sha(60)]["commit"]["message"] = "a pushed commit"
        gh.chains.clear()
        gh.attach_chains(payload, APP)
        self.assertIsNone(payload["repository"]["rollups"]["nodes"][0]["_chain"])

    # 6f: a person's dequeue is respected
    def test_a_manual_dequeue_releases_with_train_hold_and_rebatches_nothing(self):
        for reason in ("manual", "something_new"):
            with self.subTest(reason=reason):
                rollup = rollup_node(70, self.MEMBERS, removals=1, reason=reason)
                out = self.plan([pr_node(1), pr_node(2)], [rollup])
                self.assertEqual(out["rollup_actions"][0]["action"], "release")
                self.assertEqual(out["batches"], [])
                app = FakeGitHub({})
                train.execute(out, train.Live("o/r", app, FakeGitHub({}), cfg()), {})
                labelled = [c[1] for c in app.calls if c[2] == {"labels": [train.HOLD_LABEL]}]
                self.assertEqual(labelled, ["repos/o/r/issues/1/labels", "repos/o/r/issues/2/labels"])
        held = pr_node(1, labels=(train.HOLD_LABEL,))
        self.assertEqual(self.plan([held])["batches"], [])

    def test_a_queue_bot_removal_marked_manual_rebuilds_with_no_hold(self):
        # GitHub's own queue removes entries with reason "manual" too (seen
        # 7 Dec 2026, actor github-merge-queue); no person took it out.
        for actor in ({"__typename": "Bot", "login": "github-merge-queue"}, None):
            with self.subTest(actor=actor):
                rollup = rollup_node(70, self.MEMBERS, removals=1, reason="manual")
                rollup["timelineItems"]["nodes"][0]["actor"] = actor
                out = self.plan([pr_node(1), pr_node(2)], [rollup])
                act = out["rollup_actions"][0]
                self.assertEqual((act["action"], act["drop"]), ("rebuild", []))
                self.assertIn("not a person", act["why"])
                self.assertEqual(sorted(sum(out["batches"], [])), [1, 2], "the members re-batch, no train:hold")

    # 3, B14: who approves a rollup
    def test_an_unapproved_or_bot_approved_rollup_waits(self):
        unapproved = rollup_node(70, self.MEMBERS)
        unapproved["reviews"]["nodes"] = []
        self.assertEqual(self.action(unapproved)["action"], "wait")
        self.assertEqual(self.action(bot_only(rollup_node(70, self.MEMBERS)))["action"], "wait")
        reader = rollup_node(70, self.MEMBERS)
        reader["_permissions"] = {"bob": "read"}
        self.assertEqual(self.action(reader)["action"], "wait")
        self.assertEqual(self.action(rollup_node(70, self.MEMBERS))["action"], "enqueue")
        app = by_approver_app(bot_only(rollup_node(70, self.MEMBERS)))
        self.assertEqual(self.action(app)["action"], "wait", "approver unset: people only")
        self.assertEqual(self.action(app, config=cfg(approver=APPROVER))["action"], "enqueue")

    def test_a_members_author_never_approves_the_rollup(self):
        mine = pr_node(1, author="bob")  # bob is the only person on the rollup
        mine["reviews"]["nodes"].append(
            {"state": "APPROVED", "commit": {"oid": sha(1)}, "author": {"__typename": "User", "login": "carol"}}
        )
        mine["_permissions"]["carol"] = "write"
        act = self.action(rollup_node(70, self.MEMBERS), [mine, pr_node(2)])
        self.assertEqual((act["action"], act["why"]), ("wait", "an approval of the rollup head"))
        self.assertEqual(self.action(rollup_node(70, self.MEMBERS))["action"], "enqueue")

    # MUST KEEP: a medium member waits for a non-author writer
    def test_the_medium_hold_stands_on_the_approver_apps_approval(self):
        c = cfg(approver=APPROVER)
        low = by_approver_app(bot_only(pr_node(1)))
        self.assertIsNone(train.exclusion(view(low), c, {}), "low rides on the App's approval")
        medium = pr_node(2)
        medium["reviews"]["nodes"][-1] = verdict_review(sha(2), tier="medium")
        medium = by_approver_app(bot_only(medium))
        reason = train.exclusion(view(medium), c, {})
        self.assertTrue(reason.startswith("medium tier: waits for an approval on this head by a person"), reason)
        self.assertEqual(train.plan(data([low, medium]), REQUIRED, c)["batches"], [[1]])

    # Item 17: the approver App approves a rollup, behind the variable
    def test_the_train_asks_for_an_approval_once_and_only_when_the_variable_is_on(self):
        unapproved = rollup_node(70, self.MEMBERS)
        unapproved["reviews"]["nodes"] = []
        on = cfg(auto_approve=True, approver=APPROVER)
        self.assertTrue(self.action(unapproved, config=on).get("ask_approval"))
        self.assertNotIn("ask_approval", self.action(unapproved))
        result = self.plan([pr_node(1), pr_node(2)], [unapproved], config=on)
        app, actions = FakeGitHub({}), FakeGitHub({})
        train.execute(result, train.Live("o/r", app, actions, on), {})
        self.assertEqual(
            actions.calls,
            [("POST", "repos/o/r/actions/workflows/devflow-train.yml/dispatches",
              {"ref": "dev", "inputs": {"rollup": "70"}})],
        )
        body = next(c[2]["body"] for c in app.calls if c[0] == "PATCH")
        unapproved["body"] = body
        asked = train.iso_seconds(train.parse_manifest(body)["approval_asked"])
        self.assertIsNotNone(asked)

        def ask_at(seconds_later):
            payload = data([pr_node(1), pr_node(2)], [unapproved], now=asked + seconds_later)
            return train.plan(payload, REQUIRED, on)["rollup_actions"][0].get("ask_approval")

        self.assertIsNone(ask_at(29 * 60), "asked once within half an hour")
        # Nothing approved it (the job did nothing, or a sweep dismissed it).
        self.assertTrue(ask_at(30 * 60), "asked again after half an hour")

    def test_approve_rollup_approves_only_a_signed_chain_of_members_that_qualify(self):
        members = [pr_node(1), pr_node(2)]

        class Reader(RedReader):
            def attach_members(self, data):
                data["repository"]["admitted"]["nodes"] = json.loads(json.dumps(members))

        def approve(rollup, config=None, number=70):
            approver = FakeGitHub({})
            reader = Reader(data([pr_node(9)], [rollup]), [])
            said = train.approve_rollup(
                reader, approver, REQUIRED, config or cfg(auto_approve=True, approver=APPROVER), number
            )
            return said, [c for c in approver.calls if c[1].endswith("/reviews")]

        said, posted = approve(rollup_node(70, self.MEMBERS))
        self.assertEqual(
            posted,
            [("POST", "repos/o/r/pulls/70/reviews",
              {"commit_id": sha(70), "event": "APPROVE", "body": train.APPROVAL_BODY})],
        )
        # Its own red checks do not matter: the queue tests the union.
        self.assertTrue(approve(rollup_node(70, self.MEMBERS, checks=RED_CHECKS))[1])
        broken = rollup_node(70, self.MEMBERS)
        broken["_chain"] = None
        for name, case in (
            ("variable off", approve(rollup_node(70, self.MEMBERS), cfg(approver=APPROVER))),
            ("approver unset", approve(rollup_node(70, self.MEMBERS), cfg(auto_approve=True))),
            ("not a rollup", approve(rollup_node(70, self.MEMBERS), number=71)),
            ("unsigned chain", approve(broken)),
            ("already", approve(by_approver_app(rollup_node(70, self.MEMBERS)))),
        ):
            with self.subTest(name):
                self.assertEqual(case[1], [], case[0])
        members[0] = pr_node(1, labels=(train.HOLD_LABEL,))
        said, posted = approve(rollup_node(70, self.MEMBERS))
        self.assertEqual(posted, [])
        self.assertIn("no longer qualify", said)

    def test_the_train_token_never_approves_and_only_the_approve_job_holds_the_approver_key(self):
        import inspect

        live = inspect.getsource(train.Live)
        self.assertNotIn("/reviews", live)
        self.assertNotIn('"APPROVE"', live)
        wf = (SCRIPTS.parent / "workflows/devflow-train.yml").read_text()
        approve = wf.split("\n  approve:\n", 1)[1]
        for job in (wf.split("\n  plan:\n", 1)[1].split("\n  approve:\n", 1)[0],):
            self.assertNotRegex(job, r"pull-requests:\s*write")
            self.assertNotIn("DEVFLOW_APPROVER_PRIVATE_KEY", job)
        cond = approve.split("if: >-", 1)[1].split("runs-on:", 1)[0]
        for part in ("github.event_name == 'workflow_dispatch'", "inputs.rollup != ''",
                     "github.ref == 'refs/heads/dev'", "vars.DEVFLOW_TRAIN_AUTO_APPROVE == 'true'"):
            self.assertIn(part, cond)
        self.assertIn("name: devflow-approver", approve)
        self.assertIn("pull-requests: read", approve.split("permissions:", 1)[1].split("steps:", 1)[0])
        self.assertIn("approve-rollup --pr \"$ROLLUP\"", approve)
        self.assertNotIn("TRAIN_APP_PRIVATE_KEY", approve)

    # 4b: dismissed or edited verdicts do not count
    def test_a_dismissed_or_edited_verdict_is_no_verdict(self):
        review = verdict_review(sha(1))
        self.assertIsNotNone(latest([review], "author-a"))
        self.assertIsNone(latest([{**review, "state": "DISMISSED"}], "author-a"))
        self.assertIsNone(latest([{**review, "editor": {"login": "bob"}}], "author-a"))
        self.assertIsNotNone(latest([{**review, "editor": {"login": "reviewer"}}], "author-a"))

    # B12: the light-mode (deferred) path is gone; nothing reads a label to
    # admit. Live.solo writes ci:full (and member_view reads it only for
    # that), never exclusion or the batches.
    def test_the_deferred_path_and_the_admission_label_are_gone(self):
        for name in ("DEFERRED_CHECKS", "FULL_LABEL", "ADMIT_LABEL", "wants_full_run", "member_tier"):
            self.assertFalse(hasattr(train, name), name)
        self.assertFalse(hasattr(train.Live, "full_run"))
        self.assertNotIn("Deferred", pathlib.Path(train.__file__).read_text())
        for admits in (train.exclusion, train.plan, train.plan_batches, train.needs_checks):
            self.assertNotIn("CI_FULL_LABEL", inspect.getsource(admits), admits.__name__)
            self.assertNotIn("ci:full", inspect.getsource(admits), admits.__name__)
        node = pr_node(1, labels=(train.CI_FULL_LABEL,))
        self.assertEqual(train.plan(data([node, pr_node(2)]), REQUIRED, cfg())["batches"],
                         train.plan(data([pr_node(1), pr_node(2)]), REQUIRED, cfg())["batches"])

    # Item 17: the branch ruleset that makes rollup auto-approval safe
    def test_the_train_branch_ruleset_lets_only_the_train_app_write(self):
        ruleset = json.loads((SCRIPTS.parent / "merge-queue/train-branches.ruleset.json").read_text())
        self.assertEqual(ruleset["conditions"]["ref_name"]["include"], ["refs/heads/" + train.BRANCH_PREFIX + "*"])
        self.assertEqual({r["type"] for r in ruleset["rules"]}, {"creation", "update", "deletion", "non_fast_forward"})
        self.assertEqual([a["actor_type"] for a in ruleset["bypass_actors"]], ["Integration"])
        self.assertIn("train-branches.ruleset.json", (SCRIPTS.parent / "merge-queue/README.md").read_text())

    # 8d
    def test_every_action_in_the_train_workflow_is_pinned_by_sha(self):
        wf = (SCRIPTS.parent / "workflows/devflow-train.yml").read_text()
        uses = re.findall(r"\buses: (\S+)", wf)  # not "statuses: read"
        self.assertTrue(uses)
        for ref in uses:
            self.assertRegex(ref, r"@[0-9a-f]{40}$")


class FakeMerge:
    """merge(base, head) over named units: a state is "a+b+c", and a head
    conflicts with a state that holds a unit it clashes with."""

    def __init__(self, *clashes):
        self.clashes = {frozenset(pair) for pair in clashes}

    def __call__(self, base, head):
        if any(frozenset((unit, head)) in self.clashes for unit in base.split("+")):
            return None
        return f"{base}+{head}"


class FakeMerger:
    """GitMerger's interface over FakeMerge: nothing to fetch."""

    def __init__(self, *clashes):
        self.fake = FakeMerge(*clashes)

    def fetch(self, commits):
        pass

    def merge(self, base, head):
        return self.fake(base, head)


class ConflictCheck(unittest.TestCase):
    """TH-13800: a batch member that would conflict with the queue, an open
    rollup or an earlier member leaves its batch before the rollup is built."""

    def test_a_sibling_batch_of_the_same_tick_is_ahead_of_the_next(self):
        out = train.defer_conflicts(
            ("dev", "dev"), [], [[(1, "m1"), (2, "m2"), (3, "m3")], [(4, "m4"), (5, "m5"), (6, "m6")]],
            FakeMerge(("m2", "m5")), 1,
        )
        self.assertEqual(out["batches"], [[1, 2, 3], [4, 6]])
        self.assertEqual(out["deferred"], {5: "#2 (this tick's batch)"})

    def test_an_in_flight_unit_charges_the_member_and_a_clashing_unit_is_skipped(self):
        ahead = [("queued #9", "q9"), ("queued #8", "q8"), ("open rollup #70", "r70")]
        # q8 clashes with the built groups: the queue skips it, so it blames nothing.
        merge = FakeMerge(("q9", "m3"), ("tip", "q8"), ("q8", "m1"), ("r70", "m2"))
        out = train.defer_conflicts(
            ("the queue's built groups", "tip"), ahead, [[(1, "m1"), (2, "m2"), (3, "m3")]], merge
        )
        self.assertEqual(out["deferred"], {2: "open rollup #70", 3: "queued #9"})
        self.assertEqual(out["batches"], [[1]])
        out = train.defer_conflicts(("dev", "tip"), [], [[(1, "m1")]], FakeMerge(("tip", "m1")))
        self.assertEqual(out, {"batches": [], "deferred": {1: "dev"}, "dropped": []})

    def test_member_order_decides_which_of_a_clashing_pair_stays(self):
        out = train.defer_conflicts(("dev", "dev"), [], [[(2, "m2"), (1, "m1")]], FakeMerge(("m1", "m2")))
        self.assertEqual((out["batches"], out["deferred"]), ([[2]], {1: "#2 (this tick's batch)"}))

    def test_a_batch_below_the_minimum_is_dropped_and_blames_no_later_batch(self):
        batches = [[(1, "m1"), (2, "m2"), (3, "m3")], [(4, "m4"), (5, "m5"), (6, "m6")]]
        out = train.defer_conflicts(
            ("dev", "dev"), [("queued #9", "q9")], batches, FakeMerge(("q9", "m3"), ("m1", "m4")), 3
        )
        # Without #3 the first batch is too small; #4 then lands behind no #1.
        self.assertEqual(out, {"batches": [[4, 5, 6]], "deferred": {3: "queued #9"}, "dropped": [1, 2]})

    def test_a_clean_plan_comes_back_unchanged(self):
        batches = [[(1, "m1"), (2, "m2")], [(3, "m3")]]
        out = train.defer_conflicts(("dev", "dev"), [("queued #9", "q9")], batches, FakeMerge())
        self.assertEqual(out, {"batches": [[1, 2], [3]], "deferred": {}, "dropped": []})

    def queue_payload(self):
        payload = data(
            [pr_node(n) for n in (1, 2, 3, 10)] + [pr_node(n, isInMergeQueue=True) for n in (11, 120)],
            [rollup_node(70, [(10, sha(10))]), rollup_node(71, [(11, sha(11))], in_queue=True)],
        )

        def entry(pos, state, number, group=None):
            return {"position": pos, "state": state, "jump": False, "solo": False,
                    "headCommit": {"oid": group} if group else None,
                    "pullRequest": {"number": number, "headRefOid": sha(number), "files": {"nodes": []}}}

        payload["repository"]["mergeQueue"]["entries"]["nodes"] = [
            entry(1, "AWAITING_CHECKS", 71, "g71"),
            entry(2, "UNMERGEABLE", 99),
            entry(3, "AWAITING_CHECKS", 98, "g98"),
            entry(4, "QUEUED", 97),
            entry(5, "QUEUED", 120),
        ]
        return payload

    def test_queue_units_start_at_the_last_built_group(self):
        result = train.plan(self.queue_payload(), REQUIRED, cfg())
        result["batches"], result["solo"] = [[1, 2], [3, 120]], [{"pr": 5, "head_sha": sha(5)}]
        tip, ahead = train.queue_units(self.queue_payload()["repository"], result)
        self.assertEqual(tip, ("the queue's built groups (through #98)", "g98"))
        # Not #99 (UNMERGEABLE), not #120 (batched: an adoptee), not #71 (in a built group).
        self.assertEqual(
            ahead, [("queued #97", sha(97)), ("open rollup #70", sha(70)), ("solo #5", sha(5))]
        )
        payload = self.queue_payload()
        for e in payload["repository"]["mergeQueue"]["entries"]["nodes"]:
            e["headCommit"] = None
        self.assertEqual(train.queue_units(payload["repository"], result)[0], ("dev", DEV))

    def test_an_unmergeable_rollup_is_rebuilt_only_with_the_check_on(self):
        now = 1_800_000_000

        def act(mode, seen):
            payload = data([pr_node(10)], [rollup_node(70, [(10, sha(10))], in_queue=True)], now=now)
            payload["unmergeable_since"] = {70: now - seen}
            return train.plan(payload, REQUIRED, cfg(conflict_check=mode))["rollup_actions"][0]

        self.assertEqual(act("off", 600), {"action": "wait", "rollup": 70})
        self.assertEqual(act("on", 60), {"action": "wait", "rollup": 70}, "under 3 min: GitHub may settle")
        self.assertEqual(
            act("on", 600),
            {"action": "rebuild", "drop": [], "why": "unmergeable in the merge queue for 10 min", "rollup": 70},
        )
        logged = act("log", 600)
        self.assertEqual(logged["action"], "wait")
        self.assertIn("would rebuild", logged["why"])

    def test_track_unmergeable_keeps_the_first_sighting_and_forgets_a_recovery(self):
        entries = [{"state": "UNMERGEABLE", "headCommit": None, "pullRequest": {"number": 70}},
                   {"state": "QUEUED", "pullRequest": {"number": 71}},
                   {"state": "UNMERGEABLE", "headCommit": {"oid": "g72"}, "pullRequest": {"number": 72}},
                   {"state": "UNMERGEABLE", "pullRequest": {"number": 73}}]
        self.assertEqual(
            train.track_unmergeable({70: 5.0, 71: 5.0, 72: 5.0}, entries, 9.0),
            {70: 5.0, 73: 9.0},
        )
        self.assertEqual(train.track_unmergeable({}, entries, 9.0), {70: 9.0, 73: 9.0})
        transitioned = [
            {"state": "UNMERGEABLE", "headCommit": None, "pullRequest": {"number": 72}},
        ]
        self.assertEqual(train.track_unmergeable({}, transitioned, 20.0), {72: 20.0})

    def test_a_deferred_member_waits_until_dev_or_its_head_moves(self):
        payload = data([pr_node(n) for n in (1, 2, 3)])
        payload["conflict_deferred"] = {2: (sha(2), DEV, "queued #9")}
        out = train.plan(payload, REQUIRED, cfg())
        self.assertEqual(out["batches"], [[1, 3]])
        self.assertIn("conflicts with queued #9", out["excluded"][2])
        for moved in ({2: (sha(2), sha(1), "queued #9")}, {2: (sha(22), DEV, "queued #9")}):
            payload["conflict_deferred"] = moved
            self.assertEqual(train.plan(payload, REQUIRED, cfg())["batches"], [[1, 2, 3]])

    def checked(self, mode, merger):
        payload = data([pr_node(n) for n in (1, 2, 3, 4)])
        # Two rollups of two: the check works across this tick's batches.
        result = train.plan(payload, REQUIRED, cfg(min_batch=2, max_batch=2, max_rollups=2))
        self.assertEqual(result["batches"], [[1, 2], [3, 4]])
        check = cfg(min_batch=2, conflict_check=mode, git_dir="")
        return result, train.check_conflicts(result, payload["repository"], check, merger)

    def test_on_defers_and_log_changes_nothing(self):
        result, found = self.checked("on", FakeMerger((sha(1), sha(3))))
        self.assertEqual(result["batches"], [[1, 2]])
        self.assertIn("conflicts with #1 (this tick's batch)", result["excluded"][3])
        self.assertIn("fell below 2", result["excluded"][4])
        self.assertEqual((found["deferred"], found["dropped"]), ({3: "#1 (this tick's batch)"}, [4]))
        result, found = self.checked("log", FakeMerger((sha(1), sha(3))))
        self.assertEqual(result["batches"], [[1, 2], [3, 4]])
        self.assertEqual(result["excluded"], {})
        self.assertEqual(found["deferred"], {3: "#1 (this tick's batch)"})

    def test_a_failing_oracle_changes_nothing(self):
        class Broken(FakeMerger):
            def merge(self, base, head):
                raise train.GitError("git merge-tree exited 128: bad object")

        class Timeout(FakeMerger):
            def fetch(self, commits):
                import subprocess

                raise subprocess.TimeoutExpired("git fetch", 120)

        # None: no clone (DEVFLOW_TRAIN_GIT_DIR unset), so GitMerger raises.
        for merger in (Broken(), Timeout(), None):
            with self.subTest(merger=type(merger).__name__):
                result, found = self.checked("on", merger)
                self.assertIsNone(found)
                self.assertEqual(result["batches"], [[1, 2], [3, 4]])
                self.assertEqual(result["excluded"], {})

    def test_off_is_todays_plan_and_runs_no_git(self):
        for value in ("", "true", "ON", "Log"):
            with mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_CONFLICT_CHECK": value}):
                self.assertEqual(train.Config().conflict_check, "off", value)
        for value in ("log", "on"):
            with mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_CONFLICT_CHECK": value}):
                self.assertEqual(train.Config().conflict_check, value)
        payload = data([pr_node(n) for n in (1, 2, 3)])
        want = train.plan(json.loads(json.dumps(payload)), REQUIRED, cfg())
        live = train.Live("o/r", RedReader({}, []), FakeGitHub({}), cfg())
        live.open_rollup = lambda members, parent=None: {}
        with mock.patch.object(train, "GitMerger", side_effect=AssertionError("git ran")), \
                mock.patch.object(train, "check_conflicts", side_effect=AssertionError("check ran")):
            out = train.tick(RedReader(payload, []), REQUIRED, cfg(), live)
        # The stale-run count is a live tick's write, not part of the plan.
        public = {k: v for k, v in out.items()
                  if not k.startswith("_") and k not in ("failures", "api", "stale_queue_runs_cancelled")}
        self.assertEqual(
            json.dumps(public, sort_keys=True),
            json.dumps({k: v for k, v in want.items() if not k.startswith("_")}, sort_keys=True),
        )
        self.assertEqual((live.unmergeable, live.conflict_deferred), ({}, {}))

    def test_an_on_tick_remembers_the_deferral_for_the_next_plan(self):
        payload = data([pr_node(n) for n in (1, 2, 3)])
        live = train.Live("o/r", RedReader({}, []), FakeGitHub({}), cfg())
        live.open_rollup = lambda members, parent=None: {}
        on = cfg(conflict_check="on", max_rollups=1, max_batch=3)
        with mock.patch.object(train, "GitMerger", return_value=FakeMerger((sha(1), sha(2)))):
            out = train.tick(RedReader(payload, []), REQUIRED, on, live)
            self.assertEqual(out["batches"], [[1, 3]])
            self.assertEqual(live.conflict_deferred[2][:3], (sha(2), DEV, "#1 (this tick's batch)"))
            out = train.tick(RedReader(payload, []), REQUIRED, on, live)
            # Same dev and head: the plan leaves #2 out, and #1 and #3 are clean.
            self.assertEqual(out["batches"], [[1, 3]])
            self.assertEqual(out["conflict_check"]["deferred"], {})
            self.assertIn("conflicts with #1", out["excluded"][2])
            moved = json.loads(json.dumps(payload))
            moved["repository"]["dev"]["target"]["oid"] = sha(9001)
            out = train.tick(RedReader(moved, []), REQUIRED, on, live)
        # Dev moved: #2 is tried again, and deferred again on the new dev.
        self.assertEqual(out["conflict_check"]["deferred"], {2: "#1 (this tick's batch)"})
        self.assertEqual(live.conflict_deferred[2][:3], (sha(2), sha(9001), "#1 (this tick's batch)"))

    def live_tick(self, payload, merger, live, **over):
        on = cfg(conflict_check="on", **over)
        with mock.patch.object(train, "GitMerger", return_value=merger):
            return train.tick(RedReader(payload, []), REQUIRED, on, live)

    def new_live(self):
        # The App answers every write (an enqueue, a label) with an empty body.
        app = RedReader({}, [("graphql", {"data": {}}), ("repos/", {})])
        live = train.Live("o/r", app, FakeGitHub({}), cfg())
        live.open_rollup = lambda members, parent=None: {}
        live.close = lambda rollup, why: None
        return live

    def test_a_tick_tests_members_against_the_queue_and_the_open_rollups(self):
        payload = self.queue_payload()
        merger = FakeMerger((sha(97), sha(1)), ("g98", sha(2)), (sha(70), sha(3)))
        out = self.live_tick(payload, merger, self.new_live())
        self.assertEqual(
            out["conflict_check"]["deferred"],
            {1: "queued #97", 2: "the queue's built groups (through #98)", 3: "open rollup #70"},
        )
        self.assertFalse({1, 2, 3} & {pr for b in out["batches"] for pr in b})

    def test_a_tick_rebuilds_an_own_rollup_unmergeable_for_three_minutes(self):
        payload = self.queue_payload()
        entry = payload["repository"]["mergeQueue"]["entries"]["nodes"][0]
        entry["state"], entry["headCommit"] = "UNMERGEABLE", None  # rollup #71
        live = self.new_live()
        out = self.live_tick(payload, FakeMerger(), live)
        acts = {a["rollup"]: a["action"] for a in out["rollup_actions"]}
        self.assertEqual(acts[71], "wait", "first sighting: GitHub may still settle")
        live.unmergeable[71] -= 600
        out = self.live_tick(payload, FakeMerger(), live)
        act = next(a for a in out["rollup_actions"] if a["rollup"] == 71)
        self.assertEqual((act["action"], act["drop"]), ("rebuild", []))
        self.assertIn("unmergeable in the merge queue", act["why"])

    def test_a_deferral_is_tested_again_once_its_unit_leaves_the_queue(self):
        payload = self.queue_payload()
        live = self.new_live()
        self.live_tick(payload, FakeMerger((sha(97), sha(1))), live)
        self.assertEqual(live.conflict_deferred[1][2], "queued #97")
        out = self.live_tick(payload, FakeMerger((sha(97), sha(1))), live)
        self.assertIn("conflicts with queued #97", out["excluded"][1])
        nodes = payload["repository"]["mergeQueue"]["entries"]["nodes"]
        nodes[:] = [e for e in nodes if e["pullRequest"]["number"] != 97]  # dequeued, dev unchanged
        out = self.live_tick(payload, FakeMerger((sha(97), sha(1))), live)
        self.assertNotIn(1, live.conflict_deferred)
        self.assertIn(1, {pr for b in out["batches"] for pr in b})

    def test_the_minimum_is_clamped_to_the_batch_size_like_plan_batches(self):
        payload = data([pr_node(n) for n in (1, 2, 3, 4)])
        over = {"min_batch": 3, "max_batch": 2, "max_rollups": 2}
        out = self.live_tick(payload, FakeMerger(), self.new_live(), **over)
        self.assertEqual(out["batches"], [[1, 2], [3, 4]])

    def test_queue_units_leave_out_closing_rollups_and_add_split_halves(self):
        result = train.plan(self.queue_payload(), REQUIRED, cfg())
        result["batches"], result["solo"] = [], []
        nodes = self.queue_payload()["repository"]
        nodes["mergeQueue"]["entries"]["nodes"][3]["pullRequest"]["number"] = 70  # #70 QUEUED
        for act in result["rollup_actions"]:
            if act["rollup"] == 70:
                act.update(action="split", halves=[[10]])
        _, ahead = train.queue_units(nodes, result)
        # Not "queued #70" (it closes this tick) and not "open rollup #70".
        self.assertEqual(ahead, [("queued #120", sha(120)), ("#10 (split from rollup #70)", sha(10))])
        del nodes["mergeQueue"]["entries"]["nodes"][4]["pullRequest"]["headRefOid"]
        with self.assertRaises(KeyError):
            train.queue_units(nodes, result)

    def test_a_deferred_adoptee_stays_in_the_queue(self):
        adoption = Adoption("test_defaults")
        payload = adoption.payload()
        self.assertEqual([a["pr"] for a in train.plan(payload, REQUIRED, adoption.config())["adopt"]], [120, 119])
        payload["conflict_deferred"] = {120: (sha(120), DEV, "queued #9")}
        out = train.plan(payload, REQUIRED, adoption.config())
        self.assertEqual([a["pr"] for a in out["adopt"]], [119, 118])

    def test_the_queue_query_reads_the_group_commit_and_the_head(self):
        query = train.queue_query()
        self.assertIn("headCommit { oid committedDate }", query)
        self.assertIn("pullRequest { number headRefOid", query)

    def test_the_workflow_passes_the_flag_and_clones_without_credentials(self):
        wf = (SCRIPTS.parent / "workflows" / "devflow-train.yml").read_text()
        env = wf.split("\nenv:\n", 1)[1].split("\njobs:\n", 1)[0]
        self.assertIn("DEVFLOW_TRAIN_CONFLICT_CHECK: ${{ vars.DEVFLOW_TRAIN_CONFLICT_CHECK }}", env)
        live = wf.split("\n  live:\n", 1)[1].split("\n  approve:\n", 1)[0]
        step = live.split("- name: Clone dev for the conflict check", 1)[1].split("- name:", 1)[0]
        self.assertIn("--bare --filter=blob:none", step)
        self.assertIn("continue-on-error: true", step)
        for secret in ("secrets.", "GH_TOKEN", "token"):
            self.assertNotIn(secret, step)
        run_step = live.split("- name: Run the train", 1)[1]
        self.assertIn("DEVFLOW_TRAIN_GIT_DIR: ${{ runner.temp }}/train-git", run_step)
        plan = wf.split("\n  plan:\n", 1)[1].split("\n  live:\n", 1)[0]
        self.assertNotIn("git clone", plan)


class GitMergeTree(unittest.TestCase):
    """GitMerger on a real, local, bare repository: no network."""

    def setUp(self):
        import subprocess
        import tempfile

        version = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
        found = re.search(r"(\d+)\.(\d+)", version)
        if not found or (int(found[1]), int(found[2])) < (2, 38):
            self.skipTest(f"git merge-tree --write-tree needs git 2.38: {version.strip()}")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.merger = train.GitMerger(tmp.name)
        self.merger.git("init", "--quiet", "--bare", tmp.name)

    def commit(self, parent, **files):
        import subprocess

        def plumb(*args, text=""):
            return subprocess.run(["git", *args], input=text, env=self.merger.env(),
                                  capture_output=True, text=True, check=True).stdout.strip()

        rows = "".join(
            f"100644 blob {plumb('hash-object', '-w', '--stdin', text=body)}\t{name}.txt\n"
            for name, body in files.items()
        )
        tree = plumb("mktree", text=rows)
        return plumb("commit-tree", tree, "-m", "c", *(["-p", parent] if parent else []))

    def test_a_conflict_is_none_and_a_clean_merge_chains(self):
        base = self.commit(None, a="1\n2\n3\n")
        left = self.commit(base, a="left\n2\n3\n")
        right = self.commit(base, a="right\n2\n3\n")
        other = self.commit(base, a="1\n2\n3\n", b="new\n")
        self.assertIsNone(self.merger.merge(left, right))
        both = self.merger.merge(left, other)
        self.assertRegex(both, r"^[0-9a-f]{40}$")
        self.assertEqual(self.merger.git("ls-tree", "--name-only", both).stdout.split(), ["a.txt", "b.txt"])
        self.assertIsNone(self.merger.merge(both, right), "the merged state still clashes with right")
        found = train.defer_conflicts(
            ("dev", base), [("queued #9", left)], [[(1, other), (2, right)]], self.merger.merge
        )
        self.assertEqual(found, {"batches": [[1]], "deferred": {2: "queued #9"}, "dropped": []})

    def test_a_missing_commit_is_an_error_not_a_conflict(self):
        base = self.commit(None, a="1\n")
        with self.assertRaises(train.GitError):
            self.merger.merge(base, sha(7))

    def test_past_the_budget_git_does_not_run(self):
        merger = train.GitMerger(self.merger.git_dir, budget=0)
        with self.assertRaisesRegex(train.GitError, "budget"):
            merger.git("--version")

    def test_git_runs_with_no_token_and_no_user_config(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "secret", "TRAIN_APP_PRIVATE_KEY": "key",
                                          "GIT_CONFIG_PARAMETERS": "'http.extraheader=x'"}):
            env = self.merger.env()
        self.assertFalse({"GH_TOKEN", "TRAIN_APP_PRIVATE_KEY", "GIT_CONFIG_PARAMETERS"} & set(env))
        self.assertEqual((env["GIT_TERMINAL_PROMPT"], env["GIT_CONFIG_GLOBAL"]), ("0", os.devnull))
        with self.assertRaises(train.GitError):
            train.GitMerger("")


def shard_log(*failed, frames=(), retry_passed=False):
    """A backend shard log as job_logs returns it: a first pass, then the
    in-job retry of `failed` (test ids relative to futureagi/)."""
    stamp = "2026-12-08T09:15:36.0000000Z "
    out = [
        stamp + "FAILED accounts/tests/test_flaky.py::test_once - AssertionError",
        *(stamp + f"FAILED {test} - AssertionError" for test in failed),
        stamp + f"##[group]Retry of {len(failed) + 1} failed test(s)",
        stamp + "=================================== FAILURES ===================================",
        *(stamp + f"\x1b[31m{frame}:12: in helper\x1b[0m" for frame in frames),
        stamp + "/home/runner/.venv/lib/python3.12/site-packages/django/test/client.py:9: in get",
        stamp + ".venv/lib/python3.12/site-packages/rest_framework/views.py:5: in dispatch",
        stamp + "ERROR    ee.licensing.activation_client:activation_client.py:210 activation_failed",
        stamp + "=========================== short test summary info ============================",
        *(stamp + f"FAILED {test} - AssertionError" for test in failed),
        stamp + "##[endgroup]",
        # A later step's output is not the retry's.
        stamp + "FAILED tfc/tests/test_later_step.py::test_x - AssertionError",
        stamp + "tfc/later_step.py:3: in check",
    ]
    if retry_passed:
        out.append(stamp + "##[warning]1 test(s) failed, then passed on retry (step summary)")
    return "\n".join(out) + "\n"


class TickApp(FakeGitHub):
    """The train App's client for a live tick(): its "api" block reads
    `calls` as a count and `limits`."""

    class Calls(list):
        def __sub__(self, before):
            return 0

    def __init__(self, routes):
        super().__init__(routes)
        self.calls, self.limits = self.Calls(), {}


# split_step's changed files: #2 changed the failing test, #3 its app.
PREDICT_FILES = {2: "futureagi/accounts/tests/test_signup.py", 3: "futureagi/accounts/models.py"}

# The train App as GraphQL names a comment's or a pull request's author.
BY_APP = {"__typename": "Bot", "login": APP}


class CulpritLog(unittest.TestCase):
    """DEVFLOW_TRAIN_CULPRIT_MODE=log: a rollup that splits on a test red
    gets a predicted red member, the halves carry it, and the member that
    bisection isolates records the outcome. Nothing the train does changes."""

    REPO = "o/r"

    def test_only_the_tests_that_failed_their_retry_are_read(self):
        log = shard_log(
            "tracer/tests/services/test_spans.py::TestA::test_b[x y]",
            "ee/usage/tests/test_meter.py::test_c",
            frames=("tracer/services/spans.py", "tracer/tests/services/test_spans.py"),
        )
        tests, frames = train.failing_tests([log])
        self.assertEqual(
            tests,
            ["futureagi/ee/usage/tests/test_meter.py", "futureagi/tracer/tests/services/test_spans.py"],
            "the flaky first-pass failure, the captured ERROR log line and site-packages are no suspects",
        )
        self.assertEqual(frames, ["futureagi/tracer/services/spans.py"])
        passed = shard_log("tracer/tests/test_x.py::test_y", retry_passed=True)
        self.assertEqual(train.failing_tests([passed]), ([], []), "a retry that passed names nothing")
        self.assertEqual(train.failing_tests(["FAILED tracer/tests/test_x.py::test_y\n"]), ([], []))

    def test_test_scope(self):
        self.assertEqual(
            train.test_scope("futureagi/tracer/tests/services/test_spans.py"),
            ({"futureagi/tracer/tests/services/", "futureagi/tracer/services/"}, "futureagi/tracer/"),
        )
        self.assertEqual(
            train.test_scope("futureagi/accounts/tests/test_signup.py"),
            ({"futureagi/accounts/tests/"}, "futureagi/accounts/"),
        )
        self.assertEqual(
            train.test_scope("futureagi/ee/usage/tests/test_meter.py"),
            ({"futureagi/ee/usage/tests/"}, "futureagi/ee/usage/"),
        )
        self.assertEqual(train.test_scope("futureagi/tests/test_root.py"), (set(), "futureagi/tests/"))

    def predict(self, members, *failed, frames=(), complete=True):
        """predict_culprit for a rollup of `members` {pr: files}."""
        rollup = {
            "number": 70,
            "manifest": {"id": "r70", "members": [{"pr": pr} for pr in members]},
        }
        views = {pr: {"files": files, "files_complete": complete or pr != 9} for pr, files in members.items()}
        return train.predict_culprit(rollup, views, [shard_log(*failed, frames=frames)])

    def test_suspect_ranking_on_synthetic_rollups(self):
        test = "accounts/tests/test_signup.py::test_a"
        source = "futureagi/accounts/views/signup.py"
        other_test = "futureagi/accounts/tests/test_other.py"
        cases = [
            # (name, members, failed, frames, predicted, confidence)
            ("one member changed the failing test", {1: ["futureagi/tracer/x.py"], 2: [source, f"futureagi/{test.split('::')[0]}"], 3: ["frontend/a.ts"]},
             (test,), (), 2, "high"),
            ("a traceback file beats a package helper", {1: ["futureagi/accounts/tests/helpers.py"], 2: [source]},
             (test,), ("accounts/views/signup.py",), 2, "medium"),
            ("a helper in the test's directory beats another test module", {1: [other_test], 2: ["futureagi/accounts/tests/conftest.py"]},
             (test,), (), 2, "medium"),
            ("only the app", {1: ["futureagi/tracer/x.py"], 2: ["futureagi/accounts/models.py"]},
             (test,), (), 2, "low"),
            ("a tie names nobody", {1: [source], 2: ["futureagi/accounts/models.py"]},
             (test,), (), None, "none"),
            ("no match names nobody", {1: ["frontend/a.ts"], 2: ["docs/b.md"]},
             (test,), (), None, "none"),
            # Another member's source change on the traceback could be the red one.
            ("a test-file match beside a traceback match is not high", {1: [source], 2: [f"futureagi/{test.split('::')[0]}"]},
             (test,), ("accounts/views/signup.py",), 2, "medium"),
            # Two failing tests, two suspects: rollup 7225 on 7 Dec 2026.
            ("another member explains the other failing test better", {1: [f"futureagi/{test.split('::')[0]}"], 2: ["futureagi/tracer/tests/helpers.py"]},
             (test, "tracer/tests/test_t.py::test_x"), (), 1, "low"),
            ("more failing tests matched wins, not high", {1: [f"futureagi/{test.split('::')[0]}"], 2: [f"futureagi/{test.split('::')[0]}", other_test]},
             (test, "accounts/tests/test_other.py::test_b"), (), 2, "medium"),
        ]
        for name, members, failed, frames, predicted, confidence in cases:
            with self.subTest(name):
                record = self.predict(members, *failed, frames=frames)
                self.assertEqual((record["predicted"], record["confidence"]), (predicted, confidence), record["ranked"])
                self.assertEqual((record["origin"], record["rollup"]), ("r70", 70))
        cut = self.predict({2: [f"futureagi/{test.split('::')[0]}"], 9: ["futureagi/tracer/x.py"]}, test, complete=False)
        self.assertEqual((cut["predicted"], cut["confidence"]), (2, "low"), "another member's file list was cut at 100")
        self.assertIsNone(self.predict({1: [source]}), "no test failed its retry: no prediction")

    def red_rollup(self, members, culprit=None, **over):
        node = rollup_node(70, [(n, sha(n)) for n in members], checks=RED_CHECKS, **over)
        if culprit:
            node["body"] = train.render_manifest({**train.parse_manifest(node["body"]), "culprit": culprit})
        return node

    def tick(self, mode, nodes, rollup):
        """One live tick over a rollup red on a test that failed its retry
        in accounts/tests/test_signup.py; dev's push run is green."""
        routes = PR_RUN_RED[:2] + dev_push("success") + [
            ("repos/o/r/actions/jobs/", shard_log("accounts/tests/test_signup.py::test_a")),
        ]
        reader = RedReader(data(nodes, [rollup]), routes)
        built = []

        def merge(body):
            built.append(f"c{len(built)}")
            return 201, signed_merge(built[-1])

        app = TickApp({
            ("GET", "repos/o/r/branches/dev"): (200, {"commit": {"sha": DEV}}),
            ("POST", "repos/o/r/merges"): merge,
            ("POST", "repos/o/r/pulls"): lambda body: (
                201, {"number": 90, "node_id": "PR_90", "head": {"sha": built[-1]}}),
        })
        actions = FakeGitHub({})
        config = cfg(culprit_mode=mode)
        with mock.patch.object(train.time, "strftime", return_value="20261208000000"), \
                mock.patch("builtins.print") as printed:
            result = train.tick(reader, REQUIRED, config, train.Live(self.REPO, app, actions, config))
        lines = [str(c.args[0]) for c in printed.call_args_list if c.args]
        return result, reader, app, actions, lines

    @staticmethod
    def without_culprit(calls):
        """The calls with each manifest's culprit and each culprit marker taken out."""
        out = []
        for method, path, body in calls:
            if isinstance(body, dict) and train.MANIFEST_MARKER in str(body.get("body")):
                manifest = train.parse_manifest(body["body"])
                manifest.pop("culprit", None)
                body = {**body, "body": train.render_manifest(manifest)}
            elif isinstance(body, dict) and isinstance(body.get("body"), str):
                body = {**body, "body": train.CULPRIT_MARKER.sub("", body["body"]).rstrip("\n")}
            out.append((method, path, body))
        return out

    def test_log_mode_records_a_prediction_and_never_changes_the_action(self):
        test_file = "futureagi/accounts/tests/test_signup.py"
        nodes = [
            pr_node(1, files=("futureagi/tracer/spans.py",)),
            pr_node(2, files=(test_file, "futureagi/accounts/views/signup.py")),
            pr_node(3, files=("frontend/src/a.ts",)),
            pr_node(4, files=("futureagi/accounts/models.py",)),
        ]
        off, off_reader, off_app, off_actions, _ = self.tick("off", nodes, self.red_rollup([1, 2, 3, 4]))
        log, log_reader, log_app, log_actions, lines = self.tick("log", nodes, self.red_rollup([1, 2, 3, 4]))
        for key in ("rollup_actions", "batches", "excluded", "label_changes", "solo", "failures"):
            self.assertEqual(log[key], off[key], key)
        self.assertEqual(log["rollup_actions"][0]["action"], "split")
        self.assertEqual(log["failures"], {70: "test"})
        self.assertEqual(self.without_culprit(log_app.calls), off_app.calls, "the same writes")
        self.assertEqual(log_actions.calls, off_actions.calls)
        self.assertEqual(log_reader.paths, off_reader.paths, "no extra read: the logs are kept")
        logs = [p for p in log_reader.paths if p.endswith("/logs")]
        self.assertEqual((len(logs), len(set(logs))), (2, 2), "each failed shard's log read once")
        # Off records nothing.
        self.assertNotIn("culprit", off)
        self.assertFalse([c for c in off_app.calls if "culprit" in str(c[2])])
        # Log records the prediction: the tick's output, its summary, the log
        # line, and the manifest of each half.
        record = log["culprit"][70]
        self.assertEqual((record["predicted"], record["confidence"], record["origin"]), (2, "high", "r70"))
        self.assertEqual(record["tests"], [test_file])
        self.assertIn("- Rollup #70: culprit predicted #2 (high)", train.summary({**log, "mode": "live"}))
        self.assertTrue(any(line.startswith("train culprit: rollup #70") for line in lines), lines)
        halves = [
            train.parse_manifest(c[2]["body"])
            for c in log_app.calls
            if c[:2] == ("POST", "repos/o/r/pulls")
        ]
        self.assertEqual([[m["pr"] for m in h["members"]] for h in halves], [[1, 2], [3, 4]])
        self.assertEqual([h["culprit"] for h in halves], [record, record])

    def test_the_isolated_member_records_the_outcome_and_the_report_counts_it(self):
        record = {"origin": "r60", "rollup": 60, "predicted": 2, "confidence": "high",
                  "ranked": [[2, "test", 1], [1, None, 0]], "tests": ["futureagi/accounts/tests/test_signup.py"]}
        nodes = [pr_node(2, files=("futureagi/accounts/tests/test_signup.py",))]
        off, _, off_app, _, _ = self.tick("off", nodes, self.red_rollup([2], culprit=record))
        log, _, log_app, _, lines = self.tick("log", nodes, self.red_rollup([2], culprit=record))
        self.assertEqual(log["rollup_actions"], off["rollup_actions"])
        self.assertEqual(log["rollup_actions"][0]["action"], "evict")
        self.assertEqual(self.without_culprit(log_app.calls), off_app.calls)
        self.assertNotIn("culprit", off)
        self.assertEqual((log["culprit"][70]["actual"], log["culprit"][70]["hit"]), (2, True))
        self.assertTrue(any("isolates #2" in line and "right" in line for line in lines), lines)
        comment = next(c[2]["body"] for c in log_app.calls if c[1] == "repos/o/r/issues/2/comments")
        self.assertIn("<!-- devflow-train:red pr=2", comment)
        self.assertIn("<!-- devflow-train:culprit origin=r60 predicted=2 confidence=high actual=2 -->", comment)
        off_comment = next(c[2]["body"] for c in off_app.calls if c[1] == "repos/o/r/issues/2/comments")
        self.assertNotIn("culprit", off_comment)
        # The report: the leaf rollup's manifest and the member's comments.
        by_train = {"author": BY_APP}
        leaf = {**by_train, "body": self.red_rollup([2], culprit=record)["body"]}
        # A public repo: anyone can comment, even a user named like the App.
        forged = [
            {"author": author, "body": "<!-- devflow-train:culprit origin=r99 predicted=5 confidence=high actual=6 -->"}
            for author in ({"__typename": "User", "login": "mallory"}, {"__typename": "User", "login": APP})
        ]
        tally = train.culprit_tally([leaf], {2: [{**by_train, "body": comment}, *forged]}, APP)
        self.assertEqual(
            {k: tally[k] for k in ("predictions", "right", "wrong", "named nobody", "unresolved", "share_right")},
            {"predictions": 1, "right": 1, "wrong": 0, "named nobody": 0, "unresolved": 0, "share_right": 1.0},
        )
        self.assertTrue(tally["gate_met"])

    def test_an_outcome_needs_a_test_red_of_the_members_own_checks(self):
        record = {"origin": "r60", "rollup": 60, "predicted": 2, "confidence": "high"}

        def step(failure, culprit=record, **over):
            node = self.red_rollup([5], culprit=culprit, **over)
            result = train.plan(data([pr_node(5)], [node]), REQUIRED, cfg(), {70: failure})
            self.assertEqual(result["rollup_actions"][0]["action"], "evict")
            live = train.Live(self.REPO, FakeGitHub({}), FakeGitHub({}), cfg())
            with mock.patch("builtins.print") as printed:
                out = train.culprit_step(result, {70: failure}, {}, None, live, cfg(culprit_mode="log"))
            return out, live, [c.args[0] for c in printed.call_args_list]

        out, live, lines = step("test")
        self.assertEqual((out[70]["actual"], out[70]["hit"]), (5, False))
        self.assertEqual(set(live.culprit_outcomes), {70})
        self.assertTrue(any("isolates #5" in line and line.endswith("wrong") for line in lines), lines)
        _, _, lines = step("test", {**record, "predicted": None, "confidence": "none"})
        self.assertTrue(lines[0].endswith("predicted nobody (none): named nobody"), lines)
        # After its one re-run, a member red on infra or another red is not
        # the predicted test's: no outcome.
        out, live, _ = step("red", retries=1)
        self.assertEqual((out, live.culprit_outcomes), ({}, {}))
        # A record not in the shape culprit_step writes is ignored, not trusted.
        for bad in ({**record, "origin": "x -->"}, {**record, "predicted": "2"}, "r60"):
            with self.subTest(bad=bad):
                out, live, _ = step("test", bad)
                self.assertEqual((out, live.culprit_outcomes), ({}, {}))

    def test_the_report_counts_each_prediction_once(self):
        def leaf(origin, predicted, members, author=APP):
            node = rollup_node(80, [(n, sha(n)) for n in members])
            manifest = {**train.parse_manifest(node["body"]), "culprit": {
                "origin": origin, "rollup": 50, "predicted": predicted, "confidence": "medium"}}
            return {"author": {"__typename": "Bot", "login": author}, "body": train.render_manifest(manifest)}

        def marker(origin, predicted, actual):
            return {"author": {"__typename": "Bot", "login": APP + "[bot]"}, "body": train.culprit_marker(
                {"origin": origin, "predicted": predicted, "confidence": "medium", "actual": actual})}

        rollups = [
            leaf("a", 1, [1, 2]), leaf("a", 1, [1]), leaf("a", 1, [2]),  # two halves, one origin
            leaf("b", 3, [3]), leaf("c", None, [5]), leaf("d", 7, [7]),
            leaf("e", 8, [8], author="mallory"),
        ]
        comments = {
            1: [marker("a", 1, 1)], 2: [marker("a", 1, 2)],  # two red members: right
            4: [marker("b", 3, 4)],  # wrong
            5: [marker("c", None, 5)],  # named nobody
            # d: nothing isolated yet
        }
        tally = train.culprit_tally(rollups, comments, APP)
        self.assertEqual(
            {k: tally[k] for k in ("predictions", "right", "wrong", "named nobody", "unresolved", "resolved")},
            {"predictions": 4, "right": 1, "wrong": 1, "named nobody": 1, "unresolved": 1, "resolved": 3},
        )
        self.assertEqual(tally["share_right"], 0.333)
        self.assertEqual(tally["wrong_calls"], [{"origin": "b", "rollup": 50, "predicted": 3, "isolated": [4]}])
        self.assertFalse(tally["gate_met"])

    def test_culprit_report_reads_rollups_then_the_leaves_comments(self):
        record = {"origin": "r60", "rollup": 60, "predicted": 2, "confidence": "high"}
        leaf = self.red_rollup([2], culprit=record)
        nodes = [
            {"number": 71, "state": "CLOSED", "merged": False, "author": BY_APP, "body": leaf["body"]},
            {"number": 72, "state": "MERGED", "merged": True, "author": BY_APP,
             "body": self.red_rollup([1], culprit=record)["body"]},
        ]
        queries = []

        class Reader(train.GitHub):
            def graphql(self, query, optional=(), **variables):
                queries.append((query, variables))
                if "search(" in query:
                    return {"search": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}}
                return {"repository": {"pr2": {"number": 2, "comments": {"nodes": [
                    {"author": BY_APP, "body": train.culprit_marker({**record, "actual": 2})}]}}}}

        out = train.culprit_report(Reader("t", "o/r"), APP, 7, now=1_765_152_000)
        self.assertEqual(out["since"], "2025-12-01T00:00:00Z")
        self.assertIn('label:"devflow:rollup" created:>=2025-12-01T00:00:00Z', queries[0][1]["q"])
        self.assertIn("pr2: pullRequest(number: 2)", queries[1][0], "only the closed, unmerged leaf")
        self.assertNotIn("pr1:", queries[1][0])
        self.assertEqual((out["right"], out["rollups_read"], out["members_read"]), (1, 2, 1))

    def test_a_prediction_error_only_warns_and_changes_nothing(self):
        class Broken:
            def job_logs(self, jobs):
                raise RuntimeError("log gone")

        result = train.plan(data([pr_node(1), pr_node(2)], [self.red_rollup([1, 2])]), REQUIRED, cfg(), {70: "test"})
        live = train.Live(self.REPO, FakeGitHub({}), FakeGitHub({}), cfg())
        live.culprit_halves = {"stale": {}}
        with mock.patch("builtins.print") as printed:
            out = train.culprit_step(result, {70: "test"}, {70: [{"id": 1}]}, Broken(), live, cfg(culprit_mode="log"))
        self.assertEqual(out, {})
        self.assertEqual((live.culprit_halves, live.culprit_outcomes), ({}, {}))
        self.assertIn("prediction skipped", printed.call_args_list[0].args[0])

    def test_the_mode_and_the_allowed_confidence_read_from_the_variables(self):
        for value, mode in (("", "off"), ("log", "log"), (" log ", "log"), ("on", "on"), ("LOG", "off"), ("yes", "off")):
            with self.subTest(value), mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_CULPRIT_MODE": value}):
                self.assertEqual(train.Config().culprit_mode, mode)
        for value, levels in (("", {"high"}), ("high, medium", {"high", "medium"}), ("none,bogus", set())):
            with self.subTest(value), mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_CULPRIT_ON_CONFIDENCE": value}):
                self.assertEqual(train.Config().culprit_on_confidence, levels)
        wf = (SCRIPTS.parent / "workflows" / "devflow-train.yml").read_text()
        env = wf.split("\nenv:\n", 1)[1].split("\njobs:\n", 1)[0]
        for name in ("DEVFLOW_TRAIN_CULPRIT_MODE", "DEVFLOW_TRAIN_CULPRIT_ON_CONFIDENCE"):
            self.assertIn(f"{name}: ${{{{ vars.{name} }}}}", env)

    def split_step(self, mode, members, culprit=None, allowed=("high",), **over):
        """plan() and culprit_step for rollup #70 red on a test in
        accounts/tests/test_signup.py; member 2 changed that test file,
        member 3 a file in its app."""
        nodes = [
            pr_node(n, files=(PREDICT_FILES.get(n, f"futureagi/tracer/m{n}.py"),))
            for n in members
        ]
        config = cfg(culprit_mode=mode, culprit_on_confidence=frozenset(allowed))
        result = train.plan(data(nodes, [self.red_rollup(members, culprit=culprit, **over)]), REQUIRED, config, {70: "test"})
        reader = RedReader(data(), [("repos/o/r/actions/jobs/", shard_log("accounts/tests/test_signup.py::test_a"))])
        live = train.Live(self.REPO, FakeGitHub({}), FakeGitHub({}), config)
        with mock.patch("builtins.print") as printed:
            out = train.culprit_step(result, {70: "test"}, {70: [{"id": 1}]}, reader, live, config)
        return result["rollup_actions"][0], out, live, [c.args[0] for c in printed.call_args_list]

    def test_on_mode_tests_an_allowed_prediction_alone_first(self):
        act, out, live, lines = self.split_step("on", [1, 2, 3, 4])
        self.assertEqual(act["halves"], [[2], [1, 3, 4]])
        self.assertTrue(out[70]["first"])
        self.assertEqual(live.culprit_halves, {"r70": out[70]})
        self.assertIn("it tests #2 alone first", lines[0])
        # Only the halves change: the split is still a split of all members.
        self.assertEqual(act["action"], "split")
        # A confidence outside the allowed set, or log mode, halves as before.
        for mode, allowed in (("on", ("medium",)), ("on", ()), ("log", ("high",))):
            with self.subTest(mode=mode, allowed=allowed):
                act, out, _, lines = self.split_step(mode, [1, 2, 3, 4], allowed=allowed)
                self.assertEqual(act["halves"], [[1, 2], [3, 4]])
                self.assertNotIn("first", out[70])
                self.assertIn("it splits as before", lines[0])

    def test_on_mode_executes_the_member_alone_and_the_rest_as_one_rollup(self):
        nodes = [
            pr_node(1, files=("futureagi/tracer/spans.py",)),
            pr_node(2, files=("futureagi/accounts/tests/test_signup.py",)),
            pr_node(3, files=("frontend/src/a.ts",)),
        ]
        log, _, log_app, _, _ = self.tick("log", nodes, self.red_rollup([1, 2, 3]))
        on, _, on_app, _, _ = self.tick("on", nodes, self.red_rollup([1, 2, 3]))
        self.assertEqual(log["rollup_actions"][0]["halves"], [[1, 2], [3]])
        self.assertEqual(on["rollup_actions"][0]["halves"], [[2], [1, 3]])
        opened = [train.parse_manifest(c[2]["body"]) for c in on_app.calls if c[:2] == ("POST", "repos/o/r/pulls")]
        self.assertEqual([[m["pr"] for m in h["members"]] for h in opened], [[2], [1, 3]])
        self.assertTrue(all(h["culprit"]["first"] and h["parent"] == "r70" for h in opened))
        self.assertFalse(
            [c for c in on_app.calls if c[0] == "POST" and train.RED_LABEL in str(c[2])],
            "nobody is labelled red on a prediction",
        )
        self.assertEqual(
            sorted(str(c) for c in on_app.calls if "/labels" in c[1]),
            sorted(str(c) for c in log_app.calls if "/labels" in c[1]),
        )
        self.assertEqual(
            [c[1] for c in on_app.calls if c[0] == "PATCH"], [c[1] for c in log_app.calls if c[0] == "PATCH"]
        )

    def test_a_wrong_call_falls_back_to_bisection_and_is_recorded(self):
        # Rollup #70 is the rest [1, 3, 4] after #2 was tested alone (and
        # landed). It is red again: it halves, with no second prediction.
        record = {"origin": "r60", "rollup": 60, "predicted": 2, "confidence": "high", "first": True}
        act, out, live, _ = self.split_step("on", [1, 3, 4], culprit=record, allowed=("high", "medium", "low"))
        self.assertEqual(act["halves"], [[1, 3], [4]])
        self.assertEqual(out[70], {k: v for k, v in record.items() if k != "first"}, "first marks only its own split")
        self.assertEqual(live.culprit_halves, {"r70": record})
        # Bisection isolates #4: the outcome reads wrong.
        node = self.red_rollup([4], culprit=record)
        result = train.plan(data([pr_node(4)], [node]), REQUIRED, cfg(culprit_mode="on"), {70: "test"})
        self.assertEqual(result["rollup_actions"][0]["action"], "evict")
        with mock.patch("builtins.print"):
            out = train.culprit_step(result, {70: "test"}, {}, None, live, cfg(culprit_mode="on"))
        self.assertEqual((out[70]["actual"], out[70]["hit"]), (4, False))

    def test_on_mode_changes_no_split_when_a_later_prediction_fails(self):
        nodes = [pr_node(n, files=(PREDICT_FILES.get(n, f"futureagi/tracer/m{n}.py"),)) for n in (1, 2, 3, 5, 6)]
        rollups = [self.red_rollup([1, 2, 3]), rollup_node(71, [(5, sha(5)), (6, sha(6))], checks=RED_CHECKS)]
        config = cfg(culprit_mode="on")
        result = train.plan(data(nodes, rollups), REQUIRED, config, {70: "test", 71: "test"})

        class Reader:
            def job_logs(self, jobs):
                if jobs[0]["id"] == 2:
                    raise RuntimeError("log gone")
                return [shard_log("accounts/tests/test_signup.py::test_a")]

        live = train.Live(self.REPO, FakeGitHub({}), FakeGitHub({}), config)
        with mock.patch("builtins.print"):
            out = train.culprit_step(result, {70: "test", 71: "test"}, {70: [{"id": 1}], 71: [{"id": 2}]},
                                     Reader(), live, config)
        self.assertEqual(out, {})
        self.assertEqual([a["halves"] for a in result["rollup_actions"]], [[[1, 2], [3]], [[5], [6]]])
        self.assertEqual(live.culprit_halves, {})

    def test_a_queue_red_gets_no_prediction(self):
        # A merge group's red may be an entry's ahead: the members are not the only suspects.
        act, out, live, _ = self.split_step("on", [1, 2, 3, 4], removals=1, requeues=1, in_queue=False)
        self.assertEqual((act["action"], act["signal"]), ("split", "queue"))
        self.assertEqual((act["halves"], out, live.culprit_halves), ([[1, 2], [3, 4]], {}, {}))

    def test_on_mode_records_a_right_call_when_the_member_alone_is_red(self):
        record = {"origin": "r60", "rollup": 60, "predicted": 2, "confidence": "high", "first": True}
        node = self.red_rollup([2], culprit=record)
        config = cfg(culprit_mode="on")
        result = train.plan(data([pr_node(2)], [node]), REQUIRED, config, {70: "test"})
        live = train.Live(self.REPO, FakeGitHub({}), FakeGitHub({}), config)
        with mock.patch("builtins.print"):
            out = train.culprit_step(result, {70: "test"}, {}, None, live, config)
        self.assertEqual((result["rollup_actions"][0]["action"], out[70]["hit"]), ("evict", True))
        self.assertIn("actual=2", train.culprit_marker(live.culprit_outcomes[70]))
        self.assertNotIn("tested alone first", train.summary({**result, "mode": "live", "culprit": out}))

    def test_backtest_reads_each_first_split_and_the_trains_record_below_it(self):
        test_red = shard_log("accounts/tests/test_signup.py::test_a")
        other_red = "2026-12-08T09:00:00.0000000Z ##[error]Process completed with exit code 1.\n"
        logs = {80: test_red, 83: test_red, 90: other_red, 100: test_red, 101: other_red, 102: test_red}

        def rollup(number, members, parent=None, merged=False, close=None, author=BY_APP, head=sha,
                   close_author=BY_APP):
            node = rollup_node(number, [(n, head(n)) for n in members])
            manifest = {**train.parse_manifest(node["body"]), "id": f"r{number}", "parent": parent}
            comments = [{"author": close_author, "body": close}] if close else []
            return {"number": number, "merged": merged, "author": author,
                    "body": train.render_manifest(manifest), "comments": {"nodes": comments}}

        def split_into(halves):
            return f"Closed by the batch train: red (checks), split into {halves}."

        nodes = [
            rollup(80, [1, 2, 3], close=split_into([[1, 2], [3]])),
            rollup(81, [1, 2], parent="r80", close=split_into([[1], [2]])),
            rollup(82, [3], parent="r80", merged=True),
            rollup(83, [1], parent="r81", close="Closed by the batch train: #1 is red on its own."),
            rollup(84, [2], parent="r81", merged=True),
            rollup(90, [4, 5], close=split_into([[4], [5]])),
            rollup(95, [6, 7], close=split_into([[6], [7]]), author={"__typename": "User", "login": APP}),
            # #8 leaves alone, but on a red that is not a test red: no truth.
            rollup(100, [8, 9], close=split_into([[8], [9]])),
            rollup(101, [8], parent="r100", close="Closed by the batch train: #8 is red on its own."),
            # Anyone can comment: a user's close line isolates nobody.
            rollup(102, [9], parent="r100", close="Closed by the batch train: #9 is red on its own.",
                   close_author={"__typename": "User", "login": APP}),
            # #9 landed earlier, and later at another head: neither is this head landing green.
            rollup(78, [9], merged=True),
            rollup(103, [9], merged=True, head=lambda n: sha(n + 5000)),
        ]
        files = {1: ["futureagi/accounts/tests/test_signup.py"], 2: ["futureagi/tracer/x.py"], 3: ["docs/a.md"],
                 8: ["futureagi/accounts/tests/test_signup.py"]}

        class Reader(train.GitHub):
            def graphql(self, query, optional=(), **variables):
                if "search(" in query:
                    return {"search": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}}
                numbers = [int(n) for n in re.findall(r"pullRequest\(number: (\d+)\)", query)]
                return {"repository": {f"pr{n}": {"number": n, "changedFiles": len(files.get(n, [])),
                                                  "files": {"nodes": [{"path": p} for p in files.get(n, [])]}}
                                       for n in numbers}}

            def request(self, method, path, body=None, raw=False):
                self.calls += 1
                head = re.search(r"head_sha=([0-9a-f]{40})", path)
                if head:
                    number = int(head.group(1), 16)
                    head_repo = {"full_name": "o/r"}
                    return 200, {"workflow_runs": [{"id": number, "conclusion": "failure",
                                                    "head_repository": head_repo,
                                                    "path": ".github/workflows/backend-ci.yml"}]}
                run = re.search(r"actions/runs/(\d+)/jobs", path)
                if run:
                    return 200, {"jobs": [failed_job(int(run.group(1)) * 10, SHARD),
                                          failed_job(1, "Backend Tests Pass")]}
                job = re.search(r"actions/jobs/(\d+)/logs", path)
                return 200, logs[int(job.group(1)) // 10]

        out = train.culprit_backtest(Reader("t", "o/r"), APP, "2026-12-06", REQUIRED, [])
        rows = {r["rollup"]: r for r in out["rows"]}
        self.assertEqual(set(rows), {80, 90, 100}, "first splits only, by the train")
        self.assertEqual((rows[80]["predicted"], rows[80]["confidence"], rows[80]["verdict"]), (1, "high", "right"))
        self.assertEqual((rows[80]["isolated"], rows[80]["landed"]), ([1], [2, 3]))
        self.assertEqual(rows[90]["verdict"], "not a test red")
        self.assertEqual((rows[100]["predicted"], rows[100]["isolated"], rows[100]["verdict"]), (8, [], "unresolved"))
        self.assertEqual(rows[100]["landed"], [])
        self.assertEqual((out["resolved"], out["right"], out["wrong"], out["qualifying_levels"]), (1, 1, 0, ["high"]))
        # The same head landed green later: a call naming it is wrong.
        self.assertEqual(train.backtest_verdict({"predicted": 2}, set(), {2}), "wrong")
        self.assertEqual(train.backtest_verdict({"predicted": None}, {1}, set()), "named nobody")
        self.assertEqual(train.backtest_verdict({"predicted": 2}, set(), {3}), "unresolved")
        self.assertEqual(train.backtest_verdict({"predicted": 2}, {1}, set()), "unresolved", "two can be red")
        skipped = train.culprit_backtest(Reader("t", "o/r"), APP, "2026-12-06", REQUIRED, [], budget=0)
        self.assertEqual({r["verdict"] for r in skipped["rows"]}, {"skipped: REST budget"})


class AntiChurnAndSafetyFixes(unittest.TestCase):
    """Commit 1: stale_members self-sabotage, duplicate split guard, base-red
    singleton suspect quarantine, and immediate enqueue over running
    non-required checks."""

    def test_auto_merge_on_pre_queue_rollup_member_does_not_rebuild(self):
        rollup = rollup_node(70, [(1, sha(1)), (2, sha(2))])
        prs = [pr_node(1, autoMergeRequest={"enabledAt": "2026-12-09T10:00:00Z"}), pr_node(2)]
        out = train.plan(data(prs, [rollup]), REQUIRED, cfg())
        self.assertEqual(out["rollup_actions"], [{"action": "enqueue", "rollup": 70}])

    def test_train_hold_remains_immediate_and_fail_closed(self):
        for in_q in (False, True):
            with self.subTest(in_queue=in_q):
                rollup = rollup_node(70, [(1, sha(1)), (2, sha(2))], in_queue=in_q)
                prs = [
                    pr_node(1, labels=(train.HOLD_LABEL,), autoMergeRequest={"enabledAt": "x"}),
                    pr_node(2),
                ]
                out = train.plan(
                    data(prs, [rollup], queue=[70] if in_q else []),
                    REQUIRED,
                    cfg(adopt_queued=True),
                )
                self.assertEqual(
                    out["rollup_actions"],
                    [{"action": "rebuild", "drop": [1], "rollup": 70}],
                )

    def test_manually_queued_member_behind_active_round_is_dequeued_in_place(self):
        # Queue has build=2 -> floor=4; PR #105 sits at position 5 (adoptable).
        # Rollup #70 already holds #105 and #2: keep #70 open and dequeue #105
        # instead of closing #70 and rebuilding from scratch.
        queue_entries = [
            {
                "position": i,
                "state": "AWAITING_CHECKS" if i <= 2 else "QUEUED",
                "jump": False,
                "solo": False,
                "pullRequest": {"number": 100 + i, "headRefOid": sha(100 + i)},
            }
            for i in range(1, 6)
        ]
        rollup = rollup_node(70, [(105, sha(105)), (2, sha(2))])
        pr105 = pr_node(105, isInMergeQueue=True, autoMergeRequest={"enabledAt": "x"})
        payload = data([pr105, pr_node(2)], [rollup])
        payload["repository"]["mergeQueue"]["entries"]["nodes"] = queue_entries
        payload["repository"]["mergeQueue"]["configuration"] = {
            "mergeMethod": "MERGE",
            "maximumEntriesToBuild": 2,
        }
        out = train.plan(payload, REQUIRED, cfg(adopt_queued=True))
        act = out["rollup_actions"][0]
        self.assertEqual(act["action"], "enqueue")
        self.assertEqual([e["pr"] for e in act["dequeue_members"]], [105])

        # Front of queue (position 1 <= floor) or jump=True or 2nd manual enqueue
        # (adopted_sha == head_sha) still rebuilds cleanly.
        for label, mutate in (
            ("front_of_queue", lambda p, n: p["repository"]["mergeQueue"]["entries"]["nodes"][0].update(
                {"pullRequest": {"number": 105, "headRefOid": sha(105)}}
            ) or p["repository"]["mergeQueue"]["entries"]["nodes"].pop()),
            ("jump", lambda p, n: p["repository"]["mergeQueue"]["entries"]["nodes"][4].update({"jump": True})),
            ("already_adopted_once", lambda p, n: n["comments"]["nodes"].append({
                "body": f"<!-- devflow-train:adopted pr=105 sha={sha(105)} -->",
                "author": {"__typename": "Bot", "login": APP},
            })),
        ):
            with self.subTest(label):
                p2 = data(
                    [pr_node(105, isInMergeQueue=True), pr_node(2)],
                    [rollup_node(70, [(105, sha(105)), (2, sha(2))])],
                )
                p2["repository"]["mergeQueue"]["entries"]["nodes"] = [dict(e) for e in queue_entries]
                p2["repository"]["mergeQueue"]["configuration"] = {
                    "mergeMethod": "MERGE",
                    "maximumEntriesToBuild": 2,
                }
                mutate(p2, p2["repository"]["admitted"]["nodes"][0])
                out2 = train.plan(p2, REQUIRED, cfg(adopt_queued=True))
                self.assertEqual(
                    out2["rollup_actions"][0],
                    {"action": "rebuild", "drop": [105], "rollup": 70},
                )

    def test_execute_split_skips_already_open_half_and_avoids_duplicate_children(self):
        # Reproduces the #7649 -> #7657/#7659 duplicate-split race: half [5366, 6061]
        # already opened for parent r7649 before a retry calls execute() on split.
        parent = rollup_node(7649, [(n, sha(n)) for n in (5366, 6061, 7163, 7302)])
        existing_half = rollup_node(7657, [(5366, sha(5366)), (6061, sha(6061))])
        m = train.parse_manifest(existing_half["body"])
        m["parent"] = "r7649"
        existing_half["body"] = train.render_manifest(m)

        opened = []

        class SpyLive(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                opened.append(([x["number"] for x in members], parent))
                return {"opened": 7660}

            def close(self, rollup, reason):
                opened.append(("closed", rollup["number"]))

        members_map = {n: view(pr_node(n)) for n in (5366, 6061, 7163, 7302)}
        rollups_map = {
            7649: train.rollup_view(parent, cfg(), REQUIRED),
            7657: train.rollup_view(existing_half, cfg(), REQUIRED),
        }
        result = {
            "rollup_actions": [
                {
                    "action": "split",
                    "rollup": 7649,
                    "signal": "checks",
                    "halves": [[5366, 6061], [7163, 7302]],
                }
            ],
            "label_changes": [],
            "migration_clashes": [],
            "solo": [],
            "batches": [],
            "paused_by": [],
            "_members": members_map,
            "_rollups": rollups_map,
        }
        train.execute(result, SpyLive("o/r", FakeGitHub({}), FakeGitHub({}), cfg()), {})
        self.assertEqual(opened, [([7163, 7302], "r7649"), ("closed", 7649)])

    def test_base_red_on_singleton_split_child_quarantines_head_until_new_push(self):
        # Singleton split child (parent != None) closed by base-red posts hidden
        # suspect marker (NO train:red label); non-split and multi-member do not.
        red_checks = [run("Backend Tests Pass", "FAILURE")] + green()[1:]
        child = rollup_node(7535, [(7305, sha(7305))], checks=red_checks)
        m = train.parse_manifest(child["body"])
        m["parent"] = "r7524"
        child["body"] = train.render_manifest(m)

        multi_child = rollup_node(7528, [(5749, sha(5749)), (6143, sha(6143))], checks=red_checks)
        mm = train.parse_manifest(multi_child["body"])
        mm["parent"] = "r7502"
        multi_child["body"] = train.render_manifest(mm)

        prs = [pr_node(7305), pr_node(5749), pr_node(6143)]
        planned = train.plan(
            data(prs, [child, multi_child], base_red=[7540]),
            REQUIRED,
            cfg(),
            {7535: "test", 7528: "test"},
        )
        acts = {a["rollup"]: a for a in planned["rollup_actions"]}
        self.assertEqual(acts[7535]["suspect"], {"pr": 7305, "sha": sha(7305)})
        self.assertNotIn("suspect", acts[7528])

        app = FakeGitHub({})
        train.execute(planned, train.Live("o/r", app, FakeGitHub({}), cfg()), {})
        suspect_comments = [
            c[2]["body"] for c in app.calls if c[:2] == ("POST", "repos/o/r/issues/7305/comments")
        ]
        self.assertEqual(len(suspect_comments), 1)
        self.assertIn(f"<!-- devflow-train:suspect pr=7305 sha={sha(7305)} -->", suspect_comments[0])
        self.assertFalse([c for c in app.calls if "/labels" in c[1]], "no train:red label on base-red")

        # Once dev recovers, #7305 on the same head goes Alone (never poisons a batch).
        quarantined = pr_node(7305)
        quarantined["comments"]["nodes"].append({
            "body": suspect_comments[0],
            "author": {"__typename": "Bot", "login": APP},
        })
        recovered = train.plan(
            data([quarantined, pr_node(1), pr_node(2), pr_node(3)]),
            REQUIRED,
            cfg(min_batch=3),
        )
        self.assertEqual(recovered["batches"], [[1, 2, 3]])
        self.assertEqual([s["pr"] for s in recovered["solo"]], [7305])
        self.assertIn("split rollup before base-red", recovered["excluded"][7305])

        # Pushing a new head clears the suspect quarantine automatically.
        pushed = pr_node(7305, head=sha(73051))
        pushed["comments"]["nodes"].append({
            "body": suspect_comments[0],
            "author": {"__typename": "Bot", "login": APP},
        })
        rebatched = train.plan(
            data([pushed, pr_node(1), pr_node(2)]),
            REQUIRED,
            cfg(min_batch=3),
        )
        self.assertEqual(rebatched["batches"], [[1, 2, 7305]])
        self.assertEqual(rebatched["solo"], [])

    def test_dequeue_from_rollup_fails_closed_on_active_queue_state_or_moved_head(self):
        entry = {
            "pr": 105,
            "id": "PR_105",
            "head_sha": sha(105),
            "position": 5,
            "queue": 6,
        }
        rollup = train.rollup_view(
            rollup_node(70, [(105, sha(105)), (2, sha(2))]), cfg(), REQUIRED
        )

        def make_actions(nodes_by_pr):
            class StateReader(FakeGitHub):
                def graphql(self, query, **variables):
                    super().graphql(query, **variables)
                    return {"repository": {f"pr{n}": node for n, node in nodes_by_pr.items()}}

            return StateReader({})

        class NoEnqueueLive(train.Live):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.enqueued = []

            def enqueue(self, r):
                self.enqueued.append(r["number"])

        # Active queue states (AWAITING_CHECKS / MERGEABLE / LOCKED) or moved head
        # must fail closed (False), make zero dequeue calls, and skip enqueueing #70.
        for label, node in (
            (
                "awaiting_checks",
                {"number": 105, "headRefOid": sha(105), "mergeQueueEntry": {"state": "AWAITING_CHECKS"}},
            ),
            (
                "mergeable",
                {"number": 105, "headRefOid": sha(105), "mergeQueueEntry": {"state": "MERGEABLE"}},
            ),
            (
                "moved_head_queued",
                {"number": 105, "headRefOid": sha(999), "mergeQueueEntry": {"state": "QUEUED"}},
            ),
            (
                "moved_head_absent",
                {"number": 105, "headRefOid": sha(999), "mergeQueueEntry": None},
            ),
        ):
            with self.subTest(label):
                app = FakeGitHub({})
                actions = make_actions({105: node})
                live = train.Live("o/r", app, actions, cfg(adopt_queued=True))
                self.assertFalse(live.dequeue_from_rollup(rollup, [dict(entry)]))
                self.assertEqual(app.calls, [])

                # execute() must NOT enqueue rollup #70 when dequeue_from_rollup returns False.
                live2 = NoEnqueueLive("o/r", FakeGitHub({}), make_actions({105: node}), cfg(adopt_queued=True))
                result = {
                    "rollup_actions": [
                        {"action": "enqueue", "rollup": 70, "dequeue_members": [dict(entry)]}
                    ],
                    "label_changes": [],
                    "migration_clashes": [],
                    "solo": [],
                    "batches": [],
                    "paused_by": [],
                    "_members": {105: view(pr_node(105)), 2: view(pr_node(2))},
                    "_rollups": {70: rollup},
                }
                train.execute(result, live2, {})
                self.assertEqual(live2.enqueued, [])

        # Multi-member atomic preflight: if #106 moved to AWAITING_CHECKS, #105 is NOT dequeued.
        entry106 = {"pr": 106, "id": "PR_106", "head_sha": sha(106), "position": 6, "queue": 6}
        app_multi = FakeGitHub({})
        live_multi = train.Live(
            "o/r",
            app_multi,
            make_actions(
                {
                    105: {"number": 105, "headRefOid": sha(105), "mergeQueueEntry": {"state": "QUEUED"}},
                    106: {"number": 106, "headRefOid": sha(106), "mergeQueueEntry": {"state": "AWAITING_CHECKS"}},
                }
            ),
            cfg(adopt_queued=True),
        )
        self.assertFalse(live_multi.dequeue_from_rollup(rollup, [dict(entry), dict(entry106)]))
        self.assertEqual(app_multi.calls, [])

        # Safely absent (state is None) on the planned head returns True cleanly.
        app_absent = FakeGitHub({})
        live_absent = train.Live(
            "o/r",
            app_absent,
            make_actions({105: {"number": 105, "headRefOid": sha(105), "mergeQueueEntry": None}}),
            cfg(adopt_queued=True),
        )
        self.assertTrue(live_absent.dequeue_from_rollup(rollup, [dict(entry)]))
        self.assertEqual(app_absent.calls, [])


class SmartBoarder(unittest.TestCase):
    """Commit 2: file-disjointness across concurrent rollups/queue entries,
    homogeneous frontend/backend/cache_buster lanes, risk-aware batch caps,
    and TRAIN_BATCHABLE_FLOOR_FILES."""

    NOW = train.iso_seconds("2026-12-09T18:00:00Z")

    def test_pr_fields_include_risk_scalars_and_member_view_defaults_safely(self):
        for field in ("additions", "deletions", "createdAt"):
            self.assertIn(field, train.PR_FIELDS)
        bare = view(pr_node(1))
        self.assertEqual((bare["additions"], bare["deletions"], bare["created_at"]), (0, 0, ""))
        rich = view(pr_node(2, additions=700, deletions=450, createdAt="2026-12-08T10:00:00Z"))
        self.assertEqual(
            (rich["additions"], rich["deletions"], rich["created_at"]),
            (700, 450, "2026-12-08T10:00:00Z"),
        )
        self.assertTrue(train.is_risky_member(rich, self.NOW))
        self.assertFalse(train.is_risky_member(bare, self.NOW))

    def test_cross_rollup_and_queue_file_mutex_defers_overlap_unless_overdue(self):
        hot = "api_contracts/openapi/swagger.json"
        # Open kept rollup #70 touches `hot`; candidate #3 also touches `hot`,
        # while #4/#5/#6 touch disjoint files.
        rollup = rollup_node(70, [(1, sha(1)), (2, sha(2))])
        prs = [
            pr_node(1, files=(hot,)),
            pr_node(2, files=("futureagi/a.py",)),
            pr_node(3, files=(hot,)),
            pr_node(4, files=("futureagi/b.py",)),
            pr_node(5, files=("futureagi/c.py",)),
            pr_node(6, files=("futureagi/d.py",)),
        ]
        # Give #3 a fresh check completion time so it is not overdue.
        fresh_done = "2026-12-09T17:50:00Z"
        for p in prs:
            p["_check_runs"] = [
                run(r["context"], started=fresh_done) for r in REQUIRED
            ]
        out = train.plan(data(prs, [rollup], now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=5))
        self.assertEqual(out["batches"], [[4, 5, 6]])
        self.assertIn("rollup #70", out["excluded"][3])
        self.assertIn(hot, out["excluded"][3])

        # Active queue entry #99 also blocks overlapping candidate #3.
        q_entry = {
            "position": 1,
            "state": "AWAITING_CHECKS",
            "jump": False,
            "solo": False,
            "pullRequest": {"number": 99, "files": {"nodes": [{"path": hot, "changeType": "MODIFIED"}]}},
        }
        payload_q = data(prs[2:], [], now=self.NOW)
        payload_q["repository"]["mergeQueue"]["entries"]["nodes"] = [q_entry]
        out_q = train.plan(payload_q, REQUIRED, cfg(min_batch=3, max_batch=5))
        self.assertEqual(out_q["batches"], [[4, 5, 6]])
        self.assertIn("the queue (#99)", out_q["excluded"][3])

        # Once #3 has waited past max_wait_min (overdue), it is not starved.
        stale_done = "2026-12-09T15:00:00Z"
        prs[2]["_check_runs"] = [run(r["context"], started=stale_done) for r in REQUIRED]
        prs[2]["reviews"]["nodes"][1]["submittedAt"] = stale_done
        out_overdue = train.plan(data(prs, [rollup], now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=5))
        self.assertNotIn(3, out_overdue["excluded"])
        self.assertIn(3, out_overdue["batches"][0])

    def test_closing_rollup_does_not_block_its_freed_members_from_rebatching(self):
        # Rollup #70 is rebuilding because #1 moved; freed #2 touches the same
        # file as #70 did and must re-batch immediately alongside #3 and #4.
        moved = without_person(pr_node(1, head=sha(111), files=("futureagi/shared.py",)))
        moved["reviews"]["nodes"][0]["commit"]["oid"] = sha(1)
        rollup = rollup_node(70, [(1, sha(1)), (2, sha(2))])
        prs = [
            moved,
            pr_node(2, files=("futureagi/shared.py",)),
            pr_node(3, files=("futureagi/other3.py",)),
            pr_node(4, files=("futureagi/other4.py",)),
        ]
        out = train.plan(data(prs, [rollup], now=self.NOW), REQUIRED, cfg(min_batch=3, max_batch=5))
        self.assertEqual(out["rollup_actions"][0]["action"], "rebuild")
        self.assertEqual(out["batches"], [[2, 3, 4]])

    def test_rebuilding_in_queue_rollup_frees_files_and_queue_claims_rename_sources(self):
        # In-queue rollup #70 holds #1 (now train:hold -> rebuild) and #2 (touches
        # shared.py); #70 is also listed in mergeQueue.entries with shared.py.
        # Because #70 is rebuilding this tick, file_claims must ignore #70 in
        # mergeQueue so freed #2 re-batches immediately with #3 and #4.
        hot = "futureagi/shared.py"
        rollup = rollup_node(70, [(1, sha(1)), (2, sha(2))], in_queue=True)
        prs = [
            pr_node(1, labels=(train.HOLD_LABEL,), files=(hot,)),
            pr_node(2, files=(hot,)),
            pr_node(3, files=("futureagi/other3.py",)),
            pr_node(4, files=("futureagi/other4.py",)),
        ]
        fresh_done = "2026-12-09T17:50:00Z"
        for p in prs:
            p["_check_runs"] = [run(r["context"], started=fresh_done) for r in REQUIRED]
        payload = data(prs, [rollup], now=self.NOW)
        payload["repository"]["mergeQueue"]["entries"]["nodes"] = [
            {
                "position": 1,
                "state": "AWAITING_CHECKS",
                "jump": False,
                "solo": False,
                "pullRequest": {
                    "number": 70,
                    "files": {"nodes": [{"path": hot, "changeType": "MODIFIED"}]},
                },
            }
        ]
        out = train.plan(payload, REQUIRED, cfg(min_batch=3, max_batch=5))
        self.assertEqual(out["rollup_actions"][0], {"action": "rebuild", "drop": [1], "rollup": 70})
        self.assertEqual(out["batches"], [[2, 3, 4]])
        self.assertNotIn(2, out["excluded"])

        # Non-rollup queued PR #99 present in `live` with a rename source
        # (_previous_paths) claims the old path too, deferring candidate #10.
        queued_pr = pr_node(99, isInMergeQueue=True, files=("futureagi/new_name.py",))
        queued_pr["_previous_paths"] = ["futureagi/old_name.py"]
        cand_old = pr_node(10, files=("futureagi/old_name.py",))
        cands = [
            cand_old,
            pr_node(11, files=("futureagi/c11.py",)),
            pr_node(12, files=("futureagi/c12.py",)),
            pr_node(13, files=("futureagi/c13.py",)),
        ]
        for p in [queued_pr, *cands]:
            p["_check_runs"] = [run(r["context"], started=fresh_done) for r in REQUIRED]
        payload_r = data([queued_pr, *cands], [], now=self.NOW)
        payload_r["repository"]["mergeQueue"]["entries"]["nodes"] = [
            {
                "position": 1,
                "state": "AWAITING_CHECKS",
                "jump": False,
                "solo": False,
                "pullRequest": {
                    "number": 99,
                    "files": {"nodes": [{"path": "futureagi/new_name.py", "changeType": "RENAMED"}]},
                },
            }
        ]
        out_r = train.plan(payload_r, REQUIRED, cfg(min_batch=3, max_batch=5))
        self.assertEqual(out_r["batches"], [[11, 12, 13]])
        self.assertIn("futureagi/old_name.py", out_r["excluded"][10])
        self.assertIn("the queue (#99)", out_r["excluded"][10])

    def test_intra_tick_file_disjointness_and_same_batch_min_fallback(self):
        # #1 and #2 both touch separate_evals.py; #3/#4/#5/#6/#7 are disjoint.
        # Batch 1 takes [1, 3, 4], claiming separate_evals.py so Batch 2 does
        # NOT put #2 in a competing concurrent rollup!
        shared = "futureagi/model_hub/views/separate_evals.py"
        members = [
            view(pr_node(1, files=(shared,))),
            view(pr_node(2, files=(shared,))),
            view(pr_node(3, files=("futureagi/a.py",))),
            view(pr_node(4, files=("futureagi/b.py",))),
            view(pr_node(5, files=("futureagi/c.py",))),
            view(pr_node(6, files=("futureagi/d.py",))),
            view(pr_node(7, files=("futureagi/e.py",))),
        ]
        batches = train.plan_batches(members, slots=2, max_batch=3, min_batch=3)
        self.assertEqual([[m["number"] for m in b] for b in batches], [[1, 3, 4], [5, 6, 7]])

        # When ONLY 3 overlapping PRs exist (no disjoint partners), Pass 2 puts
        # them in ONE batch so open_rollup tests their merge immediately in 1s.
        only_shared = [view(pr_node(n, files=(shared,))) for n in (1, 2, 3)]
        single = train.plan_batches(only_shared, slots=2, max_batch=3, min_batch=3)
        self.assertEqual([[m["number"] for m in b] for b in single], [[1, 2, 3]])

    def test_lane_separation_and_overdue_donor_fallback(self):
        fe = [view(pr_node(n, files=(f"frontend/src/p{n}.tsx",))) for n in (1, 2, 3)]
        be = [view(pr_node(n, files=(f"futureagi/b{n}.py",))) for n in (4, 5, 6, 7)]
        cb = [
            view(pr_node(8, files=("futureagi/tracer/migrations/0155_a.py",))),
            view(pr_node(9, files=("e2e/stack/docker-compose.e2e.yml",))),
            view(pr_node(10, files=("frontend/yarn.lock",))),
        ]
        # Interleaved input order -> 3 pure homogeneous batches!
        mixed = [fe[0], be[0], cb[0], fe[1], be[1], cb[1], fe[2], be[2], cb[2], be[3]]
        batches = train.plan_batches(mixed, slots=4, max_batch=5, min_batch=3)
        self.assertEqual(
            [[m["number"] for m in b] for b in batches],
            [[1, 2, 3], [4, 5, 6, 7], [8, 9, 10]],
        )

        # Two fresh FE PRs wait for a 3rd FE PR instead of dragging into backend.
        wait_fe = train.plan_batches(fe[:2] + be, slots=4, max_batch=5, min_batch=3)
        self.assertEqual([[m["number"] for m in b] for b in wait_fe], [[4, 5, 6, 7]])

        # Once one FE PR is overdue, donor stealing pulls 1 from the 4-PR backend
        # batch so the overdue FE PR lands without starving.
        overdue_fe = train.plan_batches(
            fe[:2] + be, slots=4, max_batch=5, min_batch=3, overdue=frozenset({1})
        )
        self.assertEqual(
            [[m["number"] for m in b] for b in overdue_fe],
            [[4, 5, 6], [7, 1, 2]],
        )

    def test_overdue_small_lane_not_starved_when_slots_are_tight(self):
        fe = [view(pr_node(n, files=(f"frontend/src/p{n}.tsx",))) for n in (1, 2, 9)]
        be = [view(pr_node(n, files=(f"futureagi/b{n}.py",))) for n in (3, 4, 5, 6, 7, 8)]

        # slots=1 with overdue FE#1 + FE#2 and 3 fresh BE PRs: FE#1 must NOT starve.
        b_tight = train.plan_batches(
            fe[:2] + be[:3], slots=1, max_batch=5, min_batch=3, overdue=frozenset({1})
        )
        self.assertEqual(len(b_tight), 1)
        self.assertIn(1, [m["number"] for m in b_tight[0]])

        # Reversed input order + tight max_batch=3: FE#1 still prioritized over fresh BE.
        b_rev = train.plan_batches(
            be[:3] + fe[:2], slots=1, max_batch=3, min_batch=3, overdue=frozenset({1})
        )
        self.assertEqual([[m["number"] for m in b] for b in b_rev], [[1, 2, 3]])

        # slots=2 with 6 BE PRs: BE takes 1 pure slot, reserving slot 2 for overdue FE#1.
        b_two = train.plan_batches(
            be + fe[:2], slots=2, max_batch=3, min_batch=3, overdue=frozenset({1})
        )
        self.assertEqual([[m["number"] for m in b] for b in b_two], [[3, 4, 5], [1, 2, 6]])

        # When the overdue lane CAN fill min_batch homogeneously, it takes slot 1 cleanly.
        b_pure = train.plan_batches(
            be[:3] + fe, slots=1, max_batch=5, min_batch=3, overdue=frozenset({1})
        )
        self.assertEqual([[m["number"] for m in b] for b in b_pure], [[1, 2, 9]])

    def test_risky_members_cap_batch_at_three_without_blaming_clean_batches(self):
        fresh = "2026-12-09T12:00:00Z"
        stale = "2026-12-07T10:00:00Z"
        clean = [view(pr_node(n, additions=50, deletions=20, createdAt=fresh)) for n in (1, 2, 3, 4, 5)]
        large = view(pr_node(6, additions=800, deletions=400, createdAt=fresh))
        old = view(pr_node(7, additions=20, deletions=10, createdAt=stale))
        wide = view(pr_node(8, additions=10, deletions=10, createdAt=fresh, changedFiles=120))

        # Large PR first -> its batch caps at 3; remaining clean PRs stay separate.
        b1 = train.plan_batches([large] + clean, slots=2, max_batch=5, min_batch=3, now=self.NOW)
        self.assertEqual([[m["number"] for m in b] for b in b1], [[6, 1, 2], [3, 4, 5]])

        # Clean PRs fill up to 5; stale PR does NOT get stuffed into a >3 clean batch.
        b2 = train.plan_batches(clean[:4] + [old, clean[4]], slots=2, max_batch=5, min_batch=3, now=self.NOW)
        self.assertEqual([[m["number"] for m in b] for b in b2], [[1, 2, 3, 4, 5]])

        # Wide (>100 changedFiles) PR also triggers risky cap of 3.
        b3 = train.plan_batches([wide] + clean[:4], slots=1, max_batch=5, min_batch=3, now=self.NOW)
        self.assertEqual([[m["number"] for m in b] for b in b3], [[8, 1, 2]])

    def test_batchable_floor_inventory_files_require_human_approval_and_ride_batches(self):
        for path in sorted(train.TRAIN_BATCHABLE_FLOOR_FILES):
            with self.subTest(path=path):
                # Human write-access approved (default pr_node has bob with write):
                # allowed into a batch!
                human = pr_node(10, files=(path, "futureagi/feature.py"))
                self.assertIsNone(train.exclusion(view(human), cfg(), {}))

                # Bot-only approved (no human writer approval): STILL forced Alone!
                bot_only = without_person(pr_node(11, files=(path,)))
                bot_only["reviews"]["nodes"].append(
                    {
                        "state": "APPROVED",
                        "commit": {"oid": sha(11)},
                        "author": {"__typename": "Bot", "login": "futureagi-devflow-approver"},
                    }
                )
                reason = train.exclusion(view(bot_only), cfg(approver="futureagi-devflow-approver"), {})
                self.assertIsInstance(reason, train.Alone)
                self.assertIn("high-risk path", reason)

        # Real scripts under e2e/scripts/ remain forced Alone even with human approval.
        script_pr = pr_node(12, files=("e2e/scripts/shard-report.mjs",))
        reason = train.exclusion(view(script_pr), cfg(), {})
        self.assertIsInstance(reason, train.Alone)
        self.assertIn("high-risk path", reason)

        # A PR touching BOTH an allowlisted inventory file AND another floor path
        # (e.g. a workflow) MUST still route Alone even with human write approval.
        mixed_floor = pr_node(
            13,
            files=(
                "e2e/scripts/fixtures/backend-request-sites.tsv",
                ".github/workflows/e2e-ci.yml",
            ),
        )
        mixed_reason = train.exclusion(view(mixed_floor), cfg(), {})
        self.assertIsInstance(mixed_reason, train.Alone)
        self.assertIn("high-risk path", mixed_reason)


class FastTick(unittest.TestCase):
    """Slow-tick safeguards and per-tick observability: consistent read_at
    clock, unread solo_red caching, and breaker_calls reporting."""

    def unmergeable_payload(self):
        node = rollup_node(70, [(1, sha(1)), (2, sha(2))], in_queue=True)
        payload = data([pr_node(1), pr_node(2)], [node], base_red=[7540])
        payload["repository"]["mergeQueue"]["entries"]["nodes"] = [
            {"position": 1, "state": "AWAITING_CHECKS", "headCommit": {"oid": "g9"},
             "pullRequest": {"number": 9, "headRefOid": sha(9), "files": {"nodes": []}}},
            {"position": 6, "state": "UNMERGEABLE", "headCommit": None,
             "pullRequest": {"number": 70, "headRefOid": sha(70), "files": {"nodes": []}}},
        ]
        return payload

    def test_slow_tick_over_unmergeable_seconds_does_not_rebuild_on_first_sighting(self):
        app = CountingApp()
        live = train.Live("o/r", app, FakeGitHub({}), cfg(conflict_check="on"))
        clock = [1_800_000_000.0]

        class Slow(RedReader):
            def attach_checks(self, d, required, c):
                clock[0] += train.UNMERGEABLE_SECONDS + 220  # 400 s tick

        with mock.patch.object(train.time, "time", lambda: clock[0]), mock.patch("sys.stdout"):
            first = train.tick(Slow(self.unmergeable_payload(), []), REQUIRED, cfg(conflict_check="on"), live)
            self.assertEqual(first["rollup_actions"], [{"action": "wait", "rollup": 70}])
            self.assertEqual(live.unmergeable, {70: 1_800_000_000.0})
            self.assertEqual(app.log, [], "first sighting must wait even on a >180 s tick")
            second = train.tick(RedReader(self.unmergeable_payload(), []), REQUIRED, cfg(conflict_check="on"), live)
        self.assertEqual(second["rollup_actions"], [
            {"action": "rebuild", "drop": [], "why": "unmergeable in the merge queue for 6 min", "rollup": 70}
        ])
        self.assertIn(("GRAPHQL", "dequeuePullRequest", {"id": "PR_70"}), app.log)
        self.assertIn(("PATCH", "repos/o/r/pulls/70", {"state": "closed"}), app.log)

    def test_solo_red_unread_cache_skips_repeat_scans_and_invalidates_on_change(self):
        listing = "repos/o/r/actions/runs?event=merge_group&per_page=100&page="
        other = [{"id": i, "conclusion": "success", "created_at": "2026-12-08T11:00:00Z",
                  "head_sha": sha(i), "head_branch": f"gh-readonly-queue/dev/pr-9-{sha(i)}",
                  "workflow_id": i} for i in range(100)]

        def solo_node(head_num, removed_at):
            n = pr_node(21, files=(".github/workflows/x.yml",))
            n["headRefOid"] = sha(head_num)
            for r in n["reviews"]["nodes"]:
                r["commit"] = {"oid": sha(head_num)}
            n["comments"] = {"nodes": [
                comment_by_train(f"sent alone\n\n<!-- devflow-train:solo pr=21 sha={sha(head_num)} -->", 1)
            ]}
            n["timelineItems"] = {"nodes": [
                {"__typename": "AddedToMergeQueueEvent"},
                {"__typename": "RemovedFromMergeQueueEvent", "reason": "FAILED_CHECKS",
                 "createdAt": removed_at, "actor": {"__typename": "Bot", "login": "github-merge-queue"}},
            ]}
            return n

        routes = [(listing + str(i), {"workflow_runs": other}) for i in range(1, train.QUEUE_RUN_PAGES + 1)]
        reader = RedReader(data(admitted=[solo_node(21, "2026-12-08T10:00:00Z")]), routes)

        with mock.patch("sys.stdout"):
            t1 = train.tick(reader, REQUIRED, cfg(), None)
        self.assertEqual(t1["excluded"][21], train.SOLO_RED_UNREAD)
        self.assertEqual(sum(p.startswith(listing) for p in reader.paths), train.QUEUE_RUN_PAGES)
        self.assertIn(21, reader.solo_red_unread)

        # Tick 2: same head_sha and queue_last -> cached unread, zero merge_group scans.
        reader.paths.clear()
        reader.payload = data(admitted=[solo_node(21, "2026-12-08T10:00:00Z")])
        with mock.patch("sys.stdout"):
            t2 = train.tick(reader, REQUIRED, cfg(), None)
        self.assertEqual(t2["excluded"][21], train.SOLO_RED_UNREAD)
        self.assertEqual(sum(p.startswith(listing) for p in reader.paths), 0)

        # Tick 3: queue_last changes -> cache invalidated, scans again.
        reader.paths.clear()
        reader.payload = data(admitted=[solo_node(21, "2026-12-08T10:30:00Z")])
        with mock.patch("sys.stdout"):
            t3 = train.tick(reader, REQUIRED, cfg(), None)
        self.assertEqual(t3["excluded"][21], train.SOLO_RED_UNREAD)
        self.assertEqual(sum(p.startswith(listing) for p in reader.paths), train.QUEUE_RUN_PAGES)

        # Tick 4: head_sha moves -> cache invalidated, scans again.
        reader.paths.clear()
        reader.payload = data(admitted=[solo_node(22, "2026-12-08T10:30:00Z")])
        with mock.patch("sys.stdout"):
            t4 = train.tick(reader, REQUIRED, cfg(), None)
        self.assertEqual(t4["excluded"][21], train.SOLO_RED_UNREAD)
        self.assertEqual(sum(p.startswith(listing) for p in reader.paths), train.QUEUE_RUN_PAGES)

        # Tick 5: PR no longer needs solo_red classification -> cache entry pruned.
        reader.paths.clear()
        reader.payload = data(admitted=[pr_node(21)])
        with mock.patch("sys.stdout"):
            train.tick(reader, REQUIRED, cfg(), None)
        self.assertEqual(reader.solo_red_unread, {})

    def test_breaker_calls_delta_reported_in_api_block(self):
        class CountingBreaker:
            def __init__(self):
                self.request_count = 10

        breaker = CountingBreaker()

        def fake_breaker(api, file_trips):
            api.request_count += 7
            return set()

        with mock.patch.object(train, "run_breaker", side_effect=fake_breaker), mock.patch("sys.stdout"):
            with_breaker = train.tick(RedReader(data([pr_node(1)]), []), REQUIRED, cfg(), None, breaker)
            without_breaker = train.tick(RedReader(data([pr_node(1)]), []), REQUIRED, cfg(), None, None)
        self.assertEqual(with_breaker["api"]["breaker_calls"], 7)
        self.assertEqual(without_breaker["api"]["breaker_calls"], 0)


class RiskyBatchCapConfigTests(unittest.TestCase):
    def test_config_reads_risky_batch_cap_from_env(self):
        with mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_RISKY_BATCH_CAP": "12"}, clear=False):
            c = train.Config(high_globs=[])
        self.assertEqual(c.risky_batch_cap, 12)

        with mock.patch.dict(os.environ, {"DEVFLOW_TRAIN_RISKY_BATCH_CAP": ""}, clear=False):
            c_default = train.Config(high_globs=[])
        self.assertEqual(c_default.risky_batch_cap, train.RISKY_BATCH_CAP)

    def test_higher_risky_batch_cap_packs_stale_non_migration_prs(self):
        now = 1_800_000_000.0
        stale_created = "2026-01-01T00:00:00Z"
        eligible = [
            {
                "number": 100 + i,
                "files": (f"futureagi/accounts/file_{i}.py",),
                "migration_apps": set(),
                "created_at": stale_created,
                "additions": 20,
                "deletions": 5,
                "changed_files": 1,
            }
            for i in range(12)
        ]
        # Default cap (3) splits 12 stale PRs into batches of 3.
        default_batches = train.plan_batches(eligible, slots=4, max_batch=16, min_batch=3, now=now)
        self.assertEqual([len(b) for b in default_batches], [3, 3, 3, 3])

        # Raised cap (12) packs all 12 stale non-migration PRs into one rollup.
        raised_batches = train.plan_batches(
            eligible, slots=4, max_batch=16, min_batch=3, now=now, risky_batch_cap=12
        )
        self.assertEqual([len(b) for b in raised_batches], [12])

    def test_migration_pr_stays_capped_at_three_when_risky_batch_cap_raised(self):
        now = 1_800_000_000.0
        eligible = [
            {
                "number": 200,
                "files": ("futureagi/accounts/migrations/0042_test.py",),
                "migration_apps": {"accounts"},
                "created_at": "2026-01-01T00:00:00Z",
                "additions": 20,
                "deletions": 0,
                "changed_files": 1,
            }
        ] + [
            {
                "number": 201 + i,
                "files": (f"futureagi/.ci/helper_{i}.sh",),
                "migration_apps": set(),
                "created_at": "2026-01-01T00:00:00Z",
                "additions": 10,
                "deletions": 2,
                "changed_files": 1,
            }
            for i in range(5)
        ]
        batches = train.plan_batches(
            eligible, slots=4, max_batch=16, min_batch=3, now=now, risky_batch_cap=12
        )
        mig_batches = [b for b in batches if any(m["number"] == 200 for m in b)]
        self.assertEqual(len(mig_batches), 1)
        self.assertLessEqual(len(mig_batches[0]), train.MIGRATION_BATCH_CAP)



class PathDisjointLanes(unittest.TestCase):
    """Pure agentcc-gateway/ and fi-collector/ PRs partition into fast lanes."""

    def test_pr_lane_classifies_gateway_and_collector_and_respects_cache_busters(self):
        self.assertEqual(
            train.pr_lane({"files": ("agentcc-gateway/internal/proxy/handler.go",)}),
            "gateway",
        )
        self.assertEqual(
            train.pr_lane({"files": ("fi-collector/pkg/auth/pgresolver.go",)}),
            "collector",
        )
        self.assertEqual(
            train.pr_lane({"files": ("frontend/src/App.jsx",)}),
            "frontend",
        )
        self.assertEqual(
            train.pr_lane(
                {"files": ("agentcc-gateway/internal/proxy/handler.go", "futureagi/a.py")}
            ),
            "backend",
        )
        self.assertEqual(
            train.pr_lane({"files": ("agentcc-gateway/Dockerfile",)}),
            "cache_buster",
        )
        self.assertEqual(
            train.pr_lane({"files": ("fi-collector/Dockerfile",)}),
            "cache_buster",
        )

    def test_plan_batches_keeps_gateway_collector_frontend_and_backend_disjoint(self):
        eligible = [
            {"number": 1, "files": ("agentcc-gateway/a.go",)},
            {"number": 2, "files": ("frontend/src/a.jsx",)},
            {"number": 3, "files": ("fi-collector/pkg/a.go",)},
            {"number": 4, "files": ("agentcc-gateway/b.go",)},
            {"number": 5, "files": ("frontend/src/b.jsx",)},
            {"number": 6, "files": ("fi-collector/pkg/b.go",)},
            {"number": 7, "files": ("futureagi/a.py",)},
            {"number": 8, "files": ("futureagi/b.py",)},
        ]
        batches = train.plan_batches(eligible, slots=4, max_batch=4, min_batch=2)
        grouped = [[m["number"] for m in b] for b in batches]
        self.assertEqual(grouped, [[1, 4], [2, 5], [3, 6], [7, 8]])

    def test_plan_batches_rescues_overdue_gateway_pr_across_lanes(self):
        eligible = [
            {"number": 10, "files": ("agentcc-gateway/only.go",)},
            {"number": 11, "files": ("futureagi/a.py",)},
            {"number": 12, "files": ("futureagi/b.py",)},
        ]
        batches = train.plan_batches(
            eligible, slots=1, max_batch=3, min_batch=2, overdue={10}
        )
        self.assertEqual(len(batches), 1)
        self.assertIn(10, [m["number"] for m in batches[0]])

        eligible_donor = eligible + [{"number": 13, "files": ("futureagi/c.py",)}]
        batches_donor = train.plan_batches(
            eligible_donor, slots=2, max_batch=3, min_batch=2, overdue={10}
        )
        self.assertEqual(len(batches_donor), 2)
        self.assertTrue(
            any(10 in [m["number"] for m in b] for b in batches_donor)
        )


if __name__ == "__main__":
    unittest.main()
