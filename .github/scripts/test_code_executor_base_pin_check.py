"""Tests for scripts/code-executor-base-pin-check.py and its backend-ci.yml job.

The check runs against a fake registry (a table of (method, URL) answers
that fails on any request it does not list) and a fake repository (a table
of commits, ancestry and blob ids), so nothing here touches the network or
Git. Run with: python3 -I .github/scripts/test_code_executor_base_pin_check.py
"""

import hashlib
import importlib.util
import io
import json
import re
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "code_executor_base_pin_check", ROOT / "scripts" / "code-executor-base-pin-check.py"
)
pin = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pin)

WORKFLOW = ROOT / ".github" / "workflows" / "backend-ci.yml"
TAG = "v1.4.0"
R = "a" * 40
HEAD = "b" * 40
OTHER = "c" * 40
MERGE = "f" * 40  # the pull_request checkout: GitHub's test merge commit
DOCKERFILE_BASE, REQUIREMENTS = pin.INPUTS
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
HUB = pin.HUB_TAG_URL.format(tag=TAG)
REGISTRY = pin.REGISTRY_URL


def digest_of(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


def ok(body=b"", headers=None):
    return pin.Response(200, headers or {}, body)


def encoded(document):
    return json.dumps(document, sort_keys=True).encode()


def published(revisions, index_type=OCI_INDEX, attestation=True, manifest_change=None):
    """The answers of a registry where TAG is published, one linux platform
    per {architecture: revision label} entry (None leaves the label out).
    manifest_change, if given, edits each platform manifest before it is
    encoded (the index then names the edited manifest's digest)."""
    routes = {
        ("GET", HUB): ok(b'{"name": "v1.4.0"}'),
        ("GET", pin.TOKEN_URL): ok(encoded({"token": "anonymous-pull"})),
    }
    entries = []
    for arch, revision in revisions.items():
        labels = {"org.opencontainers.image.version": TAG}
        if revision is not None:
            labels[pin.REVISION_LABEL] = revision
        config = encoded({"architecture": arch, "os": "linux", "config": {"Labels": labels}})
        document = {
            "schemaVersion": 2,
            "mediaType": OCI_MANIFEST,
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": digest_of(config),
                "size": len(config),
            },
            "layers": [],
        }
        if manifest_change is not None:
            manifest_change(document)
        manifest = encoded(document)
        routes[("GET", f"{REGISTRY}/blobs/{digest_of(config)}")] = ok(config)
        routes[("GET", f"{REGISTRY}/manifests/{digest_of(manifest)}")] = ok(manifest)
        entries.append(
            {
                "mediaType": OCI_MANIFEST,
                "digest": digest_of(manifest),
                "size": len(manifest),
                "platform": {"architecture": arch, "os": "linux"},
            }
        )
    if attestation:
        # Never fetched: not a linux platform.
        entries.append(
            {
                "mediaType": OCI_MANIFEST,
                "digest": "sha256:" + "d" * 64,
                "size": 1,
                "platform": {"architecture": "unknown", "os": "unknown"},
            }
        )
    index = encoded({"schemaVersion": 2, "mediaType": index_type, "manifests": entries})
    routes[("HEAD", f"{REGISTRY}/manifests/{TAG}")] = ok(
        headers={"docker-content-digest": digest_of(index)}
    )
    routes[("GET", f"{REGISTRY}/manifests/{digest_of(index)}")] = ok(
        index, {"content-type": index_type}
    )
    return routes


TAG_HEAD = ("HEAD", f"{REGISTRY}/manifests/{TAG}")


def index_digest(routes):
    """The digest TAG resolves to in these answers."""
    return routes[TAG_HEAD].headers["docker-content-digest"]


def index_document(routes):
    return json.loads(routes[("GET", f"{REGISTRY}/manifests/{index_digest(routes)}")].body)


def reindex(routes, change):
    """routes with the index edited by change(index document); TAG then
    resolves to the edited index's digest."""
    old = routes.pop(("GET", f"{REGISTRY}/manifests/{index_digest(routes)}"))
    document = json.loads(old.body)
    change(document)
    body = encoded(document)
    routes[TAG_HEAD] = ok(headers={"docker-content-digest": digest_of(body)})
    routes[("GET", f"{REGISTRY}/manifests/{digest_of(body)}")] = ok(body, old.headers)
    return routes


