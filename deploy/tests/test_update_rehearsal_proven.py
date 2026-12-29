"""When a release pull request may reuse an earlier run's Real rehearsals.

scripts/update-rehearsal-proven.sh runs against a temporary git repository,
with fake gh and curl executables first on PATH that serve canned JSON, zip
archives and registry documents. Stdlib only; no network, no Docker.
"""

from __future__ import annotations

import copy
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/update-rehearsal-proven.sh"
DECISION = ROOT / "scripts/update-rehearsal-decision.sh"

REPO = "acme/futureagi"
REPO_ID = 4242
RUN = 9001
# A well-formed commit id that no test repository has.
MISSING_SHA = "ab" * 20
TESTED_COMMIT = "cd" * 20
LATEST = "v1.59.0"
BRANCH = "release/dev-1a2b3c4"
# Release line branches (release/vX.Y) are release branches; the deployment
# branch form, partial or suffixed lines and a non-ASCII digit are not.
RELEASE_LINES = ("release/v1.67", "release/v10.0")
NOT_RELEASE_LINES = (
    "release/v1.67.0",
    "release/v0.0.0",
    "release/v1",
    "release/v1.67-rc",
    "release/v1.6" + chr(0x667),  # Arabic-Indic digit seven
    "release/vx.y",
)
WORKFLOW = ".github/workflows/update-ci.yml"
CHART = "deploy/helm/futureagi/Chart.yaml"
ABC_JOB = "Real one-opt-in v1.53.0 to v1.54.0 to v1.55.0"
UPGRADE_JOB = "Real automatic latest-stable to PR and cold restore"
DISTRIBUTED_JOB = "Distributed PeerDB trials after latest stable to exact PR head and rerun"
ABC_ARTIFACT = "real-rehearsal-proof-abc"
UPGRADE_ARTIFACT = "real-rehearsal-proof-upgrade"
DISTRIBUTED_ARTIFACT = "real-rehearsal-proof-distributed"
ABC_ID = 501
DISTRIBUTED_ID = 504
MAX_DOWNLOAD = 1048576

API = "repos/%s/" % REPO
ABC_LIST = API + "actions/artifacts?name=real-rehearsal-proof-abc&per_page=100"
RUN_PATH = API + "actions/runs/%d" % RUN
JOBS = API + "actions/runs/%d/jobs?filter=latest&per_page=100" % RUN
RUN_ARTIFACTS = API + "actions/runs/%d/artifacts?per_page=100" % RUN
RELEASE = API + "releases/latest"

PROVEN = "proven=true\nproven_run=%d\n" % RUN
NOT_PROVEN = "proven=false\nproven_run=\n"

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
ACCEPT = (
    "Accept: application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)

# Recorded digests are the native linux/amd64 image of each tag.
COMPONENTS = {
    "backend": {
        "image": "docker.io/futureagi/backend:v1.59.0",
        "digest": "sha256:" + "1" * 64,
    },
    "frontend": {
        "image": "docker.io/futureagi/frontend:v1.59.0",
        "digest": "sha256:" + "2" * 64,
    },
}
BACKEND = COMPONENTS["backend"]["image"]
FRONTEND = COMPONENTS["frontend"]["image"]

BASE_FILES = {
    "CHANGELOG.md": "# Changelog\n\n## 1.59.0\n",
    ".release-please-manifest.json": '{\n  ".": "1.59.0"\n}\n',
    "CITATION.cff": "cff-version: 1.2.0\nversion: 1.59.0\n",
    CHART: 'apiVersion: v2\nname: futureagi\ndescription: Future AGI\nversion: 1.59.0\nappVersion: "v1.59.0"\n',
    WORKFLOW: "name: Update CI\n",
    "app.py": "print('app')\n",
}
RELEASE_FILES = {
    **BASE_FILES,
    "CHANGELOG.md": "# Changelog\n\n## 1.60.0\n\n## 1.59.0\n",
    ".release-please-manifest.json": '{\n  ".": "1.60.0"\n}\n',
    "CITATION.cff": "cff-version: 1.2.0\nversion: 1.60.0\n",
    CHART: 'apiVersion: v2\nname: futureagi\ndescription: Future AGI\nversion: 1.60.0\nappVersion: "v1.60.0"\n',
}
# BASE's files with the four release metadata files of an earlier release.
OLDER_FILES = {
    **BASE_FILES,
    "CHANGELOG.md": "# Changelog\n\n## 1.58.0\n",
    ".release-please-manifest.json": '{\n  ".": "1.58.0"\n}\n',
    "CITATION.cff": "cff-version: 1.2.0\nversion: 1.58.0\n",
    CHART: 'apiVersion: v2\nname: futureagi\ndescription: Future AGI\nversion: 1.58.0\nappVersion: "v1.58.0"\n',
}

# The fakes log every call and answer only the routes the test wrote; any
# other call fails, as an unexpected API path would.
FAKE_GH = r'''import json, os, sys
root = os.environ["FAKE_ROOT"]
args = sys.argv[1:]
with open(os.path.join(root, "calls.log"), "a") as log:
    log.write(json.dumps(["gh"] + args) + "\n")
with open(os.path.join(root, "gh.json")) as handle:
    routes = json.load(handle)
# The script reads list endpoints with --paginate --slurp; the route file then
# holds the array of pages.
if args[1:3] == ["--paginate", "--slurp"]:
    args = [args[0], args[3]] if len(args) == 4 else args
if len(args) != 2 or args[0] != "api" or args[1] not in routes:
    sys.stderr.write("fake gh: no route for %r\n" % (args,))
    sys.exit(1)
route = routes[args[1]]
if route["exit"]:
    sys.stderr.write("fake gh: HTTP 502\n")
    sys.exit(route["exit"])
with open(os.path.join(root, route["file"]), "rb") as handle:
    sys.stdout.buffer.write(handle.read())
'''
FAKE_CURL = r'''import json, os, sys
root = os.environ["FAKE_ROOT"]
args = sys.argv[1:]
with open(os.path.join(root, "calls.log"), "a") as log:
    log.write(json.dumps(["curl"] + args) + "\n")
with open(os.path.join(root, "curl.json")) as handle:
    routes = json.load(handle)
urls = [arg for arg in args if arg.startswith("https://")]
if len(urls) != 1 or urls[0] not in routes:
    sys.stderr.write("curl: (22) no route for %r\n" % (urls,))
    sys.exit(22)
with open(os.path.join(root, routes[urls[0]]), "rb") as handle:
    sys.stdout.buffer.write(handle.read())
'''


def marker(kind, tree, **fields):
    data = {
        "schema_version": 1,
        "kind": kind,
        "run_id": RUN,
        "run_attempt": 1,
        "tested_commit": TESTED_COMMIT,
        "tested_tree": tree,
        "source": None,
    }
    if kind == "upgrade":
        data["source"] = {
            "tag": LATEST,
            "latest": LATEST,
            "fallback": False,
            "components": copy.deepcopy(COMPONENTS),
        }
    data.update(fields)
    return data


def distributed_marker(head, **fields):
    data = {
        "schema_version": 1,
        "kind": "distributed",
        "run_id": RUN,
        "run_attempt": 1,
        "stable_tag": LATEST,
        "tested_head": head,
    }
    data.update(fields)
    return data


def artifact(id_, name, run=RUN, size=512, created="2026-12-01T10:00:00Z"):
    return {
        "id": id_,
        "name": name,
        "expired": False,
        "size_in_bytes": size,
        "created_at": created,
        "workflow_run": {
            "id": run,
            "repository_id": REPO_ID,
            "head_repository_id": REPO_ID,
            "head_branch": BRANCH,
        },
    }


def job(name, conclusion="success", attempt=1):
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "run_attempt": attempt,
    }


def pull(base="main", head=BRANCH, repo_id=REPO_ID, number=7):
    return {
        "number": number,
        "state": "closed",
        "base": {"ref": base},
        "head": {"ref": head, "repo": {"id": repo_id}},
    }


def pulls_path(branch):
    return API + "pulls?head=%s:%s&state=all&per_page=100" % (REPO.split("/")[0], branch)


def timeline_path(number):
    return API + "issues/%d/timeline?per_page=100" % number


def event(name):
    return {"event": name, "created_at": "2026-12-01T09:00:00Z"}


# A closed promotion pull request's timeline: events other than a retarget.
TIMELINE = [event("labeled"), event("merged"), event("closed"), event("head_ref_deleted")]


def pages(*lists):
    """A timeline served as several pages (--paginate --slurp output)."""
    return {"pages": [list(page) for page in lists]}


def slurped(timeline):
    # A plain list is one page; pages() gives several; bytes and other
    # shapes are served exactly as given.
    if isinstance(timeline, dict) and set(timeline) == {"pages"}:
        return timeline["pages"]
    if isinstance(timeline, list):
        return [timeline]
    return timeline


def leaf(digest, os_="linux", architecture="amd64", media_type=OCI_MANIFEST, **platform):
    return {
        "mediaType": media_type,
        "digest": digest,
        "size": 1024,
        "platform": {"os": os_, "architecture": architecture, **platform},
    }


