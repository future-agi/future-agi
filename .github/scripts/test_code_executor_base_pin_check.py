"""Tests for scripts/code-executor-base-pin-check.py and its backend-ci.yml job.

The check runs against a fake registry (a table of (method, URL) answers
that raises UnexpectedCall on any request it does not list) and a fake
repository (a table of commits, ancestry and tree entries), so nothing here
reaches Docker Hub. One test serves a redirect on 127.0.0.1 to check
http_fetch itself, and https_served answers https in-process behind
http_fetch's real urllib opener, so a followed redirect is seen as sent;
Recipe parses Dockerfile.base (failing closed on what it does not model)
and checks it against RECIPE; RunGit runs run_git against a temporary repository it
creates with git; PinScript runs scripts/code-executor-base-pin.sh with bash
on temporary Dockerfiles. Run with:
python3 -I .github/scripts/test_code_executor_base_pin_check.py
"""

import hashlib
import http.client
import http.server
import importlib.util
import io
import json
import os
import posixpath
import re
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import urllib.response
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "code_executor_base_pin_check", ROOT / "scripts" / "code-executor-base-pin-check.py"
)
pin = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pin)

WORKFLOW = ROOT / ".github" / "workflows" / "backend-ci.yml"
PUBLISH_WORKFLOW = ROOT / ".github" / "workflows" / "base-image-publish.yml"
TESTING = ROOT / "TESTING.md"
PIN_SCRIPT = ROOT / "scripts" / "code-executor-base-pin.sh"
TAG = "v1.4.0"
R = "a" * 40
HEAD = "b" * 40
OTHER = "c" * 40
MERGE = "f" * 40  # the pull_request checkout: GitHub's test merge commit
DOCKERFILE_BASE = "futureagi/code-executor/Dockerfile.base"
REQUIREMENTS = "futureagi/code-executor/requirements.sandbox.txt"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
DOCKER_CONFIG = "application/vnd.docker.container.image.v1+json"
HUB = pin.HUB_TAG_URL.format(tag=TAG)
TOKEN = ("GET", pin.TOKEN_URL)
REGISTRY = pin.REGISTRY_URL
TAG_HEAD = ("HEAD", f"{REGISTRY}/manifests/{TAG}")
BEARER = "Bearer anonymous-pull"


class UnexpectedCall(BaseException):
    """Raised by the fakes on a call they do not list. Derived from
    BaseException, so the check's `except Exception` cannot turn it into a
    verdict: the test errors instead."""


class Redirect:
    """A 3xx answer to location. The fake follows it only when the request
    asks for redirects (blob GETs), without the Authorization header, the way
    http_fetch does."""

    def __init__(self, location, status=302):
        self.location = location
        self.status = status