class FakeRegistry:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers):
        self.calls.append((method, url, dict(headers)))
        answer = self.routes.get((method, url))
        if answer is None:
            raise AssertionError(f"unexpected request {method} {url}")
        if isinstance(answer, BaseException):
            raise answer
        return answer


class FakeGit:
    """Commits R, HEAD and MERGE, R an ancestor of HEAD, both inputs
    blob-equal in all three."""

    def __init__(self, commits=(R, HEAD, MERGE), ancestor=0, blobs=None, broken=False):
        self.commits = set(commits)
        self.ancestor = ancestor
        self.blobs = {}
        for sha in (R, HEAD, MERGE):
            self.blobs[(sha, DOCKERFILE_BASE)] = "1" * 40
            self.blobs[(sha, REQUIREMENTS)] = "2" * 40
        self.blobs.update(blobs or {})
        self.broken = broken
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if self.broken:
            return 128, ""
        if args[:2] == ["cat-file", "-e"] and args[2].endswith("^{commit}"):
            return (0, "") if args[2][: -len("^{commit}")] in self.commits else (128, "")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return self.ancestor, ""
        if args[:3] == ["rev-parse", "--verify", "--end-of-options"]:
            sha, _, path = args[3].partition(":")
            blob = self.blobs.get((sha, path))
            return (0, blob) if blob else (128, "")
        raise AssertionError(f"unexpected git {args}")


def run(routes, git=None, tag=TAG, head=HEAD, digest="", tested=None):
    fetch = FakeRegistry(routes)
    git = git or FakeGit()
    return pin.verdict(tag, head, fetch, git, digest, tested), fetch, git