def index(amd64, arm64="sha256:" + "a" * 64, attestation="sha256:" + "b" * 64):
    """A multi-platform tag as Docker Hub serves it: an arm64 image first, the
    amd64 image, and a build attestation entry for platform unknown/unknown."""
    return {
        "schemaVersion": 2,
        "mediaType": OCI_INDEX,
        "manifests": [
            leaf(arm64, architecture="arm64"),
            leaf(amd64),
            {
                **leaf(attestation, os_="unknown", architecture="unknown"),
                "annotations": {
                    "vnd.docker.reference.digest": amd64,
                    "vnd.docker.reference.type": "attestation-manifest",
                },
            },
        ],
    }


class ProvenTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.home = cls.tmp / "home"
        cls.home.mkdir()
        cls.bin = cls.tmp / "bin"
        cls.bin.mkdir()
        for name, body in (("gh", FAKE_GH), ("curl", FAKE_CURL)):
            source = cls.tmp / ("fake_%s.py" % name)
            source.write_text(body, encoding="utf-8")
            fake = cls.bin / name
            fake.write_text(
                "#!/bin/sh\nexec %s -I %s \"$@\"\n"
                % (shlex.quote(sys.executable), shlex.quote(str(source))),
                encoding="utf-8",
            )
            fake.chmod(0o755)
        cls.repo = cls.tmp / "repo"
        cls.repo.mkdir()
        cls.git("init", "-q")
        cls.roots = 0
        # BASE's history, oldest first. commit() never deletes a file, so the
        # head without app.py is the first commit.
        cls.no_app_head = cls.commit(
            None, {path: text for path, text in BASE_FILES.items() if path != "app.py"}
        )
        cls.reviewed_head = cls.commit(
            cls.no_app_head, {**BASE_FILES, "app.py": "print('reviewed')\n"}
        )
        # The head commit of the proving run, merged into BASE since: it
        # differs from BASE only in the four release metadata files.
        cls.proof_head = cls.commit(cls.reviewed_head, OLDER_FILES)
        # Differs from BASE only in the chart's version lines.
        cls.chart_head = cls.commit(cls.proof_head, {**BASE_FILES, CHART: OLDER_FILES[CHART]})
        cls.base = cls.commit(cls.chart_head, BASE_FILES)
        cls.release = cls.commit(cls.base, RELEASE_FILES)
        cls.changelog_only = cls.commit(
            cls.base, {**BASE_FILES, "CHANGELOG.md": RELEASE_FILES["CHANGELOG.md"]}
        )
        cls.code = cls.commit(cls.base, {**RELEASE_FILES, "app.py": "print('new')\n"})
        cls.description = cls.commit(
            cls.base,
            {
                **RELEASE_FILES,
                CHART: RELEASE_FILES[CHART].replace("Future AGI", "Future AGI chart"),
            },
        )
        cls.two_versions = cls.commit(
            cls.base,
            {**RELEASE_FILES, CHART: RELEASE_FILES[CHART] + "version: 1.60.0\n"},
        )
        cls.nothing = cls.commit(cls.base, BASE_FILES)
        # A base whose chart repeats its version line: dropping the repeat
        # edits only version lines, but the rest of the tree is not the same.
        cls.repeat_base = cls.commit(
            None, {**BASE_FILES, CHART: BASE_FILES[CHART] + "version: 1.59.0\n"}
        )
        cls.repeat_release = cls.commit(cls.repeat_base, RELEASE_FILES)
        cls.base_tree = cls.git("rev-parse", cls.base + "^{tree}")
        cls.workflow_blob = cls.git("rev-parse", cls.base + ":" + WORKFLOW)
        # Made last, so the commits above keep their trees.
        # A changed path that cannot be printed safely.
        cls.odd_path = cls.commit(cls.base, {**RELEASE_FILES, "odd name.txt": "odd\n"})
        # A chart holding only its version lines, then deleted.
        cls.lines_only_chart = cls.exact(
            None, {**BASE_FILES, CHART: 'version: 1.59.0\nappVersion: "v1.59.0"\n'}
        )
        cls.no_chart = cls.exact(
            cls.lines_only_chart, {p: t for p, t in BASE_FILES.items() if p != CHART}
        )
        # The chart path is a directory: the trees cannot be listed.
        cls.chart_dir = cls.exact(
            None,
            {
                **{p: t for p, t in BASE_FILES.items() if p != CHART},
                CHART + "/inner.yaml": "inner: 1\n",
            },
        )
        cls.chart_dir_changelog = cls.commit(
            cls.chart_dir, {"CHANGELOG.md": RELEASE_FILES["CHANGELOG.md"]}
        )
        # BASE's files on top of chart_dir, so a run head of chart_dir is in
        # this BASE's history but its tree cannot be listed.
        cls.after_chart_dir = cls.exact(cls.chart_dir, BASE_FILES)
        cls.after_chart_dir_release = cls.commit(cls.after_chart_dir, RELEASE_FILES)
        # A base without the workflow file.
        cls.no_workflow = cls.exact(None, {p: t for p, t in BASE_FILES.items() if p != WORKFLOW})
        cls.no_workflow_release = cls.commit(
            cls.no_workflow, {p: t for p, t in RELEASE_FILES.items() if p != WORKFLOW}
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def git_env(cls):
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(cls.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Release Test",
            "GIT_AUTHOR_EMAIL": "release-test@example.com",
            "GIT_AUTHOR_DATE": "2026-12-01T00:00:00Z",
            "GIT_COMMITTER_NAME": "Release Test",
            "GIT_COMMITTER_EMAIL": "release-test@example.com",
            "GIT_COMMITTER_DATE": "2026-12-01T00:00:00Z",
        }

    @classmethod
    def git(cls, *args):
        return subprocess.run(
            ["git", *args],
            cwd=cls.repo,
            env=cls.git_env(),
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        ).stdout.strip()

    @classmethod
    def commit(cls, parent, files):
        if parent is None:
            cls.roots += 1
            if cls.roots > 1:
                # Another root commit: start from an empty index.
                cls.git("checkout", "-q", "--orphan", "root-%d" % cls.roots)
                cls.git("rm", "-rq", "--cached", "--ignore-unmatch", ".")
        else:
            cls.git("checkout", "-q", "--detach", "-f", parent)
        for path, text in files.items():
            target = cls.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        cls.git("add", "-A")
        cls.git("commit", "-q", "--allow-empty", "-m", "commit")
        return cls.git("rev-parse", "HEAD")

    @classmethod
    def exact(cls, parent, files):
        """A commit whose tree holds exactly `files`; commit() never deletes."""
        if parent is None:
            cls.roots += 1
            cls.git("checkout", "-q", "--orphan", "root-%d" % cls.roots)
        else:
            cls.git("checkout", "-q", "--detach", "-f", parent)
        # Empties the index and the work tree, so nothing earlier is re-added.
        cls.git("rm", "-r", "-q", "-f", "--ignore-unmatch", ".")
        for path, text in files.items():
            target = cls.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        cls.git("add", "-A")
        cls.git("commit", "-q", "--allow-empty", "-m", "commit")
        return cls.git("rev-parse", "HEAD")

    # The world one test changes before probing: everything a proving run
    # would show through the API. Runs in "others" are listed beside it; each
    # has its own run id, artifact ids and creation time.
    def world(self, legs=False, run=RUN, first_id=ABC_ID, created="2026-12-01T10:00:00Z"):
        tree = self.base_tree
        abc_id, distributed_id = first_id, first_id + 3

        def listed(id_, name):
            return artifact(id_, name, run=run, created=created)

        jobs = [job(ABC_JOB), job(DISTRIBUTED_JOB), job("unit (Python 3.9, 1/3)")]
        if legs:
            jobs += [job(UPGRADE_JOB + " (forward)"), job(UPGRADE_JOB + " (restore)")]
            upgrades = [
                [first_id + 1, UPGRADE_ARTIFACT + "-forward",
                 marker("upgrade", tree, run_id=run, scenario="forward")],
                [first_id + 2, UPGRADE_ARTIFACT + "-restore",
                 marker("upgrade", tree, run_id=run, scenario="restore")],
            ]
        else:
            jobs.append(job(UPGRADE_JOB))
            upgrades = [[first_id + 1, UPGRADE_ARTIFACT, marker("upgrade", tree, run_id=run)]]
        return {
            "abc_id": abc_id,
            "distributed_id": distributed_id,
            "abc_marker": marker("abc", tree, run_id=run),
            "upgrades": upgrades,
            "distributed_marker": distributed_marker(self.proof_head, run_id=run),
            "abc_listing": [listed(abc_id, ABC_ARTIFACT)],
            "run_artifacts": [listed(abc_id, ABC_ARTIFACT)]
            + [listed(id_, name) for id_, name, _ in upgrades]
            + [listed(distributed_id, DISTRIBUTED_ARTIFACT)]
            + [listed(first_id + 99, "update-safety-layout-requirements")],
            "jobs": jobs,
            "others": [],
            "run": {
                "id": run,
                "path": WORKFLOW,
                "event": "pull_request",
                "head_branch": BRANCH,
                "head_sha": self.proof_head,
                "run_attempt": 1,
                "repository": {"id": REPO_ID},
                "head_repository": {"id": REPO_ID},
            },
            "workflow": {"type": "file", "path": WORKFLOW, "sha": self.workflow_blob},
            "latest": {"tag_name": LATEST, "draft": False, "prerelease": False},
            # image -> the document its tag serves (a dict as JSON, or raw bytes)
            "registry": {c["image"]: index(c["digest"]) for c in COMPONENTS.values()},
            # The pull requests from the run's branch; None is one closed pull
            # request into main from whatever head_branch the run has.
            "pulls": None,
            # Pull request number -> its timeline (a list served as one page,
            # pages(...) for several, or any other value served as given);
            # any other pull request has TIMELINE.
            "timelines": {},
            # Raw bytes served for the a-b-c listing instead of the listing.
            "abc_list_body": None,
            "gh_fail": set(),
            "extra_members": {},
        }

    def materialize(self, w):
        fixture = Path(tempfile.mkdtemp(dir=str(self.tmp)))
        gh, curl = {}, {}

        files = [0]

        def serve(path, data):
            # Its own counter: a route served twice must not reuse a file name.
            name = "gh-%d" % files[0]
            files[0] += 1
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            (fixture / name).write_bytes(body)
            gh[path] = {"file": name, "exit": 1 if path in w["gh_fail"] else 0}

        def archive(id_, member, data):
            target = fixture / ("artifact-%d.zip" % id_)
            with zipfile.ZipFile(str(target), "w") as handle:
                handle.writestr(member, json.dumps(data, sort_keys=True))
                for extra, text in w["extra_members"].get(id_, {}).items():
                    handle.writestr(extra, text)
            serve(API + "actions/artifacts/%d/zip" % id_, target.read_bytes())

        runs = [w] + w["others"]
        listing = [entry for r in runs for entry in r["abc_listing"]]
        if w["abc_list_body"] is None:
            serve(ABC_LIST, {"total_count": len(listing), "artifacts": listing})
        else:
            serve(ABC_LIST, w["abc_list_body"])
        # Runs on the same branch share one pull request list; this world's
        # list wins over the lists of the runs in "others".
        pulls = {}
        timelines = {}
        for r in runs:
            branch = r["run"]["head_branch"]
            body = r["pulls"] if r["pulls"] is not None else [pull("main", head=branch)]
            pulls.setdefault(pulls_path(branch), body)
            # A timeline for each pull request with a positive integer number
            # only, so a number the script must refuse has no route.
            if isinstance(body, list):
                for entry in body:
                    number = entry.get("number") if isinstance(entry, dict) else None
                    if type(number) is int and number > 0:
                        timelines.setdefault(
                            timeline_path(number), slurped(r["timelines"].get(number, TIMELINE))
                        )
        for path, body in pulls.items():
            serve(path, body)
        for path, body in timelines.items():
            serve(path, body)
        for r in runs:
            run = r["run"]["id"]
            archive(r["abc_id"], "abc.json", r["abc_marker"])
            for id_, _, data in r["upgrades"]:
                archive(id_, "upgrade.json", data)
            archive(r["distributed_id"], "distributed.json", r["distributed_marker"])
            serve(API + "actions/runs/%d" % run, r["run"])
            serve(API + "contents/%s?ref=%s" % (WORKFLOW, r["run"]["head_sha"]), r["workflow"])
            serve(
                API + "actions/runs/%d/jobs?filter=latest&per_page=100" % run,
                {"total_count": len(r["jobs"]), "jobs": r["jobs"]},
            )
            serve(
                API + "actions/runs/%d/artifacts?per_page=100" % run,
                {"total_count": len(r["run_artifacts"]), "artifacts": r["run_artifacts"]},
            )
        serve(RELEASE, w["latest"])
        for image, document in w["registry"].items():
            repository, tag = image[len("docker.io/futureagi/") :].split(":", 1)
            token = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:futureagi/%s:pull" % repository
            manifest = "https://registry-1.docker.io/v2/futureagi/%s/manifests/%s" % (repository, tag)
            (fixture / ("token-%s" % repository)).write_text('{"token":"fake.token-%s"}' % repository)
            body = document if isinstance(document, bytes) else json.dumps(document).encode()
            (fixture / ("manifest-%s" % repository)).write_bytes(body)
            curl[token] = "token-%s" % repository
            curl[manifest] = "manifest-%s" % repository
        (fixture / "gh.json").write_text(json.dumps(gh))
        (fixture / "curl.json").write_text(json.dumps(curl))
        return fixture, gh

    def probe(self, w=None, candidate=None, base=None, **overrides):
        w = self.world() if w is None else w
        fixture, routes = self.materialize(w)
        env = {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "TMPDIR": str(fixture),
            "FAKE_ROOT": str(fixture),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "EVENT_NAME": "pull_request",
            "BASE_REF": "main",
            "REPO": REPO,
            "REPO_ID": str(REPO_ID),
            "HEAD_REPO_ID": str(REPO_ID),
            "CANDIDATE": candidate or self.release,
            "BASE": base or self.base,
            "LABELLED": "false",
            "GH_TOKEN": "fake-token",
        }
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=self.repo,
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=120,
        )
        log = fixture / "calls.log"
        calls = (
            [json.loads(line) for line in log.read_text().splitlines()]
            if log.exists()
            else []
        )
        return result, calls, routes, fixture

    def assertProven(self, result):
        self.assertEqual((result.returncode, result.stdout), (0, PROVEN), result.stderr)

    def assertNotProven(self, result, reason):
        self.assertEqual(
            (result.returncode, result.stdout), (0, NOT_PROVEN), result.stderr
        )
        self.assertIn(reason, result.stderr)