def digest_of(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


def ok(body=b"", headers=None):
    return pin.Response(200, headers or {}, body)


def missing():
    return pin.Response(404, {}, b"")


def encoded(document):
    return json.dumps(document, sort_keys=True).encode()


def published(revisions, index_type=None, attestation=None, manifest_change=None, docker=False):
    """The answers of a registry where TAG is published, one linux platform
    per {architecture: revision label} entry (None leaves the label out).
    docker=True is the Docker v2 shape (manifest list, v2 manifests and
    configs, no attestation entry); otherwise OCI with an unknown/unknown
    attestation entry. manifest_change, if given, edits each platform
    manifest before it is encoded (the index then names the edited
    manifest's digest)."""
    manifest_type = DOCKER_MANIFEST if docker else OCI_MANIFEST
    config_type = DOCKER_CONFIG if docker else OCI_CONFIG
    index_type = index_type or (DOCKER_LIST if docker else OCI_INDEX)
    attestation = (not docker) if attestation is None else attestation
    routes = {
        ("GET", HUB): ok(b'{"name": "v1.4.0"}'),
        TOKEN: ok(encoded({"token": "anonymous-pull"})),
    }
    entries = []
    for arch, revision in revisions.items():
        labels = {"org.opencontainers.image.version": TAG}
        if revision is not None:
            labels[pin.REVISION_LABEL] = revision
        config = encoded({"architecture": arch, "os": "linux", "config": {"Labels": labels}})
        document = {
            "schemaVersion": 2,
            "mediaType": manifest_type,
            "config": {"mediaType": config_type, "digest": digest_of(config), "size": len(config)},
            "layers": [],
        }
        if manifest_change is not None:
            manifest_change(document)
        manifest = encoded(document)
        routes[("GET", f"{REGISTRY}/blobs/{digest_of(config)}")] = ok(config)
        routes[("GET", f"{REGISTRY}/manifests/{digest_of(manifest)}")] = ok(
            manifest, {"content-type": manifest_type}
        )
        entries.append(
            {
                "mediaType": manifest_type,
                "digest": digest_of(manifest),
                "size": len(manifest),
                "platform": {"architecture": arch, "os": "linux"},
            }
        )
    if attestation:
        # Never fetched: the unknown/unknown attestation entry is skipped.
        entries.append(
            {
                "mediaType": OCI_MANIFEST,
                "digest": "sha256:" + "d" * 64,
                "size": 1,
                "platform": {"architecture": "unknown", "os": "unknown"},
            }
        )
    index = encoded({"schemaVersion": 2, "mediaType": index_type, "manifests": entries})
    routes[TAG_HEAD] = ok(headers={"docker-content-digest": digest_of(index)})
    routes[("GET", f"{REGISTRY}/manifests/{digest_of(index)}")] = ok(
        index, {"content-type": index_type}
    )
    return routes


def unpublished():
    """Docker Hub's tag API and the registry both answer 404 for TAG."""
    return {
        ("GET", HUB): missing(),
        TOKEN: ok(encoded({"token": "anonymous-pull"})),
        TAG_HEAD: missing(),
    }


def index_digest(routes):
    """The digest TAG resolves to in these answers."""
    return routes[TAG_HEAD].headers["docker-content-digest"]


def pinned(routes):
    """The digest a pin would name for these answers ("" when TAG resolves to
    none here)."""
    answer = routes.get(TAG_HEAD)
    return answer.headers.get("docker-content-digest", "") if isinstance(answer, pin.Response) else ""


def index_url(routes):
    return f"{REGISTRY}/manifests/{index_digest(routes)}"


def index_document(routes):
    return json.loads(routes[("GET", index_url(routes))].body)


def manifest_urls(routes):
    """The platform manifest GETs (every manifest by digest but the index)."""
    return [
        url
        for method, url in routes
        if method == "GET" and "/manifests/sha256:" in url and url != index_url(routes)
    ]


def blob_urls(routes):
    return [url for method, url in routes if method == "GET" and "/blobs/" in url]


def reindex(routes, change):
    """routes with the index edited by change(index document); TAG then
    resolves to the edited index's digest."""
    old = routes.pop(("GET", index_url(routes)))
    document = json.loads(old.body)
    change(document)
    body = encoded(document)
    routes[TAG_HEAD] = ok(headers={"docker-content-digest": digest_of(body)})
    routes[("GET", f"{REGISTRY}/manifests/{digest_of(body)}")] = ok(body, old.headers)
    return routes


class FakeRegistry:
    """Answers from a {(method, url): answer} table. An answer is a Response,
    an exception to raise, a Redirect, or a list of those consumed one per
    request (so a list fixes how many requests may be made)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def __call__(self, method, url, headers, redirects=False):
        self.calls.append((method, url, dict(headers), redirects))
        if (method, url) not in self.routes:
            raise UnexpectedCall(f"unexpected request {method} {url}")
        answer = self.routes[(method, url)]
        if isinstance(answer, list):
            if not answer:
                raise UnexpectedCall(f"one request too many: {method} {url}")
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, Redirect):
            if not redirects:
                return pin.Response(answer.status, {"location": answer.location}, b"")
            kept = {k: v for k, v in headers.items() if k.lower() != "authorization"}
            return self(method, answer.location, kept, redirects)
        return answer


@contextmanager
def https_served(answers, seen):
    """http_fetch with its real urllib opener (its redirect handlers and all),
    https answered in-process from answers {url: (status, headers, body)}.
    seen gets (url, {lower-cased name: value}) of every request as it goes
    out, unredirected headers (Authorization) included."""
    real_build_opener = urllib.request.build_opener

    class Served(urllib.request.HTTPSHandler):
        def https_open(self, request):
            seen.append((request.full_url, {k.lower(): v for k, v in request.header_items()}))
            if request.full_url not in answers:
                raise UnexpectedCall(f"unexpected request {request.get_method()} {request.full_url}")
            status, headers, body = answers[request.full_url]
            message = http.client.HTTPMessage()
            for name, value in headers.items():
                message[name] = value
            response = urllib.response.addinfourl(io.BytesIO(body), message, request.full_url, status)
            response.msg = "OK" if status == 200 else "Redirect"
            return response

    def build_opener(*handlers):
        return real_build_opener(*handlers, Served)

    with mock.patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"}):
        with mock.patch.object(pin.urllib.request, "build_opener", build_opener):
            yield


def entry(oid, mode="100644", kind="blob"):
    return (mode, kind, oid)


class FakeGit:
    """Commits R, HEAD and MERGE, R an ancestor of HEAD, every RECIPE file a
    regular file with the same blob in all three. An entries value is a
    (mode, kind, oid) tuple, None (path missing), a str (raw ls-tree output)
    or an int (ls-tree exit code)."""

    def __init__(self, commits=(R, HEAD, MERGE), ancestor=0, entries=None, broken=False):
        self.commits = set(commits)
        self.ancestor = ancestor
        self.entries = {}
        for sha in (R, HEAD, MERGE):
            for number, path in enumerate(pin.RECIPE, start=1):
                self.entries[(sha, path)] = entry(str(number) * 40)
        self.entries.update(entries or {})
        self.broken = broken
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if self.broken:
            return 128, ""
        if len(args) == 3 and args[:2] == ["cat-file", "-e"] and args[2].endswith("^{commit}"):
            return (0, "") if args[2][: -len("^{commit}")] in self.commits else (128, "")
        if len(args) == 4 and args[:2] == ["merge-base", "--is-ancestor"]:
            return self.ancestor, ""
        if len(args) == 5 and args[:2] == ["ls-tree", "--full-tree"] and args[3] == "--":
            found = self.entries.get((args[2], args[4]))
            if found is None:
                return 0, ""
            if isinstance(found, int):
                return found, ""
            if isinstance(found, str):
                return 0, found
            mode, kind, oid = found
            return 0, f"{mode} {kind} {oid}\t{args[4]}"
        raise UnexpectedCall(f"unexpected git {args}")


def run(routes, git=None, tag=TAG, head=HEAD, digest="", tested=None):
    fetch = FakeRegistry(routes)
    git = git or FakeGit()
    result = pin.verdict(tag, head, fetch, git, digest, tested, sleep=fetch.sleep)
    return result, fetch, git


def requests(fetch):
    return [(method, url) for method, url, *_ in fetch.calls]


class Verdict(unittest.TestCase):
    def assertFailsWith(self, result, *needles):
        passed, message, _ = result
        self.assertFalse(passed, message)
        for needle in needles:
            self.assertIn(needle, message)

    def assertPublishedFails(self, routes, *needles, git=None, **options):
        """A failed publish-first condition: fail on the Dockerfile, say how
        to fix the pin, no re-run. Pinned by the tag's digest unless given."""
        options.setdefault("digest", pinned(routes))
        result, _, _ = run(routes, git, **options)
        self.assertFailsWith(result, "was not published first from this change", *needles)
        self.assertNotIn("re-run the job", result[1])
        self.assertEqual(result[2], pin.DOCKERFILE)

    def assertUnreadable(self, routes, *needles, **options):
        """A registry that could not be read: fail, advise a re-run, and do
        not tell the author to change the pin."""
        options.setdefault("digest", pinned(routes))
        result, fetch, git = run(routes, **options)
        self.assertFailsWith(result, "could not be read", "re-run the job", *needles)
        self.assertNotIn("was not published first", result[1])
        self.assertIsNone(result[2])
        self.assertEqual(git.calls, [])
        return fetch

    # Unpublished: Docker Hub's tag API and the registry both answer 404.

    def test_an_unpublished_tag_passes_after_the_registry_answers_404_too(self):
        (passed, message, _), fetch, git = run(unpublished())
        self.assertTrue(passed, message)
        self.assertIn("is not published yet", message)
        self.assertEqual(requests(fetch), [("GET", HUB), TOKEN, TAG_HEAD])
        _, _, headers, redirects = fetch.calls[2]
        self.assertEqual(headers, {"Authorization": BEARER, "Accept": pin.TAG_ACCEPT})
        self.assertNotIn("Authorization", fetch.calls[0][2])
        self.assertNotIn("Authorization", fetch.calls[1][2])
        self.assertFalse(any(call[3] for call in fetch.calls))
        self.assertEqual(git.calls, [])
        self.assertEqual(fetch.sleeps, [])

    def test_a_tag_the_registry_still_serves_is_not_unpublished(self):
        routes = {**unpublished(), TAG_HEAD: [ok(headers={"docker-content-digest": "sha256:" + "e" * 64})]}
        (passed, message, where), fetch, git = run(routes)
        self.assertFalse(passed, message)
        self.assertIn("could not be confirmed unpublished", message)
        self.assertIn("the registry serves the tag", message)
        self.assertNotIn("not published yet", message)
        self.assertIsNone(where)
        self.assertEqual(git.calls, [])

    def test_any_other_registry_answer_for_an_unpublished_tag_fails_without_a_retry(self):
        for answer, needle in (
            (pin.Response(429, {}, b""), "HTTP 429"),
            (pin.Response(500, {}, b""), "HTTP 500"),
            (pin.Response(401, {}, b""), "HTTP 401"),
            (pin.Response(403, {}, b""), "HTTP 403"),
            (Redirect(f"{REGISTRY}/manifests/elsewhere"), "a redirect"),
            (OSError("connection reset"), "OSError"),
        ):
            with self.subTest(answer=answer):
                (passed, message, _), fetch, _ = run({**unpublished(), TAG_HEAD: [answer]})
                self.assertFalse(passed, message)
                self.assertIn("could not be confirmed unpublished", message)
                self.assertIn("re-run the job", message)
                self.assertIn(needle, message)
                self.assertEqual(requests(fetch), [("GET", HUB), TOKEN, TAG_HEAD])
                self.assertEqual(fetch.sleeps, [])

    def test_a_token_failure_for_an_unpublished_tag_fails_without_a_retry(self):
        for answer in (pin.Response(429, {}, b""), Redirect("https://auth.example/token"), ok(b"{}")):
            with self.subTest(answer=answer):
                (passed, message, _), fetch, _ = run({**unpublished(), TOKEN: [answer]})
                self.assertFalse(passed, message)
                self.assertIn("could not be confirmed unpublished", message)
                self.assertEqual(requests(fetch), [("GET", HUB), TOKEN])

    def test_a_redirected_tag_lookup_that_ends_in_404_fails(self):
        moved = "https://hub.docker.com/v2/moved"
        routes = {**unpublished(), ("GET", HUB): [Redirect(moved)], ("GET", moved): missing()}
        (passed, message, _), fetch, git = run(routes)
        self.assertFalse(passed, message)
        self.assertNotIn("not published yet", message)
        self.assertIn("HTTP 302 (a redirect", message)
        self.assertIn("re-run the job", message)
        # Not followed, not retried, and nothing read after it.
        self.assertEqual(requests(fetch), [("GET", HUB)])
        self.assertFalse(fetch.calls[0][3])
        self.assertEqual(fetch.sleeps, [])
        self.assertEqual(git.calls, [])

    def test_a_pinned_digest_on_an_unpublished_tag_fails(self):
        digest = "sha256:" + "e" * 64
        (passed, message, where), fetch, git = run({("GET", HUB): missing()}, digest=digest)
        self.assertFalse(passed, message)
        self.assertIn("is not published", message)
        self.assertIn(digest, message)
        self.assertEqual(where, pin.DOCKERFILE)
        self.assertEqual(requests(fetch), [("GET", HUB)])
        self.assertEqual(git.calls, [])

    # Docker Hub's tag lookup: the one request that is retried.

    def test_the_tag_lookup_retries_429_5xx_and_network_errors(self):
        for first in (
            pin.Response(429, {}, b""),
            pin.Response(500, {}, b""),
            pin.Response(503, {}, b""),
            OSError("connection reset"),
            urllib.error.URLError("dns"),
            TimeoutError("timed out"),
            http.client.RemoteDisconnected("closed"),
            http.client.IncompleteRead(b""),
        ):
            with self.subTest(first=first):
                routes = {**unpublished(), ("GET", HUB): [first, first, missing()]}
                (passed, message, _), fetch, _ = run(routes)
                self.assertTrue(passed, message)
                self.assertEqual(requests(fetch), [("GET", HUB)] * 3 + [TOKEN, TAG_HEAD])
                self.assertEqual(fetch.sleeps, list(pin.HUB_RETRY_DELAYS))

    def test_a_retried_lookup_that_finds_the_tag_goes_on_to_the_registry(self):
        routes = published({"amd64": R, "arm64": R})
        routes[("GET", HUB)] = [pin.Response(503, {}, b""), routes[("GET", HUB)]]
        (passed, message, _), fetch, _ = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)
        self.assertEqual(fetch.sleeps, [pin.HUB_RETRY_DELAYS[0]])

    def test_the_tag_lookup_gives_up_after_two_retries(self):
        for answer in (pin.Response(503, {}, b""), pin.Response(429, {}, b""), OSError("dns")):
            with self.subTest(answer=answer):
                (passed, message, where), fetch, git = run({("GET", HUB): [answer] * 3})
                self.assertFalse(passed, message)
                self.assertIn("failed 3 times", message)
                self.assertIn("re-run the job", message)
                self.assertIsNone(where)
                self.assertEqual(requests(fetch), [("GET", HUB)] * 3)
                self.assertEqual(fetch.sleeps, list(pin.HUB_RETRY_DELAYS))
                self.assertEqual(git.calls, [])

    def test_a_200_or_404_from_the_tag_lookup_is_never_retried(self):
        (passed, _, _), fetch, _ = run({**unpublished(), ("GET", HUB): [missing()]})
        self.assertTrue(passed)
        self.assertEqual(fetch.sleeps, [])
        routes = published({"amd64": R, "arm64": R})
        routes[("GET", HUB)] = [routes[("GET", HUB)]]
        (passed, message, _), fetch, _ = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)
        self.assertEqual(fetch.sleeps, [])

    def test_other_tag_lookup_answers_fail_at_once(self):
        for status in (301, 302, 307, 308, 400, 401, 403, 410):
            with self.subTest(status=status):
                (passed, message, _), fetch, _ = run({("GET", HUB): [pin.Response(status, {}, b"")]})
                self.assertFalse(passed, message)
                self.assertIn(f"HTTP {status}", message)
                self.assertIn("re-run the job", message)
                self.assertEqual(fetch.sleeps, [])

    def test_nothing_but_the_tag_lookup_is_retried(self):
        base = published({"amd64": R, "arm64": R})
        for key in (TOKEN, TAG_HEAD, ("GET", index_url(base)), ("GET", manifest_urls(base)[0])):
            for answer in (pin.Response(429, {}, b""), pin.Response(503, {}, b""), OSError("reset")):
                with self.subTest(request=key, answer=answer):
                    routes = published({"amd64": R, "arm64": R})
                    routes[key] = [answer]
                    fetch = self.assertUnreadable(routes, digest=index_digest(base))
                    self.assertEqual(requests(fetch).count(key), 1)
                    self.assertEqual(fetch.sleeps, [])

    # Published first.

    def test_a_published_first_tag_pinned_by_its_index_passes(self):
        routes = published({"amd64": R, "arm64": R})
        (passed, message, _), fetch, git = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)
        self.assertIn(f"whose revision label is {R} ({pin.REVISION_LABEL})", message)
        self.assertIn("linux/amd64, linux/arm64", message)
        self.assertIn(f"pinned by its index digest {index_digest(routes)}", message)
        self.assertIn("advisory until a maintainer verifies the base-image-publish.yml run", message)
        # The tag is resolved once, with a HEAD; everything after is by digest.
        registry = [call for call in fetch.calls if call[1].startswith(REGISTRY)]
        self.assertEqual(registry[0][:2], TAG_HEAD)
        self.assertEqual(registry[0][2]["Accept"], pin.TAG_ACCEPT)
        self.assertEqual(len(registry), 1 + 1 + 2 + 2)
        for method, url, headers, redirects in registry[1:]:
            self.assertEqual(method, "GET")
            self.assertRegex(url, r"/(manifests|blobs)/sha256:[0-9a-f]{64}$")
            if url == index_url(routes):
                self.assertEqual(headers["Accept"], pin.TAG_ACCEPT)
            elif "/manifests/" in url:
                self.assertEqual(headers["Accept"], ", ".join(pin.MANIFEST_TYPES))
            # Only a blob GET may follow a redirect.
            self.assertEqual(redirects, "/blobs/" in url, url)
        # Anonymous: the only credential is the pull token auth.docker.io gave.
        for _, url, headers, _ in fetch.calls:
            if url.startswith(REGISTRY):
                self.assertEqual(headers.get("Authorization"), BEARER)
            else:
                self.assertNotIn("Authorization", headers)
        self.assertIn(["merge-base", "--is-ancestor", R, HEAD], git.calls)

    def test_a_published_tag_pinned_without_a_digest_fails_and_names_the_digest(self):
        routes = published({"amd64": R, "arm64": R})
        (passed, message, where), _, git = run(routes, digest="")
        self.assertFalse(passed, message)
        self.assertIn("pins it without a digest", message)
        self.assertIn(f"ARG CODE_EXECUTOR_BASE={pin.REPOSITORY}:{TAG}@{index_digest(routes)}", message)
        self.assertNotIn("re-run the job", message)
        self.assertNotIn("was not published first", message)
        self.assertEqual(where, pin.DOCKERFILE)
        # The digest is asked for only once everything else holds.
        self.assertIn(["merge-base", "--is-ancestor", R, HEAD], git.calls)

    def test_a_published_tag_without_a_digest_that_fails_a_condition_says_which(self):
        self.assertPublishedFails(
            published({"amd64": R, "arm64": OTHER}), "disagree", digest=""
        )

    def test_a_docker_v2_manifest_list_passes(self):
        routes = published({"amd64": R, "arm64": R}, docker=True)
        self.assertEqual(index_document(routes)["mediaType"], DOCKER_LIST)
        self.assertEqual(
            {e["mediaType"] for e in index_document(routes)["manifests"]}, {DOCKER_MANIFEST}
        )
        (passed, message, _), _, _ = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)
        self.assertIn("linux/amd64, linux/arm64", message)

    def test_a_docker_manifest_list_of_oci_manifests_fails(self):
        routes = published({"amd64": R, "arm64": R}, DOCKER_LIST, attestation=False)
        self.assertEqual(index_document(routes)["mediaType"], DOCKER_LIST)
        self.assertEqual({e["mediaType"] for e in index_document(routes)["manifests"]}, {OCI_MANIFEST})
        self.assertPublishedFails(
            routes, f"is listed as {OCI_MANIFEST!r}", f"is {DOCKER_LIST!r}", f"lists only {DOCKER_MANIFEST!r}"
        )

    def test_an_oci_index_of_docker_v2_manifests_fails(self):
        routes = published({"amd64": R, "arm64": R}, OCI_INDEX, docker=True)
        self.assertEqual(index_document(routes)["mediaType"], OCI_INDEX)
        self.assertEqual({e["mediaType"] for e in index_document(routes)["manifests"]}, {DOCKER_MANIFEST})
        self.assertPublishedFails(
            routes, f"is listed as {DOCKER_MANIFEST!r}", f"is {OCI_INDEX!r}", f"lists only {OCI_MANIFEST!r}"
        )

    def test_the_attestation_entry_is_skipped_before_the_family_check(self):
        # buildx lists its attestation manifest as an OCI manifest; in a Docker
        # manifest list of Docker v2 manifests it is still skipped, not fetched.
        routes = published({"amd64": R, "arm64": R}, docker=True, attestation=True)
        self.assertEqual(
            [e["mediaType"] for e in index_document(routes)["manifests"]],
            [DOCKER_MANIFEST, DOCKER_MANIFEST, OCI_MANIFEST],
        )
        (passed, message, _), _, _ = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)

    def test_the_real_v1_1_1_index_shape_passes(self):
        # The published futureagi/code-executor-base:v1.1.1 index as the
        # registry serves it: an OCI image index of exactly two OCI image
        # manifests, linux/amd64 and linux/arm64 with no variant, and no
        # attestation entry.
        routes = published({"amd64": R, "arm64": R}, attestation=False)
        index = index_document(routes)
        self.assertEqual(index["mediaType"], OCI_INDEX)
        self.assertEqual(len(index["manifests"]), 2)
        self.assertEqual([e["mediaType"] for e in index["manifests"]], [OCI_MANIFEST, OCI_MANIFEST])
        self.assertEqual(
            [e["platform"] for e in index["manifests"]],
            [{"architecture": "amd64", "os": "linux"}, {"architecture": "arm64", "os": "linux"}],
        )
        (passed, message, _), fetch, git = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)
        self.assertIn(f"published (linux/amd64, linux/arm64) as an index whose revision label is {R}", message)
        self.assertIn(f"pinned by its index digest {index_digest(routes)}", message)
        self.assertEqual(len(manifest_urls(routes)), 2)
        for url in manifest_urls(routes) + blob_urls(routes):
            self.assertIn(("GET", url), requests(fetch))
        self.assertIn(["merge-base", "--is-ancestor", R, HEAD], git.calls)
        for path in pin.RECIPE:
            self.assertIn(["ls-tree", "--full-tree", R, "--", path], git.calls)
            self.assertIn(["ls-tree", "--full-tree", HEAD, "--", path], git.calls)

    def blob_through_http_fetch(self, cdn_body=None):
        """A verdict whose first config blob GET goes through http_fetch's
        real urllib opener (https_served): the registry answers 307 to a CDN
        URL, which serves the config (or cdn_body). Every other request is
        the fake registry's. Returns (result, [(url, headers sent)])."""
        routes = published({"amd64": R, "arm64": R})
        blob = blob_urls(routes)[0]
        config = routes.pop(("GET", blob)).body
        cdn = "https://production.cloudflare.docker.com/registry-v2/blob"
        answers = {
            blob: (307, {"Location": cdn}, b""),
            cdn: (200, {"Content-Type": "application/octet-stream"}, config if cdn_body is None else cdn_body),
        }
        registry = FakeRegistry(routes)
        seen = []

        def fetch(method, url, headers, redirects=False):
            if url != blob:
                return registry(method, url, headers, redirects)
            with https_served(answers, seen):
                return pin.http_fetch(method, url, headers, redirects)

        result = pin.verdict(TAG, HEAD, fetch, FakeGit(), index_digest(routes), None, sleep=registry.sleep)
        self.assertEqual([url for url, _ in seen], [blob, cdn])
        return result, seen

    def test_a_blob_redirect_to_the_cdn_is_followed_without_the_token(self):
        (passed, message, _), seen = self.blob_through_http_fetch()
        self.assertTrue(passed, message)
        (_, to_registry), (_, to_cdn) = seen
        # The registry got the pull token; the request the redirect produced
        # did not (it would, were Authorization an ordinary header).
        self.assertEqual(to_registry.get("authorization"), BEARER)
        self.assertNotIn("authorization", to_cdn)
        self.assertEqual(to_cdn.get("user-agent"), pin.USER_AGENT)

    def test_a_redirected_blob_is_still_checked_against_its_digest(self):
        (passed, message, where), _ = self.blob_through_http_fetch(cdn_body=b'{"config": {}}')
        self.assertFalse(passed, message)
        self.assertIn("returned content with digest", message)
        self.assertEqual(where, pin.DOCKERFILE)

    def test_a_redirect_on_the_token_or_a_manifest_fails(self):
        base = published({"amd64": R, "arm64": R})
        for key in (TOKEN, TAG_HEAD, ("GET", index_url(base)), ("GET", manifest_urls(base)[0])):
            with self.subTest(request=key):
                routes = published({"amd64": R, "arm64": R})
                target = "https://elsewhere.example/answer"
                routes[("GET", target)] = routes[key]
                routes[key] = Redirect(target)
                fetch = self.assertUnreadable(routes, "a redirect", digest=index_digest(base))
                self.assertNotIn(target, [url for _, url, *_ in fetch.calls])

    def test_a_revision_that_is_not_an_ancestor_fails(self):
        self.assertPublishedFails(
            published({"amd64": R, "arm64": R}), "is not an ancestor", git=FakeGit(ancestor=1)
        )

    def test_a_changed_recipe_file_fails(self):
        for path in pin.RECIPE:
            for sha, what in ((HEAD, "the head"), (MERGE, "the checkout")):
                with self.subTest(path=path, at=what):
                    git = FakeGit(entries={(sha, path): entry("9" * 40)})
                    self.assertPublishedFails(
                        published({"amd64": R, "arm64": R}),
                        f"{path} differs",
                        f"{what} {sha}",
                        git=git,
                        tested=MERGE,
                    )

    def test_a_mode_change_alone_fails(self):
        oid = FakeGit().entries[(R, DOCKERFILE_BASE)][2]
        git = FakeGit(entries={(HEAD, DOCKERFILE_BASE): entry(oid, mode="100755")})
        self.assertPublishedFails(
            published({"amd64": R, "arm64": R}), f"{DOCKERFILE_BASE} differs", "100644", "100755", git=git
        )

    def test_a_recipe_path_that_is_not_a_regular_file_fails(self):
        oid = "7" * 40
        for mode, kind in (("120000", "blob"), ("040000", "tree"), ("160000", "commit")):
            with self.subTest(mode=mode):
                # Even when it is the same entry everywhere.
                git = FakeGit(entries={(sha, REQUIREMENTS): entry(oid, mode, kind) for sha in (R, HEAD, MERGE)})
                self.assertPublishedFails(
                    published({"amd64": R, "arm64": R}), f"{REQUIREMENTS} at {R} is not a regular file", git=git
                )

    def test_a_recipe_path_missing_at_one_side_fails(self):
        for sha in (R, HEAD, MERGE):
            with self.subTest(sha=sha):
                git = FakeGit(entries={(sha, REQUIREMENTS): None})
                self.assertPublishedFails(
                    published({"amd64": R, "arm64": R}),
                    f"{REQUIREMENTS} is missing at {sha}",
                    git=git,
                    tested=MERGE,
                )

    def test_odd_ls_tree_output_or_a_git_error_fails(self):
        oid = FakeGit().entries[(R, REQUIREMENTS)][2]
        for found, needle in (
            (f"100644 blob {oid}\tfutureagi/code-executor/other.txt", "answered"),
            (f"100644 blob {oid}", "answered"),
            (f"100644 blob {oid}\t{REQUIREMENTS}\n100644 blob {oid}\t{REQUIREMENTS}", "answered"),
            (128, f"cannot list {REQUIREMENTS} at {HEAD} (git exit 128)"),
            # A blob id that is not 40 lower-case hex digits.
            (f"100644 blob {'g' * 40}\t{REQUIREMENTS}", "answered"),
            (f"100644 blob {'A' * 40}\t{REQUIREMENTS}", "answered"),
            (f"100644 blob {oid[:39]}\t{REQUIREMENTS}", "answered"),
            (f"100644 blob {oid}0\t{REQUIREMENTS}", "answered"),
            (f"100644 blob {'a' * 64}\t{REQUIREMENTS}", "answered"),  # a sha256 repository
            (f"100644 blob \t{REQUIREMENTS}", "answered"),
            (f"100644 blob {oid[:20]}-{oid[:19]}\t{REQUIREMENTS}", "answered"),
            (f"10064 blob {oid}\t{REQUIREMENTS}", "answered"),
        ):
            with self.subTest(found=found):
                git = FakeGit(entries={(HEAD, REQUIREMENTS): found})
                self.assertPublishedFails(published({"amd64": R, "arm64": R}), needle, git=git)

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
        for key, answer in (
            (TOKEN, OSError("connection reset")),
            (TOKEN, urllib.error.URLError("dns")),
            (TOKEN, pin.Response(503, {}, b"")),
            (TOKEN, pin.Response(429, {}, b"")),
            (TAG_HEAD, pin.Response(429, {}, b"")),
            (TAG_HEAD, pin.Response(500, {}, b"")),
            (TAG_HEAD, pin.Response(404, {}, b"")),
            (("GET", index_url(base)), pin.Response(502, {}, b"")),
            (("GET", index_url(base)), TimeoutError("timed out")),
        ):
            with self.subTest(request=key, answer=answer):
                self.assertUnreadable({**base, key: answer}, digest=index_digest(base))

    def test_a_rate_limited_tag_resolution_says_re_run(self):
        base = published({"amd64": R, "arm64": R})
        self.assertUnreadable({**base, TAG_HEAD: pin.Response(429, {}, b"")}, "HTTP 429")

    def test_unusable_registry_answers_fail(self):
        base = published({"amd64": R, "arm64": R})
        for key, answer, needle in (
            (TOKEN, ok(b"not json"), "is not JSON"),
            (TOKEN, ok(b"{}"), "without a token"),
            (TOKEN, ok(b"[]"), "is not a JSON object"),
            (TOKEN, ok(b" " * (pin.MAX_BODY + 1)), "answered more than"),
            (TAG_HEAD, ok(), "resolved to no sha256 digest"),  # no digest header
        ):
            with self.subTest(request=key, needle=needle):
                self.assertPublishedFails({**base, key: answer}, needle, digest=index_digest(base))

    def test_index_without_manifests_fails(self):
        for manifests in ([], {}, None):
            with self.subTest(manifests=manifests):
                routes = reindex(published({"amd64": R}), lambda i: i.update(manifests=manifests))
                self.assertPublishedFails(routes, "lists no manifests")

    def test_an_entry_without_a_platform_fails(self):
        routes = reindex(published({"amd64": R}), lambda i: i["manifests"][0].pop("platform"))
        self.assertPublishedFails(routes, "has an entry without a platform")

    def test_only_the_unknown_unknown_attestation_entry_is_skipped(self):
        for platform, needle in (
            ({"os": "windows", "architecture": "amd64"}, "neither linux nor an attestation"),
            ({"os": "Linux", "architecture": "amd64"}, "neither linux nor an attestation"),
            ({"os": "", "architecture": "amd64"}, "neither linux nor an attestation"),
            ({"architecture": "amd64"}, "neither linux nor an attestation"),
            ({"architecture": "unknown"}, "neither linux nor an attestation"),
            ({"os": "unknown", "architecture": "amd64"}, "neither linux nor an attestation"),
            ({"os": "unknown"}, "neither linux nor an attestation"),
            ({}, "neither linux nor an attestation"),
            ({"os": "linux"}, "a linux entry without a usable architecture"),
            ({"os": "linux", "architecture": ""}, "a linux entry without a usable architecture"),
            ({"os": "linux", "architecture": "arm", "variant": 7}, "a linux entry without a usable architecture"),
        ):
            with self.subTest(platform=platform):
                added = {"mediaType": OCI_MANIFEST, "digest": "sha256:" + "9" * 64, "size": 1, "platform": platform}
                routes = reindex(published({"amd64": R}), lambda i: i["manifests"].append(added))
                self.assertPublishedFails(routes, needle)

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

    def test_a_manifest_of_another_type_than_its_descriptor_fails(self):
        for docker, body_type, listed in ((False, DOCKER_MANIFEST, OCI_MANIFEST), (True, OCI_MANIFEST, DOCKER_MANIFEST)):
            with self.subTest(listed=listed):
                routes = published(
                    {"amd64": R}, docker=docker, manifest_change=lambda m: m.update(mediaType=body_type)
                )
                self.assertPublishedFails(routes, f"is {body_type!r}, but index", f"lists it as {listed!r}")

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

    # The token, the platform variant and the media type fallbacks.

    def test_a_token_under_access_token_is_used_when_token_is_absent(self):
        for document in ({"access_token": "anonymous-pull"}, {"token": "", "access_token": "anonymous-pull"}):
            with self.subTest(document=document):
                routes = published({"amd64": R, "arm64": R})
                routes[TOKEN] = ok(encoded(document))
                (passed, message, _), fetch, _ = run(routes, digest=index_digest(routes))
                self.assertTrue(passed, message)
                registry = [call for call in fetch.calls if call[1].startswith(REGISTRY)]
                self.assertEqual(len(registry), 1 + 1 + 2 + 2)
                for _, _, headers, _ in registry:
                    self.assertEqual(headers.get("Authorization"), BEARER)
        routes = {**unpublished(), TOKEN: ok(encoded({"access_token": "anonymous-pull"}))}
        (passed, message, _), fetch, _ = run(routes)
        self.assertTrue(passed, message)
        self.assertEqual(fetch.calls[2][2]["Authorization"], BEARER)

    def test_a_token_answer_without_a_usable_token_fails(self):
        base = published({"amd64": R, "arm64": R})
        for document in (
            {"access_token": ""},
            {"token": None, "access_token": None},
            {"access_token": 7},
            {"token": ["anonymous-pull"]},
        ):
            with self.subTest(document=document):
                self.assertPublishedFails(
                    {**base, TOKEN: ok(encoded(document))}, "without a token", digest=index_digest(base)
                )

    def test_arm64_without_a_variant_an_empty_one_or_v8_is_linux_arm64(self):
        for variant in (None, "", "v8"):
            with self.subTest(variant=variant):
                routes = reindex(
                    published({"amd64": R, "arm64": R}),
                    lambda i: i["manifests"][1]["platform"].update(variant=variant),
                )
                self.assertIn("variant", index_document(routes)["manifests"][1]["platform"])
                (passed, message, _), _, _ = run(routes, digest=index_digest(routes))
                self.assertTrue(passed, message)
                self.assertIn("(linux/amd64, linux/arm64)", message)

    def test_any_other_variant_fails(self):
        for position, variant, needle in (
            (1, "V8", "has the linux platform 'linux/arm64/V8'"),
            (1, "v8 ", "has the linux platform 'linux/arm64/v8 '"),
            (0, "v8", "has the linux platform 'linux/amd64/v8'"),
            (1, ["v8"], "a linux entry without a usable architecture"),
            (1, {"name": "v8"}, "a linux entry without a usable architecture"),
            (1, 8, "a linux entry without a usable architecture"),
        ):
            with self.subTest(position=position, variant=variant):
                routes = reindex(
                    published({"amd64": R, "arm64": R}),
                    lambda i: i["manifests"][position]["platform"].update(variant=variant),
                )
                self.assertPublishedFails(routes, needle)

    def test_a_media_type_falls_back_to_the_content_type_without_its_parameters(self):
        for header in (OCI_INDEX, f"{OCI_INDEX}; charset=utf-8", f" {OCI_INDEX} ;q=1"):
            with self.subTest(index_content_type=header):
                routes = reindex(published({"amd64": R, "arm64": R}), lambda i: i.pop("mediaType"))
                url = index_url(routes)
                routes[("GET", url)] = ok(routes[("GET", url)].body, {"content-type": header})
                self.assertNotIn("mediaType", index_document(routes))
                (passed, message, _), _, _ = run(routes, digest=index_digest(routes))
                self.assertTrue(passed, message)
        for header in (OCI_MANIFEST, f"{OCI_MANIFEST}; charset=utf-8"):
            with self.subTest(manifest_content_type=header):
                routes = published({"amd64": R, "arm64": R}, manifest_change=lambda m: m.pop("mediaType"))
                for url in manifest_urls(routes):
                    body = routes[("GET", url)].body
                    self.assertNotIn("mediaType", json.loads(body))
                    routes[("GET", url)] = ok(body, {"content-type": header})
                (passed, message, _), _, _ = run(routes, digest=index_digest(routes))
                self.assertTrue(passed, message)

    def test_a_declared_media_type_wins_over_the_content_type(self):
        # The document is checked against its digest; the header is not.
        routes = published({"amd64": R, "arm64": R})
        url = index_url(routes)
        routes[("GET", url)] = ok(routes[("GET", url)].body, {"content-type": "application/json"})
        for manifest in manifest_urls(routes):
            routes[("GET", manifest)] = ok(routes[("GET", manifest)].body, {"content-type": "text/plain"})
        (passed, message, _), _, _ = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)

    def test_no_media_type_and_no_usable_content_type_fails(self):
        for headers in ({}, {"content-type": ""}, {"content-type": "application/json; charset=utf-8"}):
            with self.subTest(index_headers=headers):
                routes = reindex(published({"amd64": R, "arm64": R}), lambda i: i.pop("mediaType"))
                url = index_url(routes)
                routes[("GET", url)] = ok(routes[("GET", url)].body, headers)
                self.assertPublishedFails(routes, "is not a multi-arch index (media type")
            with self.subTest(manifest_headers=headers):
                routes = published({"amd64": R, "arm64": R}, manifest_change=lambda m: m.pop("mediaType"))
                for manifest in manifest_urls(routes):
                    routes[("GET", manifest)] = ok(routes[("GET", manifest)].body, headers)
                self.assertPublishedFails(routes, "('linux/amd64') is not an image manifest")

    # A digest in the pin: a build uses it and ignores the tag.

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

    # On pull_request the checkout is the test merge commit (tested).

    def test_a_merge_commit_with_the_same_recipe_passes(self):
        routes = published({"amd64": R, "arm64": R})
        (passed, message, _), _, git = run(routes, digest=index_digest(routes), tested=MERGE)
        self.assertTrue(passed, message)
        self.assertIn(f"the checkout {MERGE}", message)
        for sha in (R, HEAD, MERGE):
            for path in pin.RECIPE:
                self.assertIn(["ls-tree", "--full-tree", sha, "--", path], git.calls)
        # Ancestry is required of the head; the merge commit has it as a parent.
        self.assertIn(["merge-base", "--is-ancestor", R, HEAD], git.calls)

    def test_a_merge_commit_missing_from_the_clone_fails(self):
        self.assertPublishedFails(
            published({"amd64": R, "arm64": R}),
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

    # Content that does not hash to the digest it was fetched by.

    def test_a_config_that_does_not_match_its_digest_fails(self):
        routes = published({"amd64": R})
        for url in blob_urls(routes):
            routes[("GET", url)] = ok(routes[("GET", url)].body.replace(R.encode(), b"e" * 40))
        self.assertPublishedFails(routes, "returned content with digest")

    def test_an_index_that_does_not_match_its_digest_fails(self):
        for docker in (False, True):
            with self.subTest(docker=docker):
                routes = published({"amd64": R, "arm64": R}, docker=docker)
                old = routes[("GET", index_url(routes))]
                routes[("GET", index_url(routes))] = ok(old.body + b" ", old.headers)
                self.assertPublishedFails(routes, f"manifests/{index_digest(routes)} returned content with digest")

    def test_a_platform_manifest_that_does_not_match_its_digest_fails(self):
        for docker in (False, True):
            with self.subTest(docker=docker):
                routes = published({"amd64": R}, docker=docker)
                (url,) = manifest_urls(routes)
                old = routes[("GET", url)]
                routes[("GET", url)] = ok(old.body + b" ", old.headers)
                self.assertPublishedFails(routes, "returned content with digest")

    def test_a_single_manifest_tag_is_not_a_multi_arch_index(self):
        for docker in (False, True):
            with self.subTest(docker=docker):
                routes = published({"amd64": R}, docker=docker)
                (url,) = manifest_urls(routes)
                routes[TAG_HEAD] = ok(headers={"docker-content-digest": url.rsplit("/", 1)[1]})
                self.assertPublishedFails(routes, "is not a multi-arch index but a single image manifest")

    def test_an_index_without_linux_platforms_fails(self):
        self.assertPublishedFails(published({}), "no linux platform")

    # Exactly linux/amd64 and linux/arm64.

    def test_a_single_arch_index_fails(self):
        for arch in ("amd64", "arm64"):
            for docker in (False, True):
                for digest in (None, ""):
                    with self.subTest(arch=arch, docker=docker, digest=digest):
                        routes = published({arch: R}, docker=docker)
                        options = {} if digest is None else {"digest": digest}
                        self.assertPublishedFails(
                            routes, f"has only linux/{arch};", "exactly linux/amd64 and linux/arm64", **options
                        )

    def test_arm64_with_variant_v8_is_linux_arm64(self):
        routes = reindex(
            published({"amd64": R, "arm64": R}),
            lambda i: i["manifests"][1]["platform"].update(variant="v8"),
        )
        self.assertEqual(index_document(routes)["manifests"][1]["platform"]["architecture"], "arm64")
        (passed, message, _), _, _ = run(routes, digest=index_digest(routes))
        self.assertTrue(passed, message)
        self.assertIn("(linux/amd64, linux/arm64)", message)

    def test_any_other_linux_platform_fails(self):
        for change, name in (
            (lambda i: i["manifests"][1]["platform"].update(variant="v7"), "linux/arm64/v7"),
            (lambda i: i["manifests"][0]["platform"].update(variant="v2"), "linux/amd64/v2"),
            (lambda i: i["manifests"][0]["platform"].update(architecture="386"), "linux/386"),
        ):
            with self.subTest(platform=name):
                routes = reindex(published({"amd64": R, "arm64": R}), change)
                self.assertPublishedFails(
                    routes, f"has the linux platform {name!r}", "exactly linux/amd64 and linux/arm64"
                )
        with self.subTest(platform="linux/s390x"):
            routes = published({"amd64": R, "arm64": R, "s390x": R})
            self.assertPublishedFails(routes, "has the linux platform 'linux/s390x'")

    def test_arm64_and_arm64_v8_in_one_index_are_listed_twice(self):
        def add_v8(index):
            copy = json.loads(json.dumps(index["manifests"][1]))
            copy["platform"]["variant"] = "v8"
            index["manifests"].append(copy)

        routes = reindex(published({"amd64": R, "arm64": R}), add_v8)
        self.assertPublishedFails(routes, "lists 'linux/arm64' twice")

    def test_git_errors_fail(self):
        both = {"amd64": R, "arm64": R}
        self.assertPublishedFails(published(both), "is not a commit in this clone", git=FakeGit(broken=True))
        self.assertPublishedFails(published(both), "--is-ancestor", git=FakeGit(ancestor=128))

    def test_a_revision_missing_from_the_clone_fails(self):
        self.assertPublishedFails(
            published({"amd64": R, "arm64": R}),
            f"the revision {R} (the image's {pin.REVISION_LABEL} label) is not a commit",
            git=FakeGit(commits=(HEAD,)),
        )

    def test_a_head_missing_from_the_clone_fails(self):
        self.assertPublishedFails(
            published({"amd64": R, "arm64": R}), f"the head {HEAD} is not a commit", git=FakeGit(commits=(R,))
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

    def test_an_unexpected_call_is_not_swallowed(self):
        # The check catches Exception to fail closed; the fakes' sentinel
        # must still reach the test runner.
        routes = published({"amd64": R})
        del routes[TOKEN]
        with self.assertRaises(UnexpectedCall):
            run(routes, digest=pinned(routes))

        def git(args):
            raise UnexpectedCall(f"unexpected git {args}")

        with self.assertRaises(UnexpectedCall):
            run(published({"amd64": R, "arm64": R}), git=git)


# ---------------------------------------------------------------------------
# The build recipe: every context file Dockerfile.base copies is in RECIPE
# ---------------------------------------------------------------------------


# Printable ASCII, and the tab: everything else is refused outside a comment.
DOCKERFILE_CHARS = frozenset(map(chr, range(0x20, 0x7F))) | {"\t"}
# What BuildKit could read as a parser directive (key=value in a comment
# before the first instruction, leading whitespace and any case allowed).
DIRECTIVE_RE = re.compile(r"[ \t]*#\s*(\w+)\s*=.*")
# The one directive allowed: a syntax frontend pinned by digest.
PINNED_SYNTAX_RE = re.compile(
    r"[ \t]*#[ \t]*(?i:syntax)[ \t]*=[ \t]*docker/dockerfile:[0-9A-Za-z][0-9A-Za-z._-]*@sha256:[0-9a-f]{64}[ \t]*"
)
ESCAPE_DIRECTIVE_RE = re.compile(r"[ \t]*#\s*(?i:escape)\s*=.*")
# Every Dockerfile instruction keyword; any other first word is refused.
DOCKERFILE_INSTRUCTIONS = frozenset(
    "FROM RUN CMD LABEL MAINTAINER EXPOSE ENV ADD COPY ENTRYPOINT VOLUME USER WORKDIR"
    " ARG ONBUILD STOPSIGNAL HEALTHCHECK SHELL".split()
)


def instructions(text):
    """[(line number, instruction text)] of a Dockerfile, continuations
    joined. Fails closed (AssertionError naming the line) where BuildKit
    would read the file differently from this simple reading: a character
    outside printable ASCII and the tab (an optional trailing \\r aside;
    printable text in a comment line after the first instruction aside), a
    parser directive other than a digest-pinned syntax, an escape directive
    anywhere, a blank, whitespace-only or comment line inside a continued
    instruction (BuildKit joins across it), or a file that ends inside one.
    Lines are split on \\n only, as BuildKit splits them, and a continued
    line is joined to the next with no separator, as BuildKit joins them."""
    found, current, start, begun = [], None, None, False
    for number, raw in enumerate(text.split("\n"), start=1):
        line = raw[:-1] if raw.endswith("\r") else raw
        comment = line.lstrip(" \t").startswith("#")
        for char in line:
            if char in DOCKERFILE_CHARS:
                continue
            if comment and current is None and begun and ord(char) > 0x7F and char.isprintable():
                continue  # prose in a comment (Dockerfile.base has a U+203A in one)
            raise AssertionError(f"line {number}: the character {char!r} is outside printable ASCII: {line!r}")
        if ESCAPE_DIRECTIVE_RE.fullmatch(line):
            raise AssertionError(f"line {number}: an escape directive (this parser assumes the backslash): {line!r}")
        blank = not line.strip(" \t")
        if current is not None:
            if blank or comment:
                raise AssertionError(
                    f"line {number}: a blank or comment line inside the instruction continued from line"
                    f" {start}; BuildKit joins across it: {line!r}"
                )
        elif blank:
            continue
        elif comment:
            if not begun and DIRECTIVE_RE.fullmatch(line) and not PINNED_SYNTAX_RE.fullmatch(line):
                raise AssertionError(
                    f"line {number}: a parser directive other than a digest-pinned"
                    f" '# syntax=docker/dockerfile:<version>@sha256:<64 hex>': {line!r}"
                )
            continue
        else:
            begun, current, start = True, "", number
        body = line.rstrip(" \t")
        if body.endswith("\\\\"):
            raise AssertionError(
                f"line {number}: a line ending in two backslashes, which this parser will not"
                f" guess is or is not continued: {line!r}"
            )
        if body.endswith("\\"):
            # As BuildKit joins: drop the escape (and the blanks after it) and
            # add no separator, so RUN --mo\ / unt=... is RUN --mount=...
            current += body[:-1]
            continue
        found.append((start, current + line))
        current = None
    if current is not None:
        raise AssertionError(f"line {start}: the file ends inside a continued instruction")
    return found


def copy_sources(text):
    """The context sources of every COPY/ADD without --from= in a Dockerfile.
    Raises AssertionError (naming the line) on anything it cannot list as
    single files (a glob, a variable, a URL, a heredoc, "--from x"), on any
    RUN --mount (a bind mount, the default type, reads the build context
    without a COPY), on a RUN/COPY/ADD flag with a quote or a backslash in it
    (BuildKit unquotes flags, so --mo"unt"=... is --mount=...), on a --from=
    that is not a stage declared earlier by FROM ... AS <name> (an image, a
    stage index, an empty value), on a first word that is not a Dockerfile
    instruction (a //syntax= line, a JSON document), and on whatever
    instructions() refuses."""
    stages = set()
    sources = []
    for number, line in instructions(text):
        where = f"line {number}: {line.strip()!r}"
        words = line.split()
        keyword = words[0].upper()
        if keyword not in DOCKERFILE_INSTRUCTIONS:
            # BuildKit's frontend detection also reads //syntax= lines and a
            # JSON {"syntax": ...} document; anything that is not an
            # instruction is refused rather than skipped.
            raise AssertionError(f"{where}: unknown instruction {words[0]!r}")
        if keyword == "ONBUILD":
            raise AssertionError(f"{where}: an ONBUILD instruction (it runs in another build's context)")
        if keyword == "FROM":
            if len(words) >= 4 and words[-2].upper() == "AS":
                stages.add(words[-1].lower())  # Docker lower-cases stage names
            continue
        if keyword not in ("RUN", "COPY", "ADD"):
            continue
        if "<<" in line:
            # A heredoc's body lines would be read here as instructions (a
            # FROM ... AS inside one declares a stage BuildKit never sees).
            raise AssertionError(f"{where}: a heredoc (<<) in {keyword}")
        if "--" in words[1:]:
            # COPY -- --from=a server.py /d/: after a bare --, what looks
            # like a flag is a source.
            raise AssertionError(f"{where}: a bare -- in {keyword}")
        args = words[1:]
        flags = []
        while args and args[0].startswith("--"):
            flags.append(args.pop(0))  # a RUN stops at its command: its --options are not RUN flags
        for flag in flags:
            if re.search(r"['\"\\]", flag):
                raise AssertionError(f"{where}: the flag {flag!r} has a quote or a backslash")
        names = [flag.split("=", 1)[0].lower() for flag in flags]
        if keyword == "RUN":
            if "--mount" in names:
                raise AssertionError(f"{where}: a RUN --mount can read the build context")
            continue
        froms = [flag for flag, name in zip(flags, names) if name == "--from"]
        if froms:
            if len(froms) > 1 or "=" not in froms[0]:
                raise AssertionError(f"{where}: cannot read the stage")
            stage = froms[0].split("=", 1)[1]
            if not stage:
                raise AssertionError(f"{where}: an empty --from=")
            if stage.lower() not in stages:
                raise AssertionError(
                    f"{where}: --from={stage} is not a stage declared earlier by FROM ... AS <name>"
                    f" (declared: {sorted(stages)})"
                )
            continue
        rest = " ".join(args)
        if rest.startswith("["):
            try:
                items = json.loads(rest)
            except ValueError:
                raise AssertionError(f"{where}: not a JSON list") from None
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise AssertionError(f"{where}: not a JSON list of strings")
        else:
            items = args
        if len(items) < 2 or any(item.startswith("<<") for item in items):
            raise AssertionError(f"{where}: cannot list the sources")
        for source in items[:-1]:
            if re.search(r"[*?\[\]$]", source) or "://" in source or source.endswith("/") or source in (".", ""):
                raise AssertionError(f"{where}: {source!r} is not a single file")
            if ".." in source.split("/"):
                raise AssertionError(f"{where}: {source!r} has a .. component")
            sources.append(source)
    return sources


def dockerfile_base_text():
    """Dockerfile.base as BuildKit reads it: bytes, so no newline is
    translated (Path.read_text would turn a lone \\r into \\n)."""
    return (ROOT / DOCKERFILE_BASE).read_bytes().decode("utf-8")


def context_path(source):
    path = posixpath.normpath(posixpath.join(pin.BUILD_CONTEXT, source.lstrip("/")))
    if not path.startswith(pin.BUILD_CONTEXT + "/"):
        raise AssertionError(f"{source!r} is outside the build context")
    return path


def missing_from_recipe(text):
    return sorted({context_path(s) for s in copy_sources(text)} - set(pin.RECIPE))


class Recipe(unittest.TestCase):
    def test_the_recipe_is_what_the_publish_build_reads(self):
        for path in (DOCKERFILE_BASE, REQUIREMENTS):
            self.assertIn(path, pin.RECIPE)
        self.assertEqual(len(set(pin.RECIPE)), len(pin.RECIPE))
        for path in pin.RECIPE:
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).is_file(), path)
                self.assertFalse((ROOT / path).is_symlink(), path)

    def test_the_recipe_is_exactly_what_triggers_the_check(self):
        # A recipe file outside ci_scope.PIN_INPUTS could change without the
        # check running, and the next Dockerfile.base change or promotion
        # would then fail on a pin that was valid when it merged.
        scope_spec = importlib.util.spec_from_file_location(
            "ci_scope_for_pin_check", ROOT / ".github" / "scripts" / "ci_scope.py"
        )
        scope = importlib.util.module_from_spec(scope_spec)
        scope_spec.loader.exec_module(scope)
        self.assertEqual(
            {path.encode() for path in pin.RECIPE}, set(scope.PIN_INPUTS)
        )
        self.assertNotIn(".github/workflows/base-image-publish.yml", pin.RECIPE)

    def test_every_context_file_dockerfile_base_copies_is_in_the_recipe(self):
        text = dockerfile_base_text()
        sources = copy_sources(text)
        self.assertIn("requirements.sandbox.txt", sources)  # the parser sees today's COPY
        self.assertEqual(missing_from_recipe(text), [])

    def test_todays_dockerfile_base_parses_to_exactly_requirements_sandbox_txt(self):
        # Every fail-closed rule below holds for the committed file: no
        # directive, no blank or comment line inside a continuation, only
        # printable ASCII outside comments, plain flags, and both
        # COPY --from= name a stage declared above them.
        text = dockerfile_base_text()
        self.assertEqual(copy_sources(text), ["requirements.sandbox.txt"])
        self.assertEqual({context_path(s) for s in copy_sources(text)}, {REQUIREMENTS})

    def test_base_image_publish_builds_from_that_dockerfile_and_context(self):
        text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn(
            "            code-executor-base)\n"
            f"              dockerfile={DOCKERFILE_BASE}\n"
            f"              context={pin.BUILD_CONTEXT}\n",
            text,
        )
        self.assertEqual(DOCKERFILE_BASE, f"{pin.BUILD_CONTEXT}/Dockerfile.base")

    def test_the_parser_lists_context_sources_only(self):
        text = (
            "FROM x AS a\n"
            "# COPY commented.txt /x\n"
            "COPY --from=a /out/bin /usr/local/bin/bin\n"
            "COPY one.txt two.txt /dest/\n"
            'ADD --chown=1:1 ["three.txt", "/dest/three.txt"]\n'
            "copy four.txt \\\n"
            "    /dest/\n"
            "COPY --link ./sub/five.txt /dest/\n"
            "RUN echo COPY not.txt /x\n"
            "RUN apt-get install -y --no-install-recommends curl\n"
            "RUN docker run --mount=type=bind,source=/a,target=/b img\n"  # the command's flag, not RUN's
        )
        self.assertEqual(copy_sources(text), ["one.txt", "two.txt", "three.txt", "four.txt", "./sub/five.txt"])
        self.assertEqual(
            missing_from_recipe(text),
            [f"{pin.BUILD_CONTEXT}/{name}" for name in ("four.txt", "one.txt", "sub/five.txt", "three.txt", "two.txt")],
        )

    def test_refuses_heredocs_bare_dashes_onbuild_and_dotdot(self):
        for text, line, needle in (
            # A RUN heredoc whose body declares a stage that a later COPY uses:
            # BuildKit pulls the image evil:latest; a line reader sees a stage.
            ("FROM x\nRUN cat <<ENV\nFROM y AS evil\nENV\nCOPY --from=evil /a /b\n", 2, "heredoc"),
            ("FROM x AS a\nCOPY --from=a <<ENV /b\nFROM y AS evil\nENV\n", 2, "heredoc"),
            ("FROM x\nCOPY <<-EOF /dest/x\nhi\nEOF\n", 2, "heredoc"),
            ("FROM x AS a\nCOPY -- --from=a server.py /d/\n", 2, "bare --"),
            ("FROM x\nRUN -- ls /\n", 2, "bare --"),
            ("FROM x\nONBUILD COPY server.py /srv/\n", 2, "ONBUILD"),
            ("FROM x\nCOPY ./sub/../server.py /srv/\n", 2, ".. component"),
            ("FROM x\nCOPY a.txt ../b.txt /dest/\n", 2, ".. component"),
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, line, needle)

    def test_a_new_copy_in_dockerfile_base_would_fail(self):
        text = dockerfile_base_text() + "\nCOPY server.py /srv/server.py\n"
        self.assertEqual(missing_from_recipe(text), [f"{pin.BUILD_CONTEXT}/server.py"])

    def test_the_parser_refuses_what_it_cannot_list(self):
        for text in (
            "COPY *.txt /dest/\n",
            "COPY config/ /dest/\n",
            "COPY . /dest/\n",
            "COPY $FILE /dest/\n",
            "ADD https://example.com/x.tar /dest/\n",
            "COPY <<EOF /dest/x\nhello\nEOF\n",
            "COPY --from stage /a /b\n",
            "COPY onlyone\n",
            "# escape=`\nCOPY a.txt /b\n",
            "COPY ../outside.txt /dest/\n",
            "RUN --mount=type=bind,source=server.py,target=/srv/server.py python /srv/server.py\n",
            "RUN --mount=source=server.py,target=/srv/server.py python /srv/server.py\n",
            "run --network=none \\\n    --mount=target=/ctx ls /ctx\n",
            "RUN --mount type=bind,target=/ctx ls /ctx\n",
        ):
            with self.subTest(text=text), self.assertRaises(AssertionError):
                missing_from_recipe(text)

    def assertRefusedAt(self, text, line, needle):
        """copy_sources refuses text, naming the line and saying why."""
        with self.assertRaises(AssertionError) as raised:
            copy_sources(text)
        message = str(raised.exception)
        self.assertTrue(message.startswith(f"line {line}:"), message)
        self.assertIn(needle, message)

    # Fail closed where BuildKit would read the file differently.

    def test_a_refuses_a_blank_or_comment_line_inside_a_continuation(self):
        # BuildKit skips these lines and joins across them, so a line-by-line
        # reading would end the instruction early: COPY a server.py \ / blank /
        # /dest/ copies server.py, and RUN \ / blank / --mount=... mounts.
        needle = "inside the instruction continued from line 2"
        for text in (
            "FROM x\nCOPY a server.py \\\n\n/dest/\n",
            "FROM x\nCOPY a server.py \\\n \t \n/dest/\n",
            "FROM x\nCOPY a server.py \\\n# a comment\n/dest/\n",
            "FROM x\ncopy four.txt \\\n    # a comment inside the instruction\n    /dest/\n",
            "FROM x\nRUN \\\n\n--mount=type=bind,target=/ctx ls /ctx\n",
            "FROM x\nRUN \\\n  # a comment\n  --mount=target=/ctx ls /ctx\n",
            "FROM x\nRUN echo \\\n\r\n  done\n",
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, 3, needle)
        with self.subTest(text="the file ends inside a continuation"):
            self.assertRefusedAt("FROM x\nCOPY a server.py \\", 2, "ends inside a continued instruction")

    def test_b_refuses_characters_outside_printable_ascii(self):
        needle = "is outside printable ASCII"
        for text, line in (
            ("FROM x\nCOPY a.txt /dest/\rCOPY server.py /srv/\n", 2),  # splitlines() would split here
            ("FROM x\nCOPY a.txt\x0bserver.py /dest/\n", 2),
            ("FROM x\nCOPY a.txt\x0cserver.py /dest/\n", 2),
            ("FROM x\nCOPY a.txt\x1cserver.py /dest/\n", 2),  # str.split() whitespace, not Go's
            ("FROM x\nCOPY a.txt\x85server.py /dest/\n", 2),
            ("FROM x\nCOPY a.txt server.py /dest/\n", 2),
            ("FROM x\nCOPY a.txt\xa0server.py /dest/\n", 2),
            ("FROM x\nCOPY a.txt\x00 /dest/\n", 2),
            ("FROM x\nRUN echo café\n", 2),
            ("FROM x\nCOPY a.txt /dest/\r\r\n", 2),  # one trailing \r only
            ("﻿FROM x\n", 1),  # a byte-order mark
            ("# café\nFROM x\n", 1),  # a comment before the first instruction
            ("FROM x\nCOPY a.txt \\\n# ›\n/dest/\n", 3),  # a comment inside a continuation
            # The one exception (U+203A, as in Dockerfile.base's comment) only
            # holds in a comment after the first instruction, outside a
            # continuation:
            ("FROM x\nCOPY a›b.txt /dest/\n", 2),  # in an instruction line
            ("FROM x\nRUN echo \\\n# TESTING.md › Image\n  ok\n", 3),  # in a comment inside a continuation
            ("# TESTING.md › Image\nFROM x\n", 1),  # before the first instruction
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, line, needle)
        # Allowed: one trailing \r per line, and printable prose in a comment
        # after the first instruction (Dockerfile.base has a U+203A in one).
        self.assertEqual(copy_sources("FROM x\r\nCOPY a.txt /dest/\r\n"), ["a.txt"])
        self.assertEqual(copy_sources("FROM x\n# TESTING.md › Image\nCOPY a.txt /dest/\n"), ["a.txt"])

    def test_c_refuses_parser_directives_but_a_digest_pinned_syntax(self):
        pinned = "sha256:" + "0123456789abcdef" * 4
        for text, line in (
            ("# escape=`\nFROM x\n", 1),
            ("#ESCAPE = \\\nFROM x\n", 1),
            ("  # escape=`\nFROM x\n", 1),
            ("FROM x\n# escape=`\nRUN true\n", 2),  # never allowed, wherever it is
            ("# syntax=docker/dockerfile:1\nFROM x\n", 1),  # not pinned by digest
            (f"# syntax=docker/dockerfile:1@{pinned.upper()}\nFROM x\n", 1),
            (f"# syntax=example.com/frontend:1@{pinned}\nFROM x\n", 1),
            (f"# syntax=docker.io/docker/dockerfile:1@{pinned}\nFROM x\n", 1),
            (f"# syntax=docker/dockerfile:1@{pinned} extra\nFROM x\n", 1),
            ("# check=skip=all\nFROM x\n", 1),
            ("# prose first\n\n# Key = value\nFROM x\n", 3),
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, line, "directive")
        for text in (
            f"# syntax=docker/dockerfile:1.7@{pinned}\nFROM x\nCOPY a.txt /b\n",
            f"#SYNTAX = docker/dockerfile:1.7-labs@{pinned}\nFROM x\nCOPY a.txt /b\n",
            "FROM x\n# key=value after the first instruction is a comment\nCOPY a.txt /b\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(copy_sources(text), ["a.txt"])

    def test_d_refuses_a_quote_or_backslash_in_a_flag(self):
        # BuildKit unquotes flag words: --mo"unt"=... is --mount=..., and
        # "--mount=type=bind, target=/ctx" is one flag.
        for text in (
            'FROM x\nRUN --mo"unt"=type=bind,target=/ctx ls /ctx\n',
            "FROM x\nRUN --mount='type=bind,target=/ctx' ls /ctx\n",
            'FROM x\nRUN --mount="type=bind, target=/ctx" ls /ctx\n',
            'FROM x\nRUN --network="none" true\n',
            "FROM x\nRUN --mo\\unt=target=/ctx ls /ctx\n",
            'FROM x AS a\nCOPY --from="a" /out /x\n',
            "FROM x\nCOPY --chown='1:1' a.txt /b\n",
            'FROM x\nADD --checksum="sha256:00" a.txt /b\n',
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, 2, "has a quote or a backslash")

    def test_e_accepts_only_a_from_of_a_stage_declared_earlier(self):
        for text, needle in (
            ("FROM x\nCOPY --from=nsjail /out /x\n", "is not a stage declared earlier"),
            ("FROM x AS a\nCOPY --from= /out /x\n", "an empty --from="),
            ("FROM x AS a\nCOPY --from=0 /out /x\n", "is not a stage declared earlier"),  # a stage index
            ("FROM x AS a\nCOPY --from=alpine:3 /etc/x /x\n", "is not a stage declared earlier"),
            ("FROM x AS a\nCOPY --from=ab /out /x\n", "is not a stage declared earlier"),
            ("FROM x AS a\nCOPY --from=${STAGE} /out /x\n", "is not a stage declared earlier"),
            ("FROM x AS a\nCOPY --from=a --from=a /out /x\n", "cannot read the stage"),
            ("FROM y\nCOPY --from=a /out /x\nFROM x AS a\n", "is not a stage declared earlier"),
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, 2, needle)
        # Case-insensitive, as Docker lower-cases stage names.
        text = "FROM x AS Build\nFROM y\nCOPY --from=build /out /x\nCOPY --from=BUILD /o /y\nCOPY c.txt /z\n"
        self.assertEqual(copy_sources(text), ["c.txt"])

    def test_a_continued_line_joins_with_no_separator(self):
        # BuildKit drops the escape (and blanks after it) and joins the next
        # line directly, so a flag split across a continuation is one flag.
        for text in (
            "FROM x\nRUN --mo\\\nunt=type=bind,target=/ctx ls /ctx\n",
            "FROM x\nRUN -\\\n-mount=target=/ctx ls\n",
            "FROM x\nRUN --\\\nmount=target=/ctx ls\n",
            "FROM x\nRUN --mo\\ \t\nunt=target=/ctx ls\n",
            "FROM x\nRUN --network=none --mo\\\nun\\\nt=target=/ctx ls\n",
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, 2, "a RUN --mount can read the build context")
        # A source name split the same way is one name, not two.
        self.assertEqual(copy_sources("FROM x\nCOPY a.txt server\\\n.py /dest/\n"), ["a.txt", "server.py"])
        # Blanks before the escape are kept, so today's style still splits words.
        self.assertEqual(copy_sources("FROM x\nCOPY a.txt \\\n    b.txt /dest/\n"), ["a.txt", "b.txt"])

    def test_refuses_a_line_ending_in_two_backslashes(self):
        # Whether BuildKit continues such a line is not this parser's guess to
        # make: RUN echo \\ followed by a COPY line could hide that COPY.
        for text in (
            "FROM x\nRUN echo \\\\\nCOPY server.py /srv/\n",
            "FROM x\nRUN echo \\\\   \nCOPY server.py /srv/\n",
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, 2, "two backslashes")

    def test_refuses_a_first_word_that_is_not_an_instruction(self):
        # BuildKit's frontend detection also reads a //syntax= line or a JSON
        # {"syntax": ...} document, which could pick an unpinned frontend.
        for text, line in (
            ("//syntax=docker/dockerfile:1\nFROM x\n", 1),
            ("// syntax = example/frontend\nFROM x\nCOPY a.txt /b\n", 1),
            ('{"syntax": "docker/dockerfile:1"}\n', 1),
            ('{\n  "syntax": "example/frontend"\n}\n', 1),
            ("FROM x\nCOPYY server.py /srv/\n", 2),
        ):
            with self.subTest(text=text):
                self.assertRefusedAt(text, line, "unknown instruction")


# ---------------------------------------------------------------------------
# http_fetch
# ---------------------------------------------------------------------------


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


class RedirectThen404(http.server.BaseHTTPRequestHandler):
    """/tag redirects to /gone, which answers 404."""

    seen = []

    def do_GET(self):
        type(self).seen.append((self.command, self.path))
        if self.path == "/tag":
            self.send_response(302)
            self.send_header("Location", "/gone")
        else:
            self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = do_GET

    def log_message(self, *args):
        pass


class HttpFetch(unittest.TestCase):
    """http_fetch against a stub opener, and once against a local server."""

    def fetch(self, answer, method="GET", headers=None, **options):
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
            response = pin.http_fetch(method, "https://registry-1.docker.io/v2/x", headers or {}, **options)
        return response, opened, handlers

    def test_no_redirect_is_followed_unless_asked(self):
        answer = FakeHttpResponse(200, b"{}", {"Content-Type": "application/json"})
        response, opened, handlers = self.fetch(
            answer, headers={"Authorization": "Bearer t", "Accept": "a"}
        )
        (request, timeout), = opened
        self.assertEqual(handlers, [pin._NoRedirect])
        self.assertTrue(issubclass(pin._NoRedirect, urllib.request.HTTPRedirectHandler))
        self.assertEqual(timeout, pin.TIMEOUT)
        self.assertEqual(request.unredirected_hdrs.get("Authorization"), "Bearer t")
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(request.headers.get("Accept"), "a")
        self.assertEqual((response.status, response.body), (200, b"{}"))
        self.assertEqual(response.headers, {"content-type": "application/json"})
        self.assertTrue(answer.closed)

    def test_a_blob_fetch_follows_https_redirects_only(self):
        _, _, handlers = self.fetch(FakeHttpResponse(200, b"{}"), redirects=True)
        self.assertEqual(handlers, [pin._HttpsOnlyRedirect])

    def test_the_no_redirect_handler_declines_every_redirect(self):
        request = urllib.request.Request("https://hub.docker.com/v2/x", method="GET")
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                self.assertIsNone(
                    pin._NoRedirect().redirect_request(request, None, code, "Moved", {}, "https://hub.docker.com/y")
                )

    def test_a_real_redirect_then_404_comes_back_as_the_redirect(self):
        RedirectThen404.seen = []
        server = http.server.HTTPServer(("127.0.0.1", 0), RedirectThen404)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/tag"
            with mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}):
                for method in ("GET", "HEAD"):
                    with self.subTest(method=method):
                        response = pin.http_fetch(method, url, {"Accept": "application/json"})
                        self.assertEqual(response.status, 302)
                        self.assertEqual(response.headers.get("location"), "/gone")
                self.assertEqual(RedirectThen404.seen, [("GET", "/tag"), ("HEAD", "/tag")])
                # A blob fetch refuses to follow it off https.
                with self.assertRaises(urllib.error.URLError):
                    pin.http_fetch("GET", url, {}, redirects=True)
        finally:
            server.shutdown()
            server.server_close()

    def test_a_followed_redirect_goes_without_the_token(self):
        # The real opener, https answered in-process: the request the 307
        # produces is checked as sent. It would carry the token were
        # Authorization an ordinary header (urllib copies those).
        blob = "https://registry-1.docker.io/v2/x/blobs/sha256:" + "0" * 64
        cdn = "https://cdn.example/blob"
        answers = {blob: (307, {"Location": cdn}, b""), cdn: (200, {}, b"body")}
        seen = []
        with https_served(answers, seen):
            response = pin.http_fetch("GET", blob, {"Authorization": "Bearer t", "Accept": "a"}, redirects=True)
        self.assertEqual((response.status, response.body), (200, b"body"))
        self.assertEqual([url for url, _ in seen], [blob, cdn])
        self.assertEqual(seen[0][1].get("authorization"), "Bearer t")
        self.assertNotIn("authorization", seen[1][1])
        self.assertEqual(seen[1][1].get("accept"), "a")
        # Without redirects=True the 307 is the answer and nothing follows it.
        seen.clear()
        with https_served(answers, seen):
            response = pin.http_fetch("GET", blob, {"Authorization": "Bearer t"})
        self.assertEqual(response.status, 307)
        self.assertEqual(response.headers.get("location"), cdn)
        self.assertEqual([url for url, _ in seen], [blob])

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