class Verdict(unittest.TestCase):
    def assertFailsWith(self, result, *needles):
        passed, message, _ = result
        self.assertFalse(passed, message)
        for needle in needles:
            self.assertIn(needle, message)

    def assertPublishedFails(self, routes, *needles, git=None, **options):
        result, _, _ = run(routes, git, **options)
        self.assertFailsWith(result, "was not published first from this change", *needles)
        self.assertNotIn("re-run the job", result[1])
        self.assertEqual(result[2], pin.DOCKERFILE)

    def assertUnreadable(self, routes, *needles):
        """A registry that could not be read: fail, advise a re-run, and do
        not tell the author to change the pin."""
        result, _, git = run(routes)
        self.assertFailsWith(result, "could not be read", "re-run the job", *needles)
        self.assertNotIn("was not published first", result[1])
        self.assertIsNone(result[2])
        self.assertEqual(git.calls, [])

    def test_an_unpublished_tag_passes_without_reading_the_registry(self):
        (passed, message, _), fetch, git = run({("GET", HUB): pin.Response(404, {}, b"")})
        self.assertTrue(passed, message)
        self.assertIn("is not published yet", message)
        self.assertEqual([(m, u) for m, u, _ in fetch.calls], [("GET", HUB)])
        self.assertEqual(git.calls, [])

    def test_a_published_first_tag_passes(self):
        (passed, message, _), fetch, git = run(published({"amd64": R, "arm64": R}))
        self.assertTrue(passed, message)
        self.assertIn(f"published from {R}", message)
        self.assertIn("linux/amd64, linux/arm64", message)
        # The tag is resolved once, with a HEAD; everything after is by digest.
        registry = [(m, u) for m, u, _ in fetch.calls if u.startswith(REGISTRY)]
        self.assertEqual(registry[0], ("HEAD", f"{REGISTRY}/manifests/{TAG}"))
        self.assertEqual(len(registry), 1 + 1 + 2 + 2)
        for method, url in registry[1:]:
            self.assertEqual(method, "GET")
            self.assertRegex(url, r"/(manifests|blobs)/sha256:[0-9a-f]{64}$")
        # Anonymous: the only credential is the pull token auth.docker.io gave.
        for _, url, headers in fetch.calls:
            if url.startswith(REGISTRY):
                self.assertEqual(headers.get("Authorization"), "Bearer anonymous-pull")
            else:
                self.assertNotIn("Authorization", headers)
        self.assertIn(["merge-base", "--is-ancestor", R, HEAD], git.calls)

    def test_a_docker_manifest_list_passes(self):
        index_type = "application/vnd.docker.distribution.manifest.list.v2+json"
        (passed, message, _), _, _ = run(published({"amd64": R}, index_type))
        self.assertTrue(passed, message)

    def test_a_revision_that_is_not_an_ancestor_fails(self):
        self.assertPublishedFails(
            published({"amd64": R, "arm64": R}), "is not an ancestor", git=FakeGit(ancestor=1)
        )

    def test_a_different_dockerfile_base_fails(self):
        git = FakeGit(blobs={(HEAD, DOCKERFILE_BASE): "3" * 40})
        self.assertPublishedFails(
            published({"amd64": R, "arm64": R}), f"{DOCKERFILE_BASE} differs", git=git
        )

    def test_a_different_requirements_file_fails(self):
        git = FakeGit(blobs={(HEAD, REQUIREMENTS): "3" * 40})
        self.assertPublishedFails(
            published({"amd64": R, "arm64": R}), f"{REQUIREMENTS} differs", git=git
        )

    def test_an_input_missing_at_one_side_fails(self):
        git = FakeGit()
        del git.blobs[(R, REQUIREMENTS)]
        self.assertPublishedFails(published({"amd64": R}), f"cannot read {REQUIREMENTS}", git=git)

    def test_platforms_that_disagree_fail(self):
        self.assertPublishedFails(published({"amd64": R, "arm64": OTHER}), "disagree")

    def test_a_missing_label_fails(self):
        self.assertPublishedFails(published({"amd64": R, "arm64": None}), "label")

    def test_a_revision_that_is_not_a_full_sha_fails(self):
        for revision in ("unknown", R[:12], R.upper(), R + "\n", ""):
            with self.subTest(revision=revision):
                expected = "label" if revision == "" else "not a full 40-hex commit sha"
                self.assertPublishedFails(published({"amd64": revision, "arm64": revision}), expected)

    def test_registry_status_and_network_errors_fail_with_a_re_run(self):
        base = published({"amd64": R, "arm64": R})
        index_url = f"{REGISTRY}/manifests/{index_digest(base)}"
        for key, answer in (
            (("GET", pin.TOKEN_URL), OSError("connection reset")),
            (("GET", pin.TOKEN_URL), urllib.error.URLError("dns")),
            (("GET", pin.TOKEN_URL), pin.Response(503, {}, b"")),
            (("GET", pin.TOKEN_URL), pin.Response(429, {}, b"")),
            (TAG_HEAD, pin.Response(429, {}, b"")),
            (TAG_HEAD, pin.Response(500, {}, b"")),
            (("GET", index_url), pin.Response(502, {}, b"")),
            (("GET", index_url), TimeoutError("timed out")),
        ):
            with self.subTest(request=key, answer=answer):
                self.assertUnreadable({**base, key: answer})

    def test_a_rate_limited_tag_resolution_says_re_run(self):
        base = published({"amd64": R, "arm64": R})
        self.assertUnreadable({**base, TAG_HEAD: pin.Response(429, {}, b"")}, "HTTP 429")

    def test_unusable_registry_answers_fail(self):
        base = published({"amd64": R, "arm64": R})
        for key, answer, needle in (
            (("GET", pin.TOKEN_URL), ok(b"not json"), "is not JSON"),
            (("GET", pin.TOKEN_URL), ok(b"{}"), "without a token"),
            (("GET", pin.TOKEN_URL), ok(b"[]"), "is not a JSON object"),
            (("GET", pin.TOKEN_URL), ok(b" " * (pin.MAX_BODY + 1)), "answered more than"),
            (TAG_HEAD, ok(), "resolved to no sha256 digest"),  # no digest header
        ):
            with self.subTest(request=key, needle=needle):
                self.assertPublishedFails({**base, key: answer}, needle)

    def test_index_without_manifests_fails(self):
        for manifests in ([], {}, None):
            with self.subTest(manifests=manifests):
                routes = reindex(published({"amd64": R}), lambda i: i.update(manifests=manifests))
                self.assertPublishedFails(routes, "lists no manifests")

    def test_an_entry_without_a_platform_fails(self):
        routes = reindex(published({"amd64": R}), lambda i: i["manifests"][0].pop("platform"))
        self.assertPublishedFails(routes, "has an entry without a platform")

    def test_a_linux_entry_with_a_bad_digest_fails(self):
        for digest in ("sha256:xyz", None, "sha512:" + "0" * 128):
            with self.subTest(digest=digest):
                routes = reindex(
                    published({"amd64": R}), lambda i: i["manifests"][0].update(digest=digest)
                )
                self.assertPublishedFails(routes, "has no sha256 manifest digest")

    def test_a_linux_entry_that_is_not_an_image_manifest_fails(self):
        routes = reindex(
            published({"amd64": R}), lambda i: i["manifests"][0].update(mediaType=OCI_INDEX)
        )
        self.assertPublishedFails(routes, "'linux/amd64' is not an image manifest (media type")

    def test_a_fetched_manifest_that_is_not_an_image_manifest_fails(self):
        routes = published({"amd64": R}, manifest_change=lambda m: m.update(mediaType=OCI_INDEX))
        self.assertPublishedFails(routes, "('linux/amd64') is not an image manifest")

    def test_a_manifest_without_a_config_digest_fails(self):
        for change in (lambda m: m.pop("config"), lambda m: m["config"].update(digest="sha256:xyz")):
            with self.subTest(change=change):
                routes = published({"amd64": R}, manifest_change=change)
                self.assertPublishedFails(routes, "has no sha256 config digest")

    def test_a_platform_listed_twice_fails(self):
        routes = reindex(
            published({"amd64": R}), lambda i: i["manifests"].append(dict(i["manifests"][0]))
        )
        self.assertPublishedFails(routes, "lists 'linux/amd64' twice")

    # A digest in the pin: a build uses it and ignores the tag.

    def test_a_pinned_digest_that_is_the_tags_index_passes(self):
        routes = published({"amd64": R, "arm64": R})
        (passed, message, _), _, _ = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)
        self.assertIn(f"pinned by its index digest {index_digest(routes)}", message)

    def test_a_pinned_digest_of_another_index_fails(self):
        routes = published({"amd64": R, "arm64": R})
        other = "sha256:" + "e" * 64
        self.assertPublishedFails(routes, f"the pin names {other}", index_digest(routes), digest=other)

    def test_a_pinned_digest_of_one_platform_manifest_fails(self):
        routes = published({"amd64": R, "arm64": R})
        amd64 = next(
            e["digest"] for e in index_document(routes)["manifests"]
            if e["platform"] == {"architecture": "amd64", "os": "linux"}
        )
        self.assertPublishedFails(routes, f"the pin names {amd64}", digest=amd64)

    def test_a_pinned_digest_on_an_unpublished_tag_fails(self):
        digest = "sha256:" + "e" * 64
        (passed, message, where), fetch, git = run({("GET", HUB): pin.Response(404, {}, b"")}, digest=digest)
        self.assertFalse(passed, message)
        self.assertIn("is not published", message)
        self.assertIn(digest, message)
        self.assertEqual(where, pin.DOCKERFILE)
        self.assertEqual(git.calls, [])

    # On pull_request the checkout is the test merge commit (tested).

    def test_a_merge_commit_with_the_same_inputs_passes(self):
        (passed, message, _), _, git = run(published({"amd64": R, "arm64": R}), tested=MERGE)
        self.assertTrue(passed, message)
        self.assertIn(f"the checkout {MERGE}", message)
        for path in pin.INPUTS:
            self.assertIn(["rev-parse", "--verify", "--end-of-options", f"{MERGE}:{path}"], git.calls)
        # Ancestry is required of the head; the merge commit has it as a parent.
        self.assertIn(["merge-base", "--is-ancestor", R, HEAD], git.calls)

    def test_a_merge_commit_with_different_inputs_fails(self):
        for path in pin.INPUTS:
            with self.subTest(path=path):
                git = FakeGit(blobs={(MERGE, path): "3" * 40})
                self.assertPublishedFails(
                    published({"amd64": R, "arm64": R}),
                    f"{path} differs",
                    f"the checkout {MERGE}",
                    git=git,
                    tested=MERGE,
                )

    def test_a_merge_commit_missing_from_the_clone_fails(self):
        self.assertPublishedFails(
            published({"amd64": R}),
            f"the checkout {MERGE} is not a commit",
            git=FakeGit(commits=(R, HEAD)),
            tested=MERGE,
        )

    def test_a_tag_lookup_error_fails(self):
        for answer in (pin.Response(500, {}, b""), pin.Response(429, {}, b""), OSError("dns")):
            with self.subTest(answer=answer):
                result, _, git = run({("GET", HUB): answer})
                self.assertFailsWith(result, "re-run the job")
                self.assertEqual(git.calls, [])

    def test_content_that_does_not_match_its_digest_fails(self):
        routes = published({"amd64": R})
        for key, answer in routes.items():
            if key[0] == "GET" and "/blobs/" in key[1]:
                routes[key] = ok(answer.body.replace(R.encode(), b"e" * 40))
        self.assertPublishedFails(routes, "returned content with digest")

    def test_a_single_arch_tag_fails(self):
        routes = published({"amd64": R})
        manifest_url = next(u for m, u in routes if "/manifests/sha256:" in u and not routes[(m, u)].headers)
        body = routes[("GET", manifest_url)].body
        routes[("HEAD", f"{REGISTRY}/manifests/{TAG}")] = ok(headers={"docker-content-digest": digest_of(body)})
        self.assertPublishedFails(routes, "is not a multi-arch index")

    def test_an_index_without_linux_platforms_fails(self):
        self.assertPublishedFails(published({}), "no linux platform")

    def test_git_errors_fail(self):
        self.assertPublishedFails(published({"amd64": R}), "is not a commit in this clone", git=FakeGit(broken=True))
        self.assertPublishedFails(published({"amd64": R}), "--is-ancestor", git=FakeGit(ancestor=128))

    def test_a_revision_missing_from_the_clone_fails(self):
        self.assertPublishedFails(
            published({"amd64": R}), f"the published revision {R} is not a commit", git=FakeGit(commits=(HEAD,))
        )

    def test_a_head_missing_from_the_clone_fails(self):
        self.assertPublishedFails(
            published({"amd64": R}), f"the head {HEAD} is not a commit", git=FakeGit(commits=(R,))
        )

    def test_bad_arguments_fail_before_any_request(self):
        for tag, head, digest, tested in (
            ("latest", HEAD, "", None),
            ("v1.2", HEAD, "", None),
            (TAG, "HEAD", "", None),
            (TAG, HEAD[:39], "", None),
            (TAG, HEAD, "sha256:xyz", None),
            (TAG, HEAD, "a" * 64, None),
            (TAG, HEAD, None, None),
            (TAG, HEAD, "", "HEAD"),
            (TAG, HEAD, "", ""),
        ):
            with self.subTest(tag=tag, head=head, digest=digest, tested=tested):
                result, fetch, _ = run({}, tag=tag, head=head, digest=digest, tested=tested)
                self.assertFalse(result[0])
                self.assertEqual(fetch.calls, [])


class FakeHttpResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.closed = False

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]

    def close(self):
        self.closed = True


class HttpFetch(unittest.TestCase):
    """http_fetch against a stub opener (no network)."""

    def fetch(self, answer, method="GET", headers=None):
        opened = []
        handlers = []

        class Opener:
            def open(self, request, timeout=None):
                opened.append((request, timeout))
                if isinstance(answer, BaseException):
                    raise answer
                return answer

        def build_opener(*given):
            handlers.extend(given)
            return Opener()

        with mock.patch.object(pin.urllib.request, "build_opener", build_opener):
            response = pin.http_fetch(method, "https://registry-1.docker.io/v2/x", headers or {})
        return response, opened, handlers

    def test_authorization_is_never_redirected(self):
        answer = FakeHttpResponse(200, b"{}", {"Content-Type": "application/json"})
        response, opened, handlers = self.fetch(
            answer, headers={"Authorization": "Bearer t", "Accept": "a"}
        )
        (request, timeout), = opened
        self.assertEqual(handlers, [pin._HttpsOnlyRedirect])
        self.assertEqual(timeout, pin.TIMEOUT)
        self.assertEqual(request.unredirected_hdrs.get("Authorization"), "Bearer t")
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(request.headers.get("Accept"), "a")
        self.assertEqual((response.status, response.body), (200, b"{}"))
        self.assertEqual(response.headers, {"content-type": "application/json"})
        self.assertTrue(answer.closed)

    def test_a_head_request_reads_no_body(self):
        response, _, _ = self.fetch(FakeHttpResponse(200, b"ignored"), method="HEAD")
        self.assertEqual(response.body, b"")

    def test_a_body_over_the_cap_fails(self):
        answer = FakeHttpResponse(200, b"x" * (pin.MAX_BODY + 1))
        with self.assertRaises(pin.CheckFailed):
            self.fetch(answer)
        self.assertTrue(answer.closed)

    def test_an_http_error_status_is_an_answer(self):
        error = urllib.error.HTTPError(
            "https://registry-1.docker.io/v2/x", 404, "Not Found", {}, io.BytesIO(b"missing")
        )
        response, _, _ = self.fetch(error)
        self.assertEqual((response.status, response.body), (404, b"missing"))

    def test_a_network_error_raises(self):
        with self.assertRaises(OSError):
            self.fetch(urllib.error.URLError("dns"))

    def test_redirects_stay_on_https_and_drop_the_token(self):
        handler = pin._HttpsOnlyRedirect()
        request = urllib.request.Request("https://registry-1.docker.io/v2/x/blobs/y", method="GET")
        request.add_unredirected_header("Authorization", "Bearer t")
        request.add_header("Accept", "a")
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(request, None, 307, "Temporary Redirect", {}, "http://cdn.example/y")
        followed = handler.redirect_request(
            request, None, 307, "Temporary Redirect", {}, "https://cdn.example/y"
        )
        self.assertEqual(followed.full_url, "https://cdn.example/y")
        self.assertNotIn("Authorization", dict(followed.header_items()))