def zip_call(id_):
    return ["gh", "api", API + "actions/artifacts/%d/zip" % id_]


class ProvenProbeTest(ProvenTestCase):
    def test_a_release_pull_request_reuses_the_run_that_proved_its_base(self):
        w = self.world()
        fixture_summary = self.tmp / "summary.md"
        result, calls, routes, _ = self.probe(w, GITHUB_STEP_SUMMARY=str(fixture_summary))
        self.assertProven(result)
        reason = (
            "release metadata only since run %d, which proved this tree with source %s"
            % (RUN, LATEST)
        )
        self.assertIn(reason, result.stderr)
        self.assertIn(reason, fixture_summary.read_text())
        # Every check ran: each canned route was read, through `gh api <path>`,
        # or `gh api --paginate --slurp <path>` for timelines only.
        gh_calls = [call for call in calls if call[0] == "gh"]

        def route_of(call):
            if len(call) == 5 and call[1] == "api" and call[2:4] == ["--paginate", "--slurp"]:
                self.assertIn("/timeline?", call[4], call)
                return call[4]
            self.assertTrue(len(call) == 3 and call[1] == "api", call)
            return call[2]

        self.assertEqual({route_of(call) for call in gh_calls}, set(routes))
        self.assertIn(zip_call(DISTRIBUTED_ID), calls)
        # Two registry reads per component, each bounded and over https only.
        curl_calls = [call for call in calls if call[0] == "curl"]
        self.assertEqual(len(curl_calls), 2 * len(COMPONENTS))
        for call in curl_calls:
            self.assertIn("--max-time", call)
            self.assertEqual(call[call.index("--max-time") + 1], "20")
            self.assertIn("--retry", call)
            self.assertEqual(call[call.index("--retry") + 1], "2")
            self.assertIn("--proto", call)
            self.assertEqual(call[call.index("--proto") + 1], "=https")
        # The manifest is a bounded GET of the document, not a HEAD request.
        manifest_calls = [
            call for call in curl_calls if any("/manifests/" in arg for arg in call)
        ]
        self.assertEqual(len(manifest_calls), len(COMPONENTS))
        for call in manifest_calls:
            self.assertIn("-fsS", call)
            self.assertNotIn("-fsSI", call)
            self.assertNotIn("-I", call)
            self.assertIn("--max-filesize", call)
            self.assertEqual(call[call.index("--max-filesize") + 1], str(MAX_DOWNLOAD))
            self.assertIn(ACCEPT, call)

    def test_a_changelog_only_release_is_proven_too(self):
        self.assertProven(self.probe(candidate=self.changelog_only)[0])

    def test_matrix_legs_each_need_a_marker_from_their_own_attempt(self):
        self.assertProven(self.probe(self.world(legs=True))[0])

        w = self.world(legs=True)
        w["upgrades"].pop()
        w["run_artifacts"] = [
            a for a in w["run_artifacts"] if a["name"] != UPGRADE_ARTIFACT + "-restore"
        ]
        self.assertNotProven(self.probe(w)[0], "has 2 upgrade legs but 1 upgrade markers")

        w = self.world(legs=True)
        w["jobs"][-1]["run_attempt"] = 2
        self.assertNotProven(self.probe(w)[0], "is from attempt 1, not the job's attempt 2")

        w = self.world(legs=True)
        w["upgrades"][1][2]["source"]["components"]["backend"]["digest"] = "sha256:" + "9" * 64
        self.assertNotProven(self.probe(w)[0], "record different sources")

        w = self.world(legs=True)
        w["upgrades"][0][2]["scenario"] = "restore"
        self.assertNotProven(self.probe(w)[0], "does not match an upgrade leg")

        w = self.world(legs=True)
        w["jobs"].append(job(UPGRADE_JOB))
        self.assertNotProven(self.probe(w)[0], "both a single upgrade job and matrix legs")

        w = self.world(legs=True)
        w["jobs"] = [j for j in w["jobs"] if j["name"] != UPGRADE_JOB + " (restore)"]
        self.assertNotProven(self.probe(w)[0], "has no '%s' job" % UPGRADE_JOB)

        # A whole leg missing, its job and its marker both, leaves one leg:
        # the forward leg alone does not prove a split run.
        w = self.world(legs=True)
        w["jobs"] = [j for j in w["jobs"] if j["name"] != UPGRADE_JOB + " (restore)"]
        w["upgrades"].pop()
        w["run_artifacts"] = [
            a for a in w["run_artifacts"] if a["name"] != UPGRADE_ARTIFACT + "-restore"
        ]
        self.assertNotProven(self.probe(w)[0], "has no '%s' job" % UPGRADE_JOB)

    def test_only_a_same_repository_pull_request_into_main_without_the_label(self):
        for overrides, reason in (
            ({"EVENT_NAME": "push"}, "not a pull request"),
            ({"EVENT_NAME": None}, "not a pull request"),
            ({"BASE_REF": "dev"}, "not a pull request into main"),
            ({"LABELLED": "true"}, "update-rehearsal label"),
            ({"LABELLED": ""}, "update-rehearsal label"),
            ({"HEAD_REPO_ID": "777"}, "head branch is not in this repository"),
            ({"HEAD_REPO_ID": ""}, "head branch is not in this repository"),
            ({"REPO_ID": "x"}, "REPO_ID"),
            ({"REPO": "acme/../x"}, "REPO is not owner/name"),
            ({"CANDIDATE": "HEAD"}, "40-hex"),
            ({"CANDIDATE": "0" * 40}, "not a commit in this checkout"),
            ({"GH_TOKEN": ""}, "no token"),
        ):
            result, calls, _, _ = self.probe(**overrides)
            self.assertNotProven(result, reason)
            self.assertEqual(calls, [], overrides)

    def test_base_must_be_the_first_parent(self):
        result, calls, _, _ = self.probe(base=self.repeat_base)
        self.assertNotProven(result, "BASE is not the first parent of CANDIDATE")
        self.assertEqual(calls, [])

    def test_a_change_outside_release_metadata_runs_them(self):
        result, calls, _, _ = self.probe(candidate=self.code)
        self.assertNotProven(result, "a file other than release metadata changed: app.py")
        self.assertEqual(calls, [])

    def test_nothing_changed_is_not_a_release(self):
        self.assertNotProven(self.probe(candidate=self.nothing)[0], "nothing changed since BASE")

    def test_a_chart_edit_outside_the_version_lines_runs_them(self):
        result, calls, _, _ = self.probe(candidate=self.description)
        self.assertNotProven(result, "changed outside its version and appVersion lines")
        self.assertEqual(calls, [])

    def test_the_chart_keeps_exactly_one_version_line(self):
        self.assertNotProven(
            self.probe(candidate=self.two_versions)[0],
            "needs exactly one version line and one appVersion line",
        )

    def test_the_rest_of_the_tree_must_be_identical(self):
        result, calls, _, _ = self.probe(candidate=self.repeat_release, base=self.repeat_base)
        self.assertNotProven(result, "the tree differs from BASE beyond release metadata")
        self.assertEqual(calls, [])

    def test_no_usable_marker_means_no_proof(self):
        none = "no qualifying proof among 0 candidates"
        w = self.world()
        w["abc_listing"] = []
        self.assertNotProven(self.probe(w)[0], none)

        w = self.world()
        w["abc_listing"][0]["expired"] = True
        self.assertNotProven(self.probe(w)[0], none)

        w = self.world()
        w["abc_listing"][0]["workflow_run"]["head_repository_id"] = 777
        self.assertNotProven(self.probe(w)[0], none)

        # The listing keeps only markers of runs from release/dev-<sha>
        # branches; the release-please branch is not one.
        for branch in ("feature/x", "dev", "release-please--branches--main", None, *NOT_RELEASE_LINES):
            w = self.world()
            w["abc_listing"][0]["workflow_run"]["head_branch"] = branch
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(result, none)
            self.assertNotIn(zip_call(ABC_ID), calls, branch)

    def test_a_marker_for_another_tree_is_not_a_proof(self):
        w = self.world()
        w["abc_marker"]["tested_tree"] = "e" * 40
        result, calls, _, _ = self.probe(w)
        self.assertNotProven(result, "no qualifying proof among 1 candidates")
        self.assertIn("a-b-c marker %d records another tree than BASE's" % ABC_ID, result.stderr)
        self.assertNotIn(["gh", "api", RUN_PATH], calls)

        w = self.world()
        w["upgrades"][0][2]["tested_tree"] = "e" * 40
        self.assertNotProven(self.probe(w)[0], "upgrade marker 502 records another tree")

    def test_a_release_line_proof_binds_to_the_tested_code_not_the_branch(self):
        # A release line keeps its name across its patches, so a proof for an
        # earlier head of the same branch never stands for a later head.
        for line in RELEASE_LINES:
            with self.subTest(line=line, case="marker of an earlier head"):
                w = self.world()
                w["abc_listing"][0]["workflow_run"]["head_branch"] = line
                w["run"].update(head_branch=line)
                w["abc_marker"]["tested_tree"] = "e" * 40
                result, _, _, _ = self.probe(w)
                self.assertNotProven(result, "no qualifying proof among 1 candidates")
                self.assertIn("a-b-c marker %d records another tree than BASE's" % ABC_ID, result.stderr)
            with self.subTest(line=line, case="run of an earlier head"):
                w = self.world()
                w["abc_listing"][0]["workflow_run"]["head_branch"] = line
                w["run"].update(head_branch=line, head_sha=self.reviewed_head)
                w["distributed_marker"]["tested_head"] = self.reviewed_head
                result, _, _, _ = self.probe(w)
                self.assertNotProven(result, "the head of run %d differs from BASE beyond release metadata" % RUN)

    def test_a_malformed_marker_is_not_a_proof(self):
        w = self.world()
        w["abc_marker"]["note"] = "extra"
        result = self.probe(w)[0]
        self.assertNotProven(result, "no qualifying proof among 1 candidates")
        self.assertIn("a-b-c marker %d is not a valid marker" % ABC_ID, result.stderr)

        w = self.world()
        w["extra_members"] = {ABC_ID: {"other.json": "{}"}}
        result = self.probe(w)[0]
        self.assertNotProven(result, "no qualifying proof among 1 candidates")
        self.assertIn("a-b-c marker %d is not a single small file" % ABC_ID, result.stderr)

        w = self.world()
        w["upgrades"][0][2]["source"]["components"]["backend"]["image"] = "docker.io/other/backend:v1.59.0"
        self.assertNotProven(self.probe(w)[0], "upgrade marker 502 is not a valid marker")

        w = self.world()
        w["extra_members"] = {502: {"other.json": "{}"}}
        self.assertNotProven(self.probe(w)[0], "upgrade marker 502 is not a single small file")

    def test_an_artifact_listed_without_a_small_integer_size_is_never_downloaded(self):
        for size in (None, "512", MAX_DOWNLOAD + 1, 1.5, -1, True):
            # The a-b-c candidate is skipped.
            w = self.world()
            if size is None:
                del w["abc_listing"][0]["size_in_bytes"]
            else:
                w["abc_listing"][0]["size_in_bytes"] = size
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(result, "no qualifying proof among 1 candidates")
            self.assertIn("a-b-c marker %d is not a single small file" % ABC_ID, result.stderr)
            self.assertNotIn(zip_call(ABC_ID), calls, size)

        # These run most of the probe each time, so fewer sizes.
        for size in (None, "512", MAX_DOWNLOAD + 1, 1.5):
            for id_, reason in (
                (502, "upgrade marker 502 is not a single small file"),
                (DISTRIBUTED_ID, "distributed marker %d is not a single small file" % DISTRIBUTED_ID),
            ):
                w = self.world()
                (entry,) = [a for a in w["run_artifacts"] if a["id"] == id_]
                if size is None:
                    del entry["size_in_bytes"]
                else:
                    entry["size_in_bytes"] = size
                result, calls, _, _ = self.probe(w)
                self.assertNotProven(result, reason)
                self.assertNotIn(zip_call(id_), calls, (id_, size))

        # The cap itself is allowed.
        w = self.world()
        for entry in w["abc_listing"] + w["run_artifacts"]:
            entry["size_in_bytes"] = MAX_DOWNLOAD
        self.assertProven(self.probe(w)[0])

    def test_the_marker_must_belong_to_the_run_it_names(self):
        w = self.world()
        w["abc_marker"]["run_id"] = RUN + 1
        self.assertNotProven(
            self.probe(w)[0], "names run %d but belongs to run %d" % (RUN + 1, RUN)
        )

        w = self.world()
        w["abc_listing"][0]["workflow_run"]["id"] = RUN + 1
        self.assertNotProven(
            self.probe(w)[0], "names run %d but belongs to run %d" % (RUN, RUN + 1)
        )

        w = self.world()
        w["upgrades"][0][2]["run_id"] = RUN + 1
        self.assertNotProven(self.probe(w)[0], "upgrade marker 502 names run %d" % (RUN + 1))

        w = self.world()
        w["run_artifacts"] = [a for a in w["run_artifacts"] if a["name"] != ABC_ARTIFACT]
        self.assertNotProven(self.probe(w)[0], "the markers of run %d do not all belong to it" % RUN)

        w = self.world()
        (entry,) = [a for a in w["run_artifacts"] if a["name"] == DISTRIBUTED_ARTIFACT]
        entry["workflow_run"]["id"] = RUN + 1
        self.assertNotProven(self.probe(w)[0], "the markers of run %d do not all belong to it" % RUN)

    def test_each_marker_comes_from_the_attempt_of_its_job(self):
        w = self.world()
        w["jobs"][0]["run_attempt"] = 2
        self.assertNotProven(
            self.probe(w)[0], "the a-b-c marker is from attempt 1, not the job's attempt 2"
        )

        w = self.world()
        w["jobs"][-1]["run_attempt"] = 2
        self.assertNotProven(self.probe(w)[0], "is from attempt 1, not the job's attempt 2")

        w = self.world()
        w["jobs"][1]["run_attempt"] = 2
        self.assertNotProven(
            self.probe(w)[0], "the distributed marker is from attempt 1, not the job's attempt 2"
        )

    def test_the_run_ran_the_trusted_workflow_file(self):
        w = self.world()
        w["run"]["path"] = ".github/workflows/other.yml"
        self.assertNotProven(self.probe(w)[0], "did not run %s" % WORKFLOW)

        w = self.world()
        w["workflow"]["sha"] = "0" * 40
        self.assertNotProven(self.probe(w)[0], "ran a different %s than BASE has" % WORKFLOW)

        w = self.world()
        w["run"]["head_repository"]["id"] = 777
        self.assertNotProven(self.probe(w)[0], "is not a run of this repository")

    def test_the_head_of_the_run_must_be_in_bases_history(self):
        reason = "the head commit of run %d is not in BASE's history" % RUN
        # A later commit, a commit of another history and an absent commit.
        for head in (self.code, self.repeat_base, MISSING_SHA):
            w = self.world()
            w["run"]["head_sha"] = head
            w["distributed_marker"]["tested_head"] = head
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(result, reason)
            self.assertNotIn(
                ["gh", "api", API + "contents/%s?ref=%s" % (WORKFLOW, head)], calls, head
            )
        # BASE itself is in its own history.
        w = self.world()
        w["run"]["head_sha"] = self.base
        w["distributed_marker"]["tested_head"] = self.base
        self.assertProven(self.probe(w)[0])

    def test_the_head_of_the_run_must_have_bases_tree(self):
        # The distributed trials test the head, so a head in BASE's history
        # whose code is not BASE's is not a proof: one lacks app.py, one has
        # another app.py.
        reason = "the head of run %d differs from BASE beyond release metadata" % RUN
        for head in (self.no_app_head, self.reviewed_head):
            w = self.world()
            w["run"]["head_sha"] = head
            w["distributed_marker"]["tested_head"] = head
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(result, reason)
            self.assertNotIn(
                ["gh", "api", API + "contents/%s?ref=%s" % (WORKFLOW, head)], calls, head
            )
        # The four release metadata files, or only the chart's version
        # lines, may differ from BASE's.
        for head in (self.proof_head, self.chart_head):
            w = self.world()
            w["run"]["head_sha"] = head
            w["distributed_marker"]["tested_head"] = head
            self.assertProven(self.probe(w)[0])

    def test_an_ineligible_newer_run_falls_through_to_an_older_proof(self):
        newer = RUN + 1
        for change, reason in (
            (
                lambda r: r["run"].update(event="workflow_dispatch"),
                "run %d was not started by a pull request" % newer,
            ),
            (
                lambda r: r["jobs"][1].update(conclusion="failure"),
                "run %d has no successful '%s' job" % (newer, DISTRIBUTED_JOB),
            ),
        ):
            w = self.world()
            other = self.world(run=newer, first_id=701, created="2026-12-02T10:00:00Z")
            change(other)
            w["others"].append(other)
            result, calls, _, _ = self.probe(w)
            self.assertProven(result)
            # The newer run was tried first and rejected for its own reason.
            self.assertIn(reason, result.stderr)
            self.assertLess(calls.index(zip_call(701)), calls.index(zip_call(ABC_ID)))
            self.assertIn(["gh", "api", API + "actions/runs/%d" % newer], calls)

    def test_no_eligible_candidate_means_no_proof(self):
        newer = RUN + 1
        w = self.world()
        w["jobs"][1]["conclusion"] = "failure"
        other = self.world(run=newer, first_id=701, created="2026-12-02T10:00:00Z")
        other["run"]["event"] = "workflow_dispatch"
        w["others"].append(other)
        result = self.probe(w)[0]
        self.assertNotProven(result, "no qualifying proof among 2 candidates")
        self.assertIn("run %d was not started by a pull request" % newer, result.stderr)
        self.assertIn("run %d has no successful '%s' job" % (RUN, DISTRIBUTED_JOB), result.stderr)

    def test_only_the_newest_ten_release_branch_markers_are_tried(self):
        # Ten newer markers from feature branches do not use up the window.
        w = self.world()
        for i in range(10):
            other = self.world(
                run=RUN + 1 + i, first_id=701 + 10 * i, created="2026-12-02T%02d:00:00Z" % i
            )
            other["abc_listing"][0]["workflow_run"]["head_branch"] = "feature/x"
            w["others"].append(other)
        result, calls, _, _ = self.probe(w)
        self.assertProven(result)
        for i in range(10):
            self.assertNotIn(zip_call(701 + 10 * i), calls, i)

        # Ten newer markers from release branches do; none of them qualifies.
        w = self.world()
        for i in range(10):
            other = self.world(
                run=RUN + 1 + i, first_id=701 + 10 * i, created="2026-12-02T%02d:00:00Z" % i
            )
            other["abc_marker"]["tested_tree"] = "e" * 40
            w["others"].append(other)
        result, calls, _, _ = self.probe(w)
        self.assertNotProven(result, "no qualifying proof among 10 candidates")
        self.assertNotIn(zip_call(ABC_ID), calls)

        # A newer marker from a release line is listed and tried, and the older
        # proof still qualifies behind it.
        for line in RELEASE_LINES:
            w = self.world()
            other = self.world(run=RUN + 1, first_id=701, created="2026-12-02T10:00:00Z")
            other["abc_listing"][0]["workflow_run"]["head_branch"] = line
            other["abc_marker"]["tested_tree"] = "e" * 40
            w["others"].append(other)
            result, calls, _, _ = self.probe(w)
            self.assertProven(result)
            self.assertIn(zip_call(701), calls, line)
            self.assertLess(calls.index(zip_call(701)), calls.index(zip_call(ABC_ID)))

        # Markers of refused forms are not listed, so they never use up the window.
        w = self.world()
        for i, line in enumerate(NOT_RELEASE_LINES):
            other = self.world(
                run=RUN + 1 + i, first_id=701 + 10 * i, created="2026-12-02T%02d:00:00Z" % i
            )
            other["abc_listing"][0]["workflow_run"]["head_branch"] = line
            w["others"].append(other)
        result, calls, _, _ = self.probe(w)
        self.assertProven(result)
        for i in range(len(NOT_RELEASE_LINES)):
            self.assertNotIn(zip_call(701 + 10 * i), calls, i)

    def test_only_pull_requests_from_release_branches_prove(self):
        for event_name, branch, reason in (
            ("pull_request", "feature/x", "not a release branch"),
            ("pull_request", "release/dev-xyz1234", "not a release branch"),
            ("pull_request", "release/dev-1a2b3c", "not a release branch"),
            *(("pull_request", line, "not a release branch") for line in NOT_RELEASE_LINES),
            # Its name is reused across releases, so it is never the proof.
            ("pull_request", "release-please--branches--main", "not a release branch"),
            ("push", "dev", "was not started by a pull request"),
            ("push", "main", "was not started by a pull request"),
            ("schedule", "main", "was not started by a pull request"),
            ("workflow_dispatch", "main", "was not started by a pull request"),
        ):
            w = self.world()
            w["run"].update(event=event_name, head_branch=branch)
            self.assertNotProven(self.probe(w)[0], reason)
        # A marker's listing and its run name the same branch, so both must
        # pass the listing filter and the run check.
        w = self.world()
        branch = "release/dev-" + "f" * 40
        w["abc_listing"][0]["workflow_run"]["head_branch"] = branch
        w["run"].update(head_branch=branch)
        self.assertProven(self.probe(w)[0])

        # A release line branch qualifies the same way.
        for line in RELEASE_LINES:
            w = self.world()
            w["abc_listing"][0]["workflow_run"]["head_branch"] = line
            w["run"].update(head_branch=line)
            result, calls, _, _ = self.probe(w)
            self.assertProven(result)
            self.assertIn(["gh", "api", pulls_path(line)], calls)

        # A release-please run is rejected even when its marker is listed
        # under a release/dev-<sha> branch.
        w = self.world()
        w["run"].update(head_branch="release-please--branches--main")
        result, calls, _, _ = self.probe(w)
        self.assertNotProven(result, "run %d is a pull request from a branch that is not a release branch" % RUN)
        self.assertNotIn(["gh", "api", pulls_path("release-please--branches--main")], calls)

    def test_every_required_job_must_have_succeeded(self):
        w = self.world()
        w["jobs"][0]["conclusion"] = "failure"
        self.assertNotProven(self.probe(w)[0], "no successful '%s' job" % ABC_JOB)

        w = self.world()
        w["jobs"] = [j for j in w["jobs"] if j["name"] != DISTRIBUTED_JOB]
        self.assertNotProven(self.probe(w)[0], "no successful '%s' job" % DISTRIBUTED_JOB)

        w = self.world()
        w["jobs"][-1]["conclusion"] = "cancelled"
        self.assertNotProven(self.probe(w)[0], "no successful '%s' job" % UPGRADE_JOB)

        w = self.world()
        w["jobs"] = [j for j in w["jobs"] if j["name"] != UPGRADE_JOB]
        self.assertNotProven(self.probe(w)[0], "has no '%s' job" % UPGRADE_JOB)

    def test_the_upgrade_marker_must_exist(self):
        w = self.world()
        w["upgrades"] = []
        w["run_artifacts"] = [a for a in w["run_artifacts"] if a["name"] != UPGRADE_ARTIFACT]
        self.assertNotProven(self.probe(w)[0], "needs exactly one upgrade marker, found 0")

    def test_the_distributed_marker_must_exist_once(self):
        reason = "run %d needs exactly one %s marker" % (RUN, DISTRIBUTED_ARTIFACT)
        w = self.world()
        w["run_artifacts"] = [a for a in w["run_artifacts"] if a["name"] != DISTRIBUTED_ARTIFACT]
        self.assertNotProven(self.probe(w)[0], reason)

        w = self.world()
        w["run_artifacts"].append(artifact(505, DISTRIBUTED_ARTIFACT))
        self.assertNotProven(self.probe(w)[0], reason)

        # A near name is not the distributed marker, and not an upgrade marker.
        w = self.world()
        w["run_artifacts"].append(artifact(505, DISTRIBUTED_ARTIFACT + "-x"))
        self.assertNotProven(self.probe(w)[0], "has an unexpected marker artifact")

    def test_the_distributed_marker_records_this_run_head_and_source(self):
        bad = "distributed marker %d is not a valid marker" % DISTRIBUTED_ID
        for change, reason in (
            ({"stable_tag": "v1.58.0"}, "records stable v1.58.0, not the upgrade source %s" % LATEST),
            ({"tested_head": self.code}, "records a head other than the head of run %d" % RUN),
            ({"run_id": RUN + 1}, "distributed marker %d names run %d, not %d" % (DISTRIBUTED_ID, RUN + 1, RUN)),
            ({"run_attempt": "1"}, bad),
            ({"run_attempt": 0}, bad),
            ({"schema_version": 2}, bad),
            ({"kind": "upgrade"}, bad),
            ({"stable_tag": "v1.59.0-rc1"}, bad),
            ({"tested_head": "HEAD"}, bad),
            ({"note": "extra"}, bad),
        ):
            w = self.world()
            w["distributed_marker"].update(change)
            self.assertNotProven(self.probe(w)[0], reason)

        w = self.world()
        del w["distributed_marker"]["tested_head"]
        self.assertNotProven(self.probe(w)[0], bad)

        w = self.world()
        w["extra_members"] = {DISTRIBUTED_ID: {"other.json": "{}"}}
        self.assertNotProven(
            self.probe(w)[0],
            "distributed marker %d is not a single small file" % DISTRIBUTED_ID,
        )

    def test_a_new_latest_release_runs_them(self):
        w = self.world()
        w["latest"]["tag_name"] = "v1.59.1"
        self.assertNotProven(
            self.probe(w)[0], "upgraded from v1.59.0, but the latest release is now v1.59.1"
        )

        w = self.world()
        w["latest"]["prerelease"] = True
        self.assertNotProven(self.probe(w)[0], "the latest release is not a stable release")

    def test_a_fallback_source_is_not_a_proof(self):
        w = self.world()
        w["upgrades"][0][2]["source"].update(fallback=True, latest="v1.59.1")
        self.assertNotProven(self.probe(w)[0], "upgraded from a fallback source")

    def test_a_moved_image_tag_runs_them(self):
        w = self.world()
        w["registry"][FRONTEND] = index("sha256:" + "3" * 64)
        self.assertNotProven(
            self.probe(w)[0],
            "docker.io/futureagi/frontend:v1.59.0 no longer resolves to the digest",
        )

        w = self.world()
        del w["registry"][BACKEND]
        self.assertNotProven(self.probe(w)[0], "could not resolve docker.io/futureagi/backend:v1.59.0")

    def test_only_the_native_amd64_image_of_the_index_counts(self):
        backend = COMPONENTS["backend"]["digest"]
        unresolved = "could not resolve %s to one native linux/amd64 image" % BACKEND

        # The other entries of the index may change; the amd64 image may be a
        # Docker image manifest or carry variant v1.
        w = self.world()
        w["registry"][BACKEND] = index(
            backend, arm64="sha256:" + "c" * 64, attestation="sha256:" + "d" * 64
        )
        self.assertProven(self.probe(w)[0])

        w = self.world()
        document = index(backend)
        document["manifests"][1] = leaf(backend, media_type=DOCKER_MANIFEST, variant="v1")
        document["manifests"].append(leaf("sha256:" + "e" * 64, variant="v2"))
        w["registry"][BACKEND] = document
        self.assertProven(self.probe(w)[0])

        # The amd64 image changed.
        w = self.world()
        w["registry"][BACKEND] = index("sha256:" + "4" * 64)
        self.assertNotProven(
            self.probe(w)[0], "%s no longer resolves to the digest" % BACKEND
        )

        # Two amd64 images, even when one of them is the recorded one.
        w = self.world()
        document = index(backend)
        document["manifests"].append(leaf("sha256:" + "5" * 64))
        w["registry"][BACKEND] = document
        self.assertNotProven(self.probe(w)[0], unresolved)

        # A tag that is a single image manifest, not an index.
        w = self.world()
        w["registry"][BACKEND] = {
            "schemaVersion": 2,
            "mediaType": OCI_MANIFEST,
            "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                       "digest": "sha256:" + "6" * 64, "size": 100},
            "layers": [],
        }
        self.assertNotProven(self.probe(w)[0], unresolved)

        for change in (
            # The amd64 entry is a nested index, not an image.
            lambda m: m.update(mediaType=OCI_INDEX),
            # No amd64 image: a null variant is not an empty one.
            lambda m: m["platform"].update(variant=None),
            lambda m: m["platform"].update(variant="v2"),
            lambda m: m.update(digest="sha512:" + "7" * 128),
        ):
            w = self.world()
            document = index(backend)
            change(document["manifests"][1])
            w["registry"][BACKEND] = document
            self.assertNotProven(self.probe(w)[0], unresolved)

        # An entry with a platform that is not an object.
        w = self.world()
        document = index(backend)
        document["manifests"].append({"mediaType": OCI_MANIFEST, "digest": "sha256:" + "8" * 64,
                                      "platform": "linux/amd64"})
        w["registry"][BACKEND] = document
        self.assertNotProven(self.probe(w)[0], unresolved)

        # Not JSON, or more than one document.
        for body in (b"<html>", json.dumps(index(backend)).encode() * 2):
            w = self.world()
            w["registry"][BACKEND] = body
            self.assertNotProven(self.probe(w)[0], unresolved)

    def test_an_api_failure_means_not_proven(self):
        for path, reason in (
            (ABC_LIST, "could not list the a-b-c markers"),
            (API + "actions/artifacts/%d/zip" % ABC_ID, "could not download a-b-c marker %d" % ABC_ID),
            (RUN_PATH, "could not read run %d" % RUN),
            (pulls_path(BRANCH), "could not list the pull requests from the branch of run %d" % RUN),
            (
                timeline_path(7),
                "could not read the timeline of pull request 7 from the branch of run %d" % RUN,
            ),
            (
                API + "contents/%s?ref=%s" % (WORKFLOW, self.proof_head),
                "could not read the workflow file",
            ),
            (JOBS, "could not read the jobs of run %d" % RUN),
            (RUN_ARTIFACTS, "could not list the artifacts of run %d" % RUN),
            (API + "actions/artifacts/502/zip", "could not download upgrade marker 502"),
            (
                API + "actions/artifacts/%d/zip" % DISTRIBUTED_ID,
                "could not download distributed marker %d" % DISTRIBUTED_ID,
            ),
            (RELEASE, "could not read the latest release"),
        ):
            w = self.world()
            w["gh_fail"].add(path)
            self.assertNotProven(self.probe(w)[0], reason)

    def test_an_incomplete_job_list_means_not_proven(self):
        w = self.world()
        w["jobs"].append({"name": None})
        self.assertNotProven(self.probe(w)[0], "job list of run %d is incomplete or unreadable" % RUN)

    def test_every_pull_request_from_the_branch_targets_main_or_dev(self):
        w = self.world()
        result, calls, _, _ = self.probe(w)
        self.assertProven(result)
        self.assertIn(["gh", "api", pulls_path(BRANCH)], calls)

        w = self.world()
        w["pulls"] = [pull("main"), pull("dev", number=8)]
        self.assertProven(self.probe(w)[0])

        w = self.world()
        w["pulls"] = [pull("main", number=100 + i) for i in range(99)]
        self.assertProven(self.probe(w)[0])

        # Each list below breaks one rule only.
        for pulls, reason in (
            (
                [pull("main"), pull("release/v1.59", number=8)],
                "a pull request from the branch of run %d targets a branch other than main or dev" % RUN,
            ),
            (
                [pull("main"), {**pull("main", number=8), "base": None}],
                "a pull request from the branch of run %d targets a branch other than main or dev" % RUN,
            ),
            ([], "no pull request comes from the branch of run %d" % RUN),
            (
                [pull("main", number=100 + i) for i in range(100)],
                "the branch of run %d has 100 or more pull requests, so the list may be cut short" % RUN,
            ),
            (
                [pull("main"), pull("main", head="release/dev-9f9f9f9", number=8)],
                "a pull request listed for the branch of run %d has another head" % RUN,
            ),
            (
                [pull("main", repo_id=777)],
                "a pull request listed for the branch of run %d has another head" % RUN,
            ),
            (
                [{**pull("main"), "head": {"ref": BRANCH, "repo": "acme/futureagi"}}],
                "a pull request listed for the branch of run %d has another head" % RUN,
            ),
            (
                [{**pull("main"), "head": {"ref": BRANCH, "repo": None}}],
                "a pull request listed for the branch of run %d has another head" % RUN,
            ),
            (
                [{**pull("main"), "head": {"ref": BRANCH, "repo": {"full_name": REPO}}}],
                "a pull request listed for the branch of run %d has another head" % RUN,
            ),
            ({"message": "Not Found"}, "unreadable pull request list for the branch of run %d" % RUN),
            (b"[][]", "unreadable pull request list for the branch of run %d" % RUN),
        ):
            w = self.world()
            w["pulls"] = pulls
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(result, reason)
            # Rejected before the head commit's workflow file is read.
            self.assertNotIn(
                ["gh", "api", API + "contents/%s?ref=%s" % (WORKFLOW, self.proof_head)], calls
            )

        # The branch is checked against the release branch pattern before it
        # is put in the query.
        w = self.world()
        w["run"]["head_branch"] = "feature/x"
        result, calls, _, _ = self.probe(w)
        self.assertNotProven(result, "not a release branch")
        self.assertNotIn(["gh", "api", pulls_path("feature/x")], calls)

    def test_no_pull_request_from_the_branch_was_retargeted(self):
        def timeline_calls(calls):
            return [c for c in calls if c[0] == "gh" and "/timeline" in c[-1]]

        # Unrelated events do not matter; each pull request's timeline is read once.
        w = self.world()
        w["pulls"] = [pull("main"), pull("dev", number=8)]
        w["timelines"] = {
            8: [event("labeled"), event("review_requested"), event("merged"), event("head_ref_deleted")],
        }
        result, calls, _, _ = self.probe(w)
        self.assertProven(result)
        self.assertEqual(
            timeline_calls(calls),
            [["gh", "api", "--paginate", "--slurp", timeline_path(7)],
             ["gh", "api", "--paginate", "--slurp", timeline_path(8)]],
        )

        # A large promotion: every page is read, up to 5000 events.
        w = self.world()
        w["timelines"] = {7: pages([event("committed")] * 100, [event("committed")] * 100, TIMELINE)}
        self.assertProven(self.probe(w)[0])
        w = self.world()
        w["timelines"] = {7: pages(*([event("committed")] * 100 for _ in range(50)))}
        self.assertProven(self.probe(w)[0])

        # Each timeline below breaks one rule only.
        unreadable = "unreadable timeline of pull request 7 from the branch of run %d" % RUN
        for timeline, reason in (
            (
                [event("labeled"), event("base_ref_changed"), event("merged")],
                "pull request 7 from the branch of run %d had its base changed" % RUN,
            ),
            (b"<html>", unreadable),
            ({"message": "Not Found"}, unreadable),
            (b"[][]", unreadable),
            ([event("labeled"), "merged"], unreadable),
            ({"pages": []}, unreadable),
            ([], "empty timeline of pull request 7 from the branch of run %d" % RUN),
            (pages([], []), "empty timeline of pull request 7 from the branch of run %d" % RUN),
            ({"pages": [[event("labeled")], {"event": "merged"}]}, unreadable),
            (
                pages(*([event("committed")] * 100 for _ in range(50)), [event("labeled")]),
                "the timeline of pull request 7 has more than 5000 events",
            ),
            (
                pages([event("committed")] * 100, [event("labeled"), event("base_ref_changed")]),
                "pull request 7 from the branch of run %d had its base changed" % RUN,
            ),
            (
                [event("merged"), event("automatic_base_change_succeeded")],
                "pull request 7 from the branch of run %d had its base changed" % RUN,
            ),
            (
                [event("automatic_base_change_failed")],
                "pull request 7 from the branch of run %d had its base changed" % RUN,
            ),
        ):
            w = self.world()
            w["timelines"] = {7: timeline}
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(result, reason)
            # Rejected before the head commit's workflow file is read.
            self.assertNotIn(
                ["gh", "api", API + "contents/%s?ref=%s" % (WORKFLOW, self.proof_head)], calls
            )

        # A retarget on any pull request from the branch, not only the first.
        w = self.world()
        w["pulls"] = [pull("main"), pull("dev", number=8)]
        w["timelines"] = {8: [event("labeled"), event("base_ref_changed")]}
        self.assertNotProven(
            self.probe(w)[0], "pull request 8 from the branch of run %d had its base changed" % RUN
        )

        # An unreadable timeline.
        w = self.world()
        w["gh_fail"].add(timeline_path(7))
        self.assertNotProven(
            self.probe(w)[0],
            "could not read the timeline of pull request 7 from the branch of run %d" % RUN,
        )

        # A number that is not a positive integer never reaches the path.
        for number in ("7", 7.5, None, 0, -1, "7/../../x", "missing"):
            w = self.world()
            entry = pull("main")
            if number == "missing":
                del entry["number"]
            else:
                entry["number"] = number
            w["pulls"] = [entry]
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(
                result, "a pull request from the branch of run %d has no valid number" % RUN
            )
            self.assertEqual(timeline_calls(calls), [], number)

    def test_each_image_tag_is_the_source_tag_or_a_suffixed_one(self):
        for tag in ("v1.58.0", "v1.58.0-slim", "v1.59.0-slim", "v1.59.0-rc1", "v1.59.1", "v1.59.01", "v1.590.0"):
            w = self.world()
            image = "docker.io/futureagi/frontend:" + tag
            w["upgrades"][0][2]["source"]["components"]["frontend"]["image"] = image
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(
                result,
                "the upgrade marker records %s, whose tag is not the source %s or a suffixed form of it"
                % (image, LATEST),
            )
            # Rejected before the registry is asked about it.
            curl_args = [arg for call in calls if call[0] == "curl" for arg in call]
            self.assertFalse(any("futureagi/frontend" in arg for arg in curl_args), tag)

        w = self.world()
        gpu = "docker.io/futureagi/backend:v1.59.0-gpu"
        w["upgrades"][0][2]["source"]["components"]["backend"]["image"] = gpu
        w["registry"] = {
            gpu: index(COMPONENTS["backend"]["digest"]),
            FRONTEND: index(COMPONENTS["frontend"]["digest"]),
        }
        self.assertProven(self.probe(w)[0])

    # Refusal lines that no test above triggers.
    def test_bad_base_inputs_refuse_before_any_call(self):
        for overrides, reason in (
            ({"BASE": "HEAD"}, "CANDIDATE and BASE must be 40-hex commit ids"),
            ({"BASE": "0" * 40}, "CANDIDATE or BASE is not a commit in this checkout"),
            ({"REPO": "acme"}, "REPO is not owner/name"),
            ({"REPO_ID": "0"}, "REPO_ID is not a repository id"),
        ):
            result, calls, _, _ = self.probe(**overrides)
            self.assertNotProven(result, reason)
            self.assertEqual(calls, [], overrides)

    def test_an_unprintable_changed_path_is_not_echoed(self):
        result, calls, _, _ = self.probe(candidate=self.odd_path)
        self.assertNotProven(result, "a file other than release metadata changed")
        self.assertNotIn("a file other than release metadata changed:", result.stderr)
        self.assertNotIn("odd name", result.stderr)
        self.assertEqual(calls, [])

    def test_a_deleted_chart_runs_them(self):
        result, calls, _, _ = self.probe(candidate=self.no_chart, base=self.lines_only_chart)
        self.assertNotProven(result, "the candidate has no %s" % CHART)
        self.assertEqual(calls, [])

    def test_a_chart_path_that_is_a_directory_runs_them(self):
        result, calls, _, _ = self.probe(
            candidate=self.chart_dir_changelog, base=self.chart_dir
        )
        self.assertNotProven(result, "could not list the BASE and CANDIDATE trees")
        self.assertEqual(calls, [])

    def test_a_base_without_the_workflow_runs_them(self):
        result, calls, _, _ = self.probe(
            candidate=self.no_workflow_release, base=self.no_workflow
        )
        self.assertNotProven(result, "BASE has no %s" % WORKFLOW)
        self.assertEqual(calls, [])

    def test_the_a_b_c_listing_must_be_readable(self):
        for body in ({"total_count": 0}, b"<html>"):
            w = self.world()
            w["abc_list_body"] = body
            result, calls, _, _ = self.probe(w)
            self.assertNotProven(result, "the a-b-c marker list is not readable")
            self.assertNotIn(zip_call(ABC_ID), calls)

        w = self.world()
        w["abc_listing"][0]["id"] = "x"
        result, calls, _, _ = self.probe(w)
        self.assertNotProven(result, "the a-b-c marker list has an unexpected entry")
        self.assertNotIn(zip_call(ABC_ID), calls)

    def test_a_marker_listed_twice_is_checked_once(self):
        w = self.world()
        w["abc_marker"]["tested_tree"] = "e" * 40
        w["abc_listing"].append(copy.deepcopy(w["abc_listing"][0]))
        result = self.probe(w)[0]
        self.assertNotProven(result, "no qualifying proof among 2 candidates")
        self.assertIn(
            "could not make a scratch directory for a-b-c marker %d" % ABC_ID, result.stderr
        )

    def test_abc_and_upgrade_marker_keys_and_types(self):
        abc_bad = "a-b-c marker %d is not a valid marker" % ABC_ID
        for change in (
            {"source": {}},
            {"schema_version": 2},
            {"kind": "upgrade"},
            {"run_attempt": "1"},
            {"run_id": 0},
            {"run_id": 10 ** 15},
            {"tested_commit": "HEAD"},
            {"scenario": "forward"},
        ):
            w = self.world()
            w["abc_marker"].update(change)
            self.assertNotProven(self.probe(w)[0], abc_bad)
        w = self.world()
        del w["abc_marker"]["source"]
        self.assertNotProven(self.probe(w)[0], abc_bad)

        upgrade_bad = "upgrade marker 502 is not a valid marker"
        for change in (
            lambda m: m.update(scenario="sideways"),
            lambda m: m.update(source=None),
            lambda m: m["source"].update(fallback="false"),
            lambda m: m["source"].update(tag="v1.59"),
            lambda m: m["source"].update(note="extra"),
            lambda m: m["source"].update(components={}),
            lambda m: m["source"]["components"]["backend"].update(note="extra"),
            lambda m: m["source"]["components"].update(
                {"back end": copy.deepcopy(COMPONENTS["backend"])}
            ),
        ):
            w = self.world()
            change(w["upgrades"][0][2])
            self.assertNotProven(self.probe(w)[0], upgrade_bad)

    def test_the_run_must_name_a_head_commit(self):
        for head in ("HEAD", None):
            w = self.world()
            w["run"]["head_sha"] = head
            self.assertNotProven(self.probe(w)[0], "run %d has no head commit" % RUN)

    def test_the_head_tree_must_be_listable(self):
        w = self.world()
        tree = self.git("rev-parse", self.after_chart_dir + "^{tree}")
        w["abc_marker"]["tested_tree"] = tree
        w["run"]["head_sha"] = self.chart_dir
        w["distributed_marker"]["tested_head"] = self.chart_dir
        result = self.probe(w, candidate=self.after_chart_dir_release, base=self.after_chart_dir)[0]
        self.assertNotProven(result, "could not list the tree of the head of run %d" % RUN)

    def test_unreadable_documents_are_not_proofs(self):
        w = self.world()
        w["workflow"] = b"<html>"
        self.assertNotProven(self.probe(w)[0], "unreadable workflow file of run %d" % RUN)

        w = self.world()
        w["latest"] = b"<html>"
        self.assertNotProven(self.probe(w)[0], "unreadable latest release")

    def test_upgrade_jobs_must_be_known_and_single(self):
        w = self.world(legs=True)
        w["jobs"].append(job(UPGRADE_JOB + " (sideways)"))
        self.assertNotProven(self.probe(w)[0], "run %d has an unexpected upgrade job" % RUN)

        w = self.world(legs=True)
        w["jobs"].append(job(UPGRADE_JOB + " (forward)"))
        self.assertNotProven(self.probe(w)[0], "run %d has two forward upgrade jobs" % RUN)

        w = self.world(legs=True)
        (forward,) = [j for j in w["jobs"] if j["name"] == UPGRADE_JOB + " (forward)"]
        forward["conclusion"] = "failure"
        self.assertNotProven(self.probe(w)[0], "run %d has no successful forward upgrade leg" % RUN)

        # A failed leg that uploaded no marker still counts as a leg, so the
        # other leg's marker alone falls short.
        w = self.world(legs=True)
        (restore,) = [j for j in w["jobs"] if j["name"] == UPGRADE_JOB + " (restore)"]
        restore["conclusion"] = "failure"
        w["upgrades"].pop()
        w["run_artifacts"] = [
            a for a in w["run_artifacts"] if a["name"] != UPGRADE_ARTIFACT + "-restore"
        ]
        self.assertNotProven(
            self.probe(w)[0], "run %d has 2 upgrade legs but 1 upgrade markers" % RUN
        )

    def test_upgrade_markers_must_match_the_run(self):
        w = self.world()
        w["run_artifacts"].append(artifact(505, UPGRADE_ARTIFACT))
        result, calls, _, _ = self.probe(w)
        self.assertNotProven(result, "run %d has two %s artifacts" % (RUN, UPGRADE_ARTIFACT))
        self.assertNotIn(zip_call(505), calls)

        w = self.world()
        w["upgrades"][0][2]["tested_commit"] = "ef" * 20
        self.assertNotProven(
            self.probe(w)[0], "upgrade marker 502 records another commit than the a-b-c marker"
        )

        w = self.world()
        w["upgrades"][0][2]["scenario"] = "forward"
        self.assertNotProven(
            self.probe(w)[0], "upgrade marker 502 does not match the single upgrade job"
        )


