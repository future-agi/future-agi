"""backend-ci.yml "code-executor base pin is new": the verdict on a change to
what goes into futureagi/code-executor-base (Dockerfile.base or
requirements.sandbox.txt).

Base tags are immutable, so such a change must ship under a pin
(ARG CODE_EXECUTOR_BASE in futureagi/code-executor/Dockerfile) that is either

  * not published yet, and pinned without a digest: the next release
    publishes it from the release commit (Docker Hub's tag API answers 404),
    or
  * published first from this change ("publish-first"): the tag's
    multi-arch index, read anonymously from registry-1.docker.io and by
    digest, names one source revision R (the org.opencontainers.image.revision
    label of every linux platform's config), R is a full commit sha and an
    ancestor of the head under test, and both base inputs are blob-equal
    between R and that head and between R and the checkout (on pull_request
    the checkout is GitHub's test merge commit, so the merged tree is checked
    too). A digest in the pin (vX.Y.Z@sha256:...) must be the index digest
    the tag resolves to, since a build uses the digest and ignores the tag.

Anything else fails, closed: a published tag that does not meet every
publish-first condition, any HTTP status other than the expected one, a
network or JSON error, a digest that does not match its content, a missing
label, or a Git error. Nothing is retried. A registry that could not be read
(a non-200 answer or a network error) is reported as such, with "re-run the
job"; a condition that does not hold is reported with how to fix the pin.

Usage (as the workflow runs it, from a checkout with full history):
  python3 -I scripts/code-executor-base-pin-check.py --tag vX.Y.Z \
    --digest "<sha256:... or empty>" --head <sha> --tested <checkout sha>

Standard library only. The core (verdict) takes the HTTP and Git calls as
arguments, so .github/scripts/test_code_executor_base_pin_check.py runs it
against a fake registry and a fake repository.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

REPOSITORY = "futureagi/code-executor-base"
HUB_TAG_URL = "https://hub.docker.com/v2/repositories/" + REPOSITORY + "/tags/{tag}"
TOKEN_URL = (
    "https://auth.docker.io/token?service=registry.docker.io"
    "&scope=repository:" + REPOSITORY + ":pull"
)
REGISTRY_URL = "https://registry-1.docker.io/v2/" + REPOSITORY
DOCKERFILE = "futureagi/code-executor/Dockerfile"
INPUTS = (
    "futureagi/code-executor/Dockerfile.base",
    "futureagi/code-executor/requirements.sandbox.txt",
)
REVISION_LABEL = "org.opencontainers.image.revision"
INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.]+)?")
SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
MAX_BODY = 4 * 1024 * 1024
TIMEOUT = 20
USER_AGENT = "code-executor-base-pin-check"


class Response:
    """An HTTP answer: status code, lower-cased header names, body bytes."""

    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body


class CheckFailed(Exception):
    """A failed condition; the message says which."""


class RegistryUnavailable(CheckFailed):
    """The registry or auth.docker.io answered other than HTTP 200: the
    verdict could not be reached, which a re-run may fix."""


def shown(value):
    """A registry-supplied value as it may appear in a message."""
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def escape(text):
    """Workflow-command escaping, so no supplied text can start a command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def expect_status(response, what):
    if response.status != 200:
        raise RegistryUnavailable(f"{what} answered HTTP {response.status}")
    if len(response.body) > MAX_BODY:
        raise CheckFailed(f"{what} answered more than {MAX_BODY} bytes")


def parse_object(body, what):
    try:
        value = json.loads(body)
    except ValueError as error:
        raise CheckFailed(f"{what} is not JSON ({error})") from None
    if not isinstance(value, dict):
        raise CheckFailed(f"{what} is not a JSON object")
    return value


def media_type(response, document):
    declared = document.get("mediaType")
    if declared is not None:
        return declared
    return response.headers.get("content-type", "").split(";")[0].strip()