class Main(unittest.TestCase):
    def main(self, routes, git=None, digest="", tested=HEAD):
        out = io.StringIO()
        argv = ["--tag", TAG, "--digest", digest, "--head", HEAD, "--tested", tested]
        with redirect_stdout(out):
            code = pin.main(argv, FakeRegistry(routes), git or FakeGit())
        return code, out.getvalue()

    def test_a_pass_exits_zero(self):
        code, out = self.main(published({"amd64": R, "arm64": R}))
        self.assertEqual(code, 0, out)
        self.assertNotIn("::error", out)

    def test_digest_and_tested_reach_the_verdict(self):
        routes = published({"amd64": R, "arm64": R})
        code, out = self.main(routes, digest=index_digest(routes), tested=MERGE)
        self.assertEqual(code, 0, out)
        self.assertIn(index_digest(routes), out)
        self.assertIn(f"the checkout {MERGE}", out)
        code, out = self.main(routes, git=FakeGit(blobs={(MERGE, REQUIREMENTS): "3" * 40}), tested=MERGE)
        self.assertEqual(code, 1, out)
        self.assertIn(f"the checkout {MERGE}", out)

    def test_digest_and_tested_are_required(self):
        for argv in (
            ["--tag", TAG, "--head", HEAD, "--tested", HEAD],
            ["--tag", TAG, "--digest", "", "--head", HEAD],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    pin.main(argv, FakeRegistry({}), FakeGit())
                self.assertEqual(raised.exception.code, 2)

    def test_a_failure_is_one_annotation_on_the_dockerfile(self):
        code, out = self.main(published({"amd64": R, "arm64": OTHER}))
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("::error file=futureagi/code-executor/Dockerfile::"), out)
        self.assertEqual(out.count("\n"), 1)

    def test_registry_text_cannot_start_a_workflow_command(self):
        code, out = self.main(published({"amd64": "x\n::warning::injected%", "arm64": R}))
        self.assertEqual(code, 1)
        self.assertEqual(out.count("\n"), 1)
        self.assertNotIn("\n::warning", out)
        self.assertEqual(pin.escape("a%b\r\nc"), "a%25b%0D%0Ac")