def decide(**env):
    result = subprocess.run(
        ["bash", str(DECISION)],
        env={
            "PATH": "/usr/bin:/bin",
            "EVENT_NAME": "pull_request",
            "BASE_REF": "main",
            "LABELLED": "false",
            "TOOLING_CHANGED": "false",
            "BUILT_CHANGED": "false",
            **env,
        },
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return result.returncode
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


class ProvenDecisionTableTest(ProvenTestCase):
    def test_the_decision_skips_only_what_the_probe_proved(self):
        both = {"upgrade": "true", "abc": "true"}
        neither = {"upgrade": "false", "abc": "false"}
        proven = dict(line.split("=", 1) for line in self.probe()[0].stdout.splitlines())
        self.assertEqual(proven, {"proven": "true", "proven_run": str(RUN)})
        self.assertEqual(decide(PROVEN=proven["proven"], PROVEN_RUN=proven["proven_run"]), neither)
        self.assertEqual(
            decide(PROVEN=proven["proven"], PROVEN_RUN=proven["proven_run"], LABELLED="true"),
            both,
        )
        refused = dict(
            line.split("=", 1)
            for line in self.probe(candidate=self.code)[0].stdout.splitlines()
        )
        self.assertEqual(refused, {"proven": "false", "proven_run": ""})
        self.assertEqual(decide(PROVEN=refused["proven"], PROVEN_RUN=refused["proven_run"]), both)


if __name__ == "__main__":
    unittest.main()