# ---------------------------------------------------------------------------
# run_git: once against a fake runner, once against a temporary repository
# ---------------------------------------------------------------------------


class RunGit(unittest.TestCase):
    def test_run_git_runs_git_without_replace_objects_and_strips_stdout(self):
        seen = []

        def fake_run(argv, **options):
            seen.append((argv, options))
            return subprocess.CompletedProcess(argv, 3, stdout="  0123\tpath \n\n", stderr=None)

        with mock.patch.object(pin.subprocess, "run", fake_run):
            self.assertEqual(pin.run_git(["ls-tree", "--full-tree", R]), (3, "0123\tpath"))
        self.assertEqual(
            seen,
            [
                (
                    ["git", "--no-replace-objects", "ls-tree", "--full-tree", R],
                    {"stdout": subprocess.PIPE, "text": True, "check": False},
                )
            ],
        )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        # Setup commands ignore the runner's own Git configuration.
        self.env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "pin check test",
            "GIT_AUTHOR_EMAIL": "pin-check@example.invalid",
            "GIT_COMMITTER_NAME": "pin check test",
            "GIT_COMMITTER_EMAIL": "pin-check@example.invalid",
        }

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True, check=True
        ).stdout.strip()

    def commit(self, files, message):
        for path, text in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.git("add", "--", *files)
        self.git("-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
        return self.git("rev-parse", "--verify", "HEAD")

    def enter_repo(self):
        old = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, old)

    def test_check_source_against_a_real_repository(self):
        self.git("init", "-q")
        revision = self.commit({path: f"{path}\n" for path in pin.RECIPE}, "the recipe")
        head = self.commit({"unrelated.txt": "x\n"}, "an unrelated change")
        changed = self.commit({REQUIREMENTS: "changed\n"}, "a recipe change")
        # A replace ref that would make the head look like the changed
        # commit; run_git passes --no-replace-objects, so it is not used.
        self.git("replace", head, changed)
        self.assertIn(
            self.git("rev-parse", f"{changed}^{{tree}}"),
            self.git("cat-file", "-p", head),
        )
        self.enter_repo()

        self.assertEqual(pin.run_git(["rev-parse", "--verify", "HEAD"]), (0, changed))
        mode, blob = pin.tree_entry(pin.run_git, revision, REQUIREMENTS)
        self.assertEqual(mode, "100644")
        self.assertRegex(blob, r"\A[0-9a-f]{40}\Z")
        self.assertEqual(pin.tree_entry(pin.run_git, head, REQUIREMENTS), (mode, blob))

        pin.check_source(revision, head, pin.run_git)  # no CheckFailed
        pin.check_source(revision, head, pin.run_git, tested=head)
        with self.assertRaisesRegex(pin.CheckFailed, f"{re.escape(REQUIREMENTS)} differs"):
            pin.check_source(revision, changed, pin.run_git)
        with self.assertRaisesRegex(pin.CheckFailed, f"{re.escape(REQUIREMENTS)} differs"):
            pin.check_source(revision, head, pin.run_git, tested=changed)
        with self.assertRaisesRegex(pin.CheckFailed, "is not an ancestor"):
            pin.check_source(changed, head, pin.run_git)
        with self.assertRaisesRegex(pin.CheckFailed, "is not a commit in this clone"):
            pin.check_source("0" * 40, head, pin.run_git)
        with self.assertRaisesRegex(pin.CheckFailed, f"{re.escape(REQUIREMENTS + '.missing')} is missing at"):
            pin.tree_entry(pin.run_git, revision, REQUIREMENTS + ".missing")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