def tag_published(tag, fetch):
    """True for HTTP 200 on Docker Hub's tag API, False for 404; else fail."""
    response = fetch("GET", HUB_TAG_URL.format(tag=tag), {"Accept": "application/json"})
    if response.status == 404:
        return False
    if response.status == 200:
        return True
    raise CheckFailed(
        f"Docker Hub's tag API answered HTTP {response.status} for {REPOSITORY}:{tag}; re-run the job"
    )


def by_digest(kind, digest, headers, fetch):
    """GET manifests/<digest> or blobs/<digest>; the body must hash to it."""
    response = fetch("GET", f"{REGISTRY_URL}/{kind}/{digest}", headers)
    expect_status(response, f"the registry ({kind}/{digest})")
    actual = "sha256:" + hashlib.sha256(response.body).hexdigest()
    if actual != digest:
        raise CheckFailed(f"{kind}/{digest} returned content with digest {actual}")
    return response


def published_revision(tag, fetch, pinned_digest=""):
    """The one source revision every linux platform of the tag names. A
    pinned digest must be the index digest the tag resolves to."""
    token_response = fetch("GET", TOKEN_URL, {})
    expect_status(token_response, "auth.docker.io")
    token_document = parse_object(token_response.body, "the auth.docker.io answer")
    token = token_document.get("token") or token_document.get("access_token")
    if not isinstance(token, str) or not token:
        raise CheckFailed("auth.docker.io answered without a token")
    auth = "Bearer " + token

    index_headers = {"Authorization": auth, "Accept": ", ".join(INDEX_TYPES)}
    resolved = fetch("HEAD", f"{REGISTRY_URL}/manifests/{tag}", index_headers)
    expect_status(resolved, f"the registry ({REPOSITORY}:{tag})")
    index_digest = resolved.headers.get("docker-content-digest", "")
    if not DIGEST_RE.fullmatch(index_digest):
        raise CheckFailed(f"{REPOSITORY}:{tag} resolved to no sha256 digest (got {shown(index_digest)})")
    if pinned_digest and pinned_digest != index_digest:
        # A build uses the digest and ignores the tag, so the digest must name
        # the very index checked below (not an older one or one platform's).
        raise CheckFailed(
            f"the pin names {pinned_digest}, but {REPOSITORY}:{tag} resolves to the index {index_digest}"
        )

    index_response = by_digest("manifests", index_digest, index_headers, fetch)
    index = parse_object(index_response.body, f"index {index_digest}")
    if media_type(index_response, index) not in INDEX_TYPES:
        raise CheckFailed(
            f"{REPOSITORY}:{tag} ({index_digest}) is not a multi-arch index"
            f" (media type {shown(media_type(index_response, index))})"
        )
    entries = index.get("manifests")
    if not isinstance(entries, list) or not entries:
        raise CheckFailed(f"index {index_digest} lists no manifests")

    manifest_headers = {"Authorization": auth, "Accept": ", ".join(MANIFEST_TYPES)}
    config_headers = {"Authorization": auth}
    revisions = {}
    for entry in entries:
        platform = entry.get("platform") if isinstance(entry, dict) else None
        if not isinstance(platform, dict):
            raise CheckFailed(f"index {index_digest} has an entry without a platform")
        if platform.get("os") != "linux":
            continue  # e.g. an attestation manifest (unknown/unknown)
        name = "/".join(
            str(part)
            for part in ("linux", platform.get("architecture"), platform.get("variant"))
            if part
        )
        digest = entry.get("digest")
        if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
            raise CheckFailed(f"{shown(name)} has no sha256 manifest digest (got {shown(digest)})")
        if entry.get("mediaType") not in MANIFEST_TYPES:
            raise CheckFailed(f"{shown(name)} is not an image manifest (media type {shown(entry.get('mediaType'))})")

        manifest_response = by_digest("manifests", digest, manifest_headers, fetch)
        manifest = parse_object(manifest_response.body, f"manifest {digest}")
        if media_type(manifest_response, manifest) not in MANIFEST_TYPES:
            raise CheckFailed(f"manifest {digest} ({shown(name)}) is not an image manifest")
        config = manifest.get("config")
        config_digest = config.get("digest") if isinstance(config, dict) else None
        if not isinstance(config_digest, str) or not DIGEST_RE.fullmatch(config_digest):
            raise CheckFailed(f"manifest {digest} ({shown(name)}) has no sha256 config digest")

        blob = by_digest("blobs", config_digest, config_headers, fetch)
        image_config = parse_object(blob.body, f"config {config_digest}")
        inner = image_config.get("config")
        labels = inner.get("Labels") if isinstance(inner, dict) else None
        revision = labels.get(REVISION_LABEL) if isinstance(labels, dict) else None
        if not isinstance(revision, str) or not revision:
            raise CheckFailed(f"{shown(name)} ({digest}) has no {REVISION_LABEL} label")
        if name in revisions:
            raise CheckFailed(f"index {index_digest} lists {shown(name)} twice")
        revisions[name] = revision

    if not revisions:
        raise CheckFailed(f"index {index_digest} has no linux platform")
    if len(set(revisions.values())) != 1:
        listed = ", ".join(f"{shown(n)}={shown(r)}" for n, r in sorted(revisions.items()))
        raise CheckFailed(f"the linux platforms disagree on {REVISION_LABEL}: {listed}")
    revision = next(iter(revisions.values()))
    if not SHA_RE.fullmatch(revision):
        raise CheckFailed(f"{REVISION_LABEL} {shown(revision)} is not a full 40-hex commit sha")
    return revision, sorted(revisions)


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------