def job_block(text, job):
    """The lines of one job under `jobs:`, up to the next job key."""
    match = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", text, re.M | re.S)
    if match is None:
        raise AssertionError(f"no job {job} in {WORKFLOW}")
    return match.group(1)


class Workflow(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_the_pin_job_runs_the_check_on_the_head_with_full_history(self):
        job = job_block(self.text, "code-executor-base-pin")
        # A required check name (through "Backend Tests Pass"); keep it.
        self.assertIn("    name: code-executor base pin is new\n", job)
        self.assertIn("if: needs.changes.outputs.executor_base == 'true'", job)
        self.assertIn("          fetch-depth: 0\n", job)
        self.assertIn("          persist-credentials: false\n", job)
        self.assertIn("HEAD_SHA: ${{ github.event.pull_request.head.sha || github.sha }}", job)
        self.assertIn("tag=$(scripts/code-executor-base-pin.sh)", job)
        self.assertIn("digest=$(scripts/code-executor-base-pin.sh --digest)", job)
        self.assertIn("tested=$(git rev-parse --verify HEAD)", job)
        self.assertIn(
            'python3 -I scripts/code-executor-base-pin-check.py --tag "$tag" --digest "$digest" \\\n'
            '            --head "$HEAD_SHA" --tested "$tested"\n',
            job,
        )
        self.assertNotIn("curl", job)

    def test_this_file_runs_in_the_scope_policy_job(self):
        job = job_block(self.text, "policy-self-test")
        self.assertNotIn("\n    if:", job)
        self.assertIn("run: python3 -I .github/scripts/test_code_executor_base_pin_check.py", job)


if __name__ == "__main__":
    unittest.main(verbosity=2)