class Main(unittest.TestCase):
    def main(self, routes, git=None, digest="", tested=HEAD, summary=None):
        """(exit code, stdout). GITHUB_STEP_SUMMARY is the summary path given,
        or unset (so a run in CI never writes to its own job summary)."""
        out = io.StringIO()
        argv = ["--tag", TAG, "--digest", digest, "--head", HEAD, "--tested", tested]
        fetch = FakeRegistry(routes)
        with mock.patch.dict(os.environ):
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            if summary is not None:
                os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
            with redirect_stdout(out):
                code = pin.main(argv, fetch, git or FakeGit(), fetch.sleep)
        return code, out.getvalue()

    def summary_file(self, text="earlier step\n"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "step-summary.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_publish_first_pass_prints_the_advisory_as_a_warning(self):
        routes = published({"amd64": R, "arm64": R})
        digest = index_digest(routes)
        code, out = self.main(routes, digest=digest)
        self.assertEqual(code, 0, out)
        lines = out.split("\n")
        self.assertEqual(len(lines), 3, out)  # the verdict, the warning, ""
        self.assertFalse(lines[0].startswith("::"), out)
        self.assertTrue(lines[1].startswith(f"::warning file={pin.DOCKERFILE}::"), out)
        self.assertIn(f"CODE_EXECUTOR_BASE {TAG}@{digest}", lines[1])
        self.assertIn("advisory until a maintainer verifies the base-image-publish.yml run", lines[1])
        self.assertNotIn("::error", out)
        # An unpublished pass is not advisory: no warning.
        code, out = self.main(unpublished())
        self.assertEqual(code, 0, out)
        self.assertNotIn("::warning", out)
        self.assertEqual(out.count("\n"), 1, out)

    def test_the_advisory_warning_is_escaped(self):
        with mock.patch.object(pin, "ADVISORY", "100%\n::error::injected\r"):
            routes = published({"amd64": R, "arm64": R})
            code, out = self.main(routes, digest=index_digest(routes))
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("\n"), 2, out)
        warning = out.split("\n")[1]
        self.assertIn("100%25%0A::error::injected%0D.", warning)
        self.assertNotIn("\n::error", out)

    def test_a_publish_first_pass_appends_the_advisory_to_the_step_summary(self):
        routes = published({"amd64": R, "arm64": R})
        digest = index_digest(routes)
        path = self.summary_file()
        code, out = self.main(routes, digest=digest, summary=path)
        self.assertEqual(code, 0, out)
        written = path.read_text(encoding="utf-8")
        self.assertTrue(written.startswith("earlier step\n"), written)  # appended, not replaced
        added = written[len("earlier step\n"):]
        self.assertEqual(added.count("\n"), 1, added)
        self.assertTrue(added.endswith("\n"), added)
        self.assertIn(f"CODE_EXECUTOR_BASE {TAG}@{digest}", added)
        self.assertIn("advisory until a maintainer verifies the base-image-publish.yml run", added)
        # Neither an unpublished pass nor a failure writes to it.
        for name, routes, given in (
            ("unpublished", unpublished(), ""),
            ("failure", published({"amd64": R, "arm64": OTHER}), None),
        ):
            with self.subTest(result=name):
                path = self.summary_file()
                code, _ = self.main(routes, digest=index_digest(routes) if given is None else given, summary=path)
                self.assertEqual(path.read_text(encoding="utf-8"), "earlier step\n")
        # Unset: no summary, no error.
        routes = published({"amd64": R, "arm64": R})
        code, out = self.main(routes, digest=index_digest(routes))
        self.assertEqual(code, 0, out)

    def test_a_lone_percent_is_escaped(self):
        # % is the only character here escape() changes: without its %25 the
        # output would keep a bare %.
        self.assertEqual(pin.escape("100%"), "100%25")
        self.assertEqual(pin.escape("%0A"), "%250A")  # not read back as a newline
        for result, expected in (
            ((True, "100%", None), "100%25\n"),
            ((False, "100%", None), "::error::100%25\n"),
        ):
            with self.subTest(result=result), mock.patch.object(pin, "verdict", return_value=result):
                out = io.StringIO()
                with redirect_stdout(out):
                    pin.main(["--tag", TAG, "--digest", "", "--head", HEAD, "--tested", HEAD])
                self.assertEqual(out.getvalue(), expected)

    def test_a_pass_exits_zero(self):
        routes = published({"amd64": R, "arm64": R})
        code, out = self.main(routes, digest=index_digest(routes))
        self.assertEqual(code, 0, out)
        self.assertNotIn("::error", out)

    def test_digest_and_tested_reach_the_verdict(self):
        routes = published({"amd64": R, "arm64": R})
        code, out = self.main(routes, digest=index_digest(routes), tested=MERGE)
        self.assertEqual(code, 0, out)
        self.assertIn(index_digest(routes), out)
        self.assertIn(f"the checkout {MERGE}", out)
        git = FakeGit(entries={(MERGE, REQUIREMENTS): entry("9" * 40)})
        code, out = self.main(routes, git=git, digest=index_digest(routes), tested=MERGE)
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
        routes = published({"amd64": R, "arm64": OTHER})
        code, out = self.main(routes, digest=index_digest(routes))
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("::error file=futureagi/code-executor/Dockerfile::"), out)
        self.assertEqual(out.count("\n"), 1)

    def test_registry_text_cannot_start_a_workflow_command(self):
        routes = published({"amd64": "x\n::warning::injected", "arm64": R})
        code, out = self.main(routes, digest=index_digest(routes))
        self.assertEqual(code, 1)
        self.assertEqual(out.count("\n"), 1)
        self.assertNotIn("\n::warning", out)
        self.assertEqual(pin.escape("a%b\r\nc"), "a%25b%0D%0Ac")

    def test_a_percent_in_registry_text_is_escaped(self):
        # The label's only character escape() changes is %, so this fails if
        # % is not escaped (shown() quotes the label, so the %25 must sit
        # right before the closing quote).
        routes = published({"amd64": "injected%", "arm64": R})
        code, out = self.main(routes, digest=index_digest(routes))
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("\n"), 1, out)
        self.assertIn("'injected%25'", out)
        self.assertNotIn("'injected%'", out)

    def test_a_raw_newline_in_a_failure_is_escaped(self):
        # Exception text reaches the message unquoted (str, not repr): without
        # escape() on main()'s error path this prints a second line that
        # starts with ::warning::, a workflow command of its own.
        text = "x\n::warning::injected 100%"
        published_routes = published({"amd64": R, "arm64": R})
        published_routes[("GET", manifest_urls(published_routes)[0])] = RuntimeError(text)
        for name, routes, digest in (
            # Docker Hub's tag lookup: "(last: OSError: x\n::warning::...)".
            ("tag lookup", {("GET", HUB): [OSError(text)] * 3}, ""),
            # verdict's fail-closed except Exception: "(RuntimeError: x\n...)".
            ("registry read", published_routes, index_digest(published_routes)),
        ):
            with self.subTest(failure=name):
                code, out = self.main(routes, digest=digest)
                self.assertEqual(code, 1, out)
                lines = out.splitlines()
                self.assertEqual(len(lines), 1, out)
                self.assertEqual(out.count("\n"), 1, out)
                self.assertTrue(lines[0].startswith("::error::"), out)
                self.assertEqual([line for line in lines if line.startswith("::")], lines[:1])
                self.assertFalse(any(line.startswith("::warning::") for line in lines), out)
                self.assertNotIn("\r", out)
                self.assertIn("%0A", out)
                self.assertIn("%25", out)
                self.assertIn("x%0A::warning::injected 100%25", out)

    def test_every_printed_message_is_escaped(self):
        for result, expected in (
            ((True, "a\r\n::warning::b%", None), "a%0D%0A::warning::b%25\n"),
            ((False, "a\n::warning::b%", None), "::error::a%0A::warning::b%25\n"),
            ((False, "a\n::warning::b%", pin.DOCKERFILE), f"::error file={pin.DOCKERFILE}::a%0A::warning::b%25\n"),
        ):
            with self.subTest(result=result), mock.patch.object(pin, "verdict", return_value=result):
                out = io.StringIO()
                with redirect_stdout(out):
                    pin.main(["--tag", TAG, "--digest", "", "--head", HEAD, "--tested", HEAD])
                self.assertEqual(out.getvalue(), expected)