def check_source(revision, head, git, tested=None):
    """R is a commit here and an ancestor of the head, and both inputs are
    blob-equal between R and the head and between R and the tested checkout
    (on pull_request the test merge commit; elsewhere the head itself)."""
    tested = head if tested is None else tested
    compared = [(head, "the head")]
    if tested != head:
        compared.append((tested, "the checkout"))
    for sha, what in ((revision, "the published revision"), *compared):
        code, _ = git(["cat-file", "-e", sha + "^{commit}"])
        if code != 0:
            raise CheckFailed(f"{what} {sha} is not a commit in this clone (full history was fetched)")
    code, _ = git(["merge-base", "--is-ancestor", revision, head])
    if code == 1:
        raise CheckFailed(f"the published revision {revision} is not an ancestor of the head {head}")
    if code != 0:
        raise CheckFailed(f"git merge-base --is-ancestor {revision} {head} failed (exit {code})")

    def blob(sha, path):
        code, out = git(["rev-parse", "--verify", "--end-of-options", f"{sha}:{path}"])
        if code != 0 or not SHA_RE.fullmatch(out):
            raise CheckFailed(f"cannot read {path} at {sha} (git exit {code})")
        return out

    for path in INPUTS:
        published = blob(revision, path)
        for sha, what in compared:
            here = blob(sha, path)
            if here != published:
                raise CheckFailed(
                    f"{path} differs between the published revision {revision} ({published})"
                    f" and {what} {sha} ({here})"
                )


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def verdict(tag, head, fetch, git, digest="", tested=None):
    """(passed, message, annotated file or None). Never raises.

    digest is the one the pin names after the tag ("" for none); tested is
    the checked-out commit (None: the head itself)."""
    tested = head if tested is None else tested
    try:
        if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
            raise CheckFailed(f"the pinned tag {shown(tag)} is not vX.Y.Z[-suffix]")
        if not isinstance(digest, str) or (digest and not DIGEST_RE.fullmatch(digest)):
            raise CheckFailed(f"the pinned digest {shown(digest)} is not empty or sha256:<64 hex>")
        if not isinstance(head, str) or not SHA_RE.fullmatch(head):
            raise CheckFailed(f"the head {shown(head)} is not a full 40-hex commit sha")
        if not isinstance(tested, str) or not SHA_RE.fullmatch(tested):
            raise CheckFailed(f"the checkout {shown(tested)} is not a full 40-hex commit sha")
        published = tag_published(tag, fetch)
    except CheckFailed as error:
        return False, str(error), None
    except Exception as error:  # fail closed on anything unexpected
        return False, f"Docker Hub tag lookup failed ({type(error).__name__}: {error}); re-run the job", None
    if not published:
        if digest:
            return (
                False,
                f"CODE_EXECUTOR_BASE pins {tag}@{digest}, but {REPOSITORY}:{tag} is not published,"
                " so no published index can be that digest. Pin the tag without a digest (the next"
                " release publishes it), or publish the tag first from this change and pin its"
                " index digest.",
                DOCKERFILE,
            )
        return True, f"{REPOSITORY}:{tag} is not published yet; the next release publishes it.", None
    try:
        revision, platforms = published_revision(tag, fetch, digest)
        check_source(revision, head, git, tested)
    except RegistryUnavailable as error:
        return False, f"the published {REPOSITORY}:{tag} could not be read ({error}); re-run the job", None
    except CheckFailed as error:
        return (
            False,
            "Dockerfile.base or requirements.sandbox.txt changed, but CODE_EXECUTOR_BASE pins the"
            f" published {tag}, and that tag was not published first from this change ({error})."
            " Bump the pin to a new version, or publish the tag from a commit of this branch whose"
            " Dockerfile.base and requirements.sandbox.txt match the head, and pin no digest or"
            " the digest the tag resolves to.",
            DOCKERFILE,
        )
    except Exception as error:  # network or other transport error: fail closed
        return (
            False,
            f"the published {REPOSITORY}:{tag} could not be read ({type(error).__name__}: {error});"
            " re-run the job",
            None,
        )
    pinned = f", pinned by its index digest {digest}" if digest else ""
    tested_note = f" and the checkout {tested}" if tested != head else ""
    return (
        True,
        f"{REPOSITORY}:{tag} is published from {revision} ({', '.join(platforms)}){pinned}, an"
        f" ancestor of the head {head}; it has the same Dockerfile.base and requirements.sandbox.txt"
        f" as the head{tested_note} (published first).",
        None,
    )


# ---------------------------------------------------------------------------
# Real HTTP and Git
# ---------------------------------------------------------------------------


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.URLError("refusing a redirect away from https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_fetch(method, url, headers):
    """One request, no retry. HTTP error statuses come back as a Response;
    network errors raise. The bearer token is never sent on a redirect
    (blob GETs redirect to a CDN)."""
    request = urllib.request.Request(url, method=method)
    request.add_header("User-Agent", USER_AGENT)
    for name, value in headers.items():
        if name.lower() == "authorization":
            request.add_unredirected_header(name, value)
        else:
            request.add_header(name, value)
    opener = urllib.request.build_opener(_HttpsOnlyRedirect)
    try:
        response = opener.open(request, timeout=TIMEOUT)
        status = response.status
    except urllib.error.HTTPError as error:
        response = error
        status = error.code
    try:
        body = response.read(MAX_BODY + 1) if method != "HEAD" else b""
        found = {name.lower(): value for name, value in response.headers.items()}
    finally:
        response.close()
    if len(body) > MAX_BODY:
        raise CheckFailed(f"{url} answered more than {MAX_BODY} bytes")
    return Response(status, found, body)


def run_git(args):
    """(exit code, stripped stdout); git's stderr goes to the job log."""
    proc = subprocess.run(
        ["git", "--no-replace-objects", *args],
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout.strip()


def main(argv=None, fetch=http_fetch, git=run_git):
    parser = argparse.ArgumentParser(
        description="Pass an unpublished or published-first code-executor base pin."
    )
    parser.add_argument("--tag", required=True, help="the pinned version, from scripts/code-executor-base-pin.sh")
    parser.add_argument(
        "--digest",
        required=True,
        help="the pinned digest (sha256:...), or empty; from scripts/code-executor-base-pin.sh --digest",
    )
    parser.add_argument("--head", required=True, help="the commit under test (full sha)")
    parser.add_argument(
        "--tested",
        required=True,
        help="the checked-out commit (full sha); on pull_request the test merge commit",
    )
    args = parser.parse_args(argv)
    passed, message, where = verdict(args.tag, args.head, fetch, git, args.digest, args.tested)
    if passed:
        print(escape(message))
        return 0
    location = f" file={where}" if where else ""
    print(f"::error{location}::{escape(message)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