# ---------------------------------------------------------------------------
# scripts/code-executor-base-pin.sh --digest (the --digest the check gets).
# deploy/tests/test_image_standards.py has the same cases, but it runs in
# Images CI, which is not a required check; this file runs in
# policy-self-test, which "Backend Tests Pass" requires.
# ---------------------------------------------------------------------------


class PinScript(unittest.TestCase):
    def pin(self, arg_line, *flags):
        with tempfile.TemporaryDirectory() as tmp:
            dockerfile = Path(tmp) / "Dockerfile"
            dockerfile.write_text(
                "# ARG CODE_EXECUTOR_BASE=futureagi/code-executor-base:v0.0.1\n"
                f"{arg_line}\nFROM ${{CODE_EXECUTOR_BASE}}\n",
                encoding="utf-8",
            )
            return subprocess.run(
                ["bash", str(PIN_SCRIPT), *flags, str(dockerfile)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_digest_prints_the_pinned_digest_or_an_empty_line(self):
        digest = "sha256:" + "0123456789abcdef" * 4
        for ref, printed in (
            ("futureagi/code-executor-base:v1.2.3", ""),
            (f"futureagi/code-executor-base:v1.2.3@{digest}", digest),
            (f"futureagi/code-executor-base:v1.2.3-rc.1@{digest}", digest),
        ):
            with self.subTest(ref=ref):
                proc = self.pin(f"ARG CODE_EXECUTOR_BASE={ref}", "--digest")
                self.assertEqual((proc.returncode, proc.stdout), (0, f"{printed}\n"), proc.stderr)

    def test_the_version_ignores_the_digest(self):
        digest = "sha256:" + "a" * 64
        for ref, version in (
            (f"futureagi/code-executor-base:v1.2.3@{digest}", "v1.2.3"),
            (f"futureagi/code-executor-base:v1.2.3-rc.1@{digest}", "v1.2.3-rc.1"),
        ):
            with self.subTest(ref=ref):
                proc = self.pin(f"ARG CODE_EXECUTOR_BASE={ref}")
                self.assertEqual((proc.returncode, proc.stdout), (0, f"{version}\n"), proc.stderr)

    def test_a_malformed_pin_fails_with_digest_too(self):
        for ref in (
            "futureagi/code-executor-base:latest",
            "futureagi/code-executor-base:v1.2.3@sha256:" + "a" * 63,
            "futureagi/code-executor-base:v1.2.3@sha256:" + "a" * 65,
            "futureagi/code-executor-base:v1.2.3@" + "a" * 64,
            "futureagi/code-executor-base@sha256:" + "a" * 64,
        ):
            with self.subTest(ref=ref):
                proc = self.pin(f"ARG CODE_EXECUTOR_BASE={ref}", "--digest")
                self.assertEqual((proc.returncode, proc.stdout), (1, ""))
                self.assertIn("::error file=", proc.stderr)

    def test_the_committed_pin_parses(self):
        dockerfile = (ROOT / pin.DOCKERFILE).read_text(encoding="utf-8")
        for flags, pattern in (((), r"v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.]+)?\n"), (("--digest",), r"(sha256:[0-9a-f]{64})?\n")):
            with self.subTest(flags=flags):
                proc = subprocess.run(
                    ["bash", str(PIN_SCRIPT), *flags], cwd=ROOT, capture_output=True, text=True, check=False
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertRegex(proc.stdout, rf"\A{pattern}\Z")
                self.assertIn(proc.stdout.strip(), dockerfile)


# ---------------------------------------------------------------------------
# backend-ci.yml and the gate rule
# ---------------------------------------------------------------------------


def job_block(text, job):
    """The lines of one job under `jobs:`, up to the next job key."""
    match = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", text, re.M | re.S)
    if match is None:
        raise AssertionError(f"no job {job} in {WORKFLOW}")
    return match.group(1)


GATE_RULE = (
    "a publish-first pass is advisory until a maintainer verifies the base-image-publish run that"
    " produced the digest (run id, workflow path, checkout sha == R, output digest == pin)"
)


def one_line(text):
    """Text with comment markers and line breaks folded to single spaces."""
    return " ".join(re.sub(r"(?m)^\s*#", " ", text).split())


class Workflow(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_the_pin_job_runs_the_check_on_the_head_with_full_history(self):
        job = job_block(self.text, "code-executor-base-pin")
        # A required check name (through "Backend Tests Pass"); keep it.
        self.assertIn("    name: code-executor base pin is new\n", job)
        # dev's header adds queue-pool, !cancelled() and a pool-dependent
        # runner and persist-credentials; either header is accepted.
        self.assertIn("needs.changes.outputs.executor_base == 'true'", job)
        self.assertIn("          fetch-depth: 0\n", job)
        self.assertRegex(
            job,
            r"\n          persist-credentials: (false|\$\{\{ needs\.queue-pool\.outputs\.pool != 'blacksmith' \}\})\n",
        )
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

    def test_the_gate_rule_is_in_the_job_comment_and_testing_md(self):
        job = job_block(self.text, "code-executor-base-pin")
        self.assertIn(GATE_RULE.lower(), one_line(job).lower())
        testing = TESTING.read_text(encoding="utf-8")
        self.assertIn("\n### Code-executor base pin\n", testing)
        section = testing.split("\n### Code-executor base pin\n", 1)[1].split("\n### ", 1)[0]
        self.assertIn(GATE_RULE.lower(), one_line(section.replace("`", "")).lower())

    def test_this_file_runs_in_the_scope_policy_job(self):
        job = job_block(self.text, "policy-self-test")
        # Runs on every change: no condition, or only dev's !cancelled() guard.
        for condition in re.findall(r"\n    if: (.*)", job):
            self.assertEqual(condition.strip(), "${{ !cancelled() }}")
        # A full checkout: PinScript and Recipe read scripts/ and futureagi/.
        self.assertNotIn("sparse-checkout", job)
        self.assertIn("run: python3 -I .github/scripts/test_code_executor_base_pin_check.py", job)


if __name__ == "__main__":
    unittest.main(verbosity=2)
