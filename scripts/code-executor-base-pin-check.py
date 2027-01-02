"""backend-ci.yml "code-executor base pin is new": the verdict on a change to
what goes into futureagi/code-executor-base (a file of RECIPE, its build
recipe; .github/scripts/ci_scope.py's PIN_INPUTS decides when the job
runs).

Base tags are immutable, so such a change must ship under a pin
(ARG CODE_EXECUTOR_BASE in futureagi/code-executor/Dockerfile) that is either

  * not published yet, and pinned without a digest: the next release
    publishes it from the release commit. Docker Hub's tag API and the
    registry itself (an anonymous HEAD of manifests/<tag>) must both answer
    exactly 404; or
  * published first from this change ("publish-first") and pinned by its
    index digest (vX.Y.Z@sha256:...): the digest is the multi-arch index the
    tag resolves to, read anonymously from registry-1.docker.io and by
    digest; its linux platforms are exactly linux/amd64 and linux/arm64
    (arm64 with variant v8 or none), each listed with the manifest type of
    the index's family (an OCI index lists OCI image manifests, a Docker
    manifest list Docker v2 manifests), and it is the index whose revision
    label is R: every linux platform's image config carries the same
    org.opencontainers.image.revision label, R; R is a full commit sha and
    an ancestor of the head under test; and every file of the build recipe
    (RECIPE) has the same mode and blob at R as at that head and
    at the checkout (on pull_request the checkout is GitHub's test merge
    commit, so the merged tree is checked too). A published tag pinned
    without a digest fails, and the message names the index digest to pin,
    since a build that pulls the tag gets whatever the tag points at then.

A publish-first pass is advisory until a maintainer verifies the
base-image-publish.yml run that produced the digest: its run id, its workflow
path, its checkout sha (== R, the revision label) and its output digest (==
the pin). So a publish-first pass also prints a ::warning:: annotation and,
when GITHUB_STEP_SUMMARY is set, appends that line to the job summary. See
TESTING.md › Code-executor base pin.

Anything else fails, closed: any HTTP status other than the expected one (a
redirect included; the one exception is a blob GET, which follows only https
redirects (the registry's CDN), sends the token on none of them, and still
checks the body it gets against the digest), a network or JSON error, a
digest that does not match its content, a missing label, an index entry that is neither linux nor the
unknown/unknown attestation entry, a linux platform set other than exactly
linux/amd64 and linux/arm64, a linux entry whose manifest type is of the
other family than its index, a recipe file that is missing or not a
regular file, or a Git error. Only Docker Hub's tag lookup is retried: twice,
after HUB_RETRY_DELAYS, and only on HTTP 429, 5xx or a network error; its 200
and 404 are final. A registry that could not be read is reported as such, with
"re-run the job"; a condition that does not hold is reported with how to fix
the pin.

Usage (as the workflow runs it, from a checkout with full history):
  python3 -I scripts/code-executor-base-pin-check.py --tag vX.Y.Z \
    --digest "<sha256:... or empty>" --head <sha> --tested <checkout sha>

Standard library only. The core (verdict) takes the HTTP and Git calls (and
the retry sleep) as arguments, so .github/scripts/test_code_executor_base_pin_check.py
runs it against a fake registry and a fake repository.
"""

import argparse
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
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
# base-image-publish.yml builds code-executor-base from this context.
BUILD_CONTEXT = "futureagi/code-executor"
# The build recipe: the files that decide what the publish build makes, and
# exactly the files whose change runs this check (PIN_INPUTS in
# .github/scripts/ci_scope.py; the tests keep the two equal). Dockerfile.base
# and every source it copies from the context (COPY/ADD without --from=;
# today requirements.sandbox.txt only). The test file parses Dockerfile.base
# and fails when a copied source is missing here, and refuses a RUN --mount (a
# bind mount reads the context without a COPY), so this list cannot drift from
# the Dockerfile. The shared base-image-publish.yml and the context's
# .dockerignore are left out on purpose: the workflow builds six base images
# and changes for reasons unrelated to this one, and a recipe file that does
# not trigger the check would make an unrelated later edit fail the next
# Dockerfile.base change or promotion, with a new tag the only way out. The
# parser fails closed on what it does not model (parser directives other than
# a digest-pinned syntax, blank or comment lines inside a continued
# instruction, characters outside printable ASCII except printable text in a
# comment line after the first instruction, quoted or escaped flags, a
# --from= that is not an earlier stage). Whenever the check runs, it compares
# every file listed here.
RECIPE = (
    "futureagi/code-executor/Dockerfile.base",
    "futureagi/code-executor/requirements.sandbox.txt",
)
REGULAR_MODES = ("100644", "100755")
LS_TREE_RE = re.compile(r"([0-7]{6}) ([a-z]+) ([0-9a-f]{40})\t(.+)")
REVISION_LABEL = "org.opencontainers.image.revision"
# The linux platforms of a base index, exactly (arm64 may carry variant v8).
PLATFORMS = ("linux/amd64", "linux/arm64")
INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
# The one image manifest type each index type may list for a linux platform:
# an OCI index lists OCI image manifests, a Docker manifest list Docker v2
# manifests. Mixed families are refused.
INDEX_ENTRY_TYPE = dict(zip(INDEX_TYPES, MANIFEST_TYPES))
# The tag HEAD and the index GET accept a single image manifest too, so a tag
# that is not an index is reported as such instead of as a registry error.
TAG_ACCEPT = ", ".join(INDEX_TYPES + MANIFEST_TYPES)
TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.]+)?")
SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
MAX_BODY = 4 * 1024 * 1024
TIMEOUT = 20
# Seconds to wait before each retry of Docker Hub's tag lookup (two retries).
HUB_RETRY_DELAYS = (1, 2)
USER_AGENT = "code-executor-base-pin-check"
# Printed as a ::warning:: (and appended to the job summary) on every
# publish-first pass: the check cannot see which run pushed the index.
ADVISORY = (
    "this publish-first pass is advisory until a maintainer verifies the"
    " base-image-publish.yml run that produced the pinned digest: its run id, its"
    " workflow path, its checkout sha (== R, the image's org.opencontainers.image.revision"
    " label) and its output digest (== the pin)"
)


class Response:
    """An HTTP answer: status code, lower-cased header names, body bytes."""

    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body


class CheckFailed(Exception):
    """A failed condition; the message says which."""


class RegistryUnavailable(CheckFailed):
    """The registry or auth.docker.io answered other than expected: the
    verdict could not be reached, which a re-run may fix."""


def shown(value):
    """A registry-supplied value as it may appear in a message."""
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def escape(text):
    """Workflow-command escaping, so no supplied text can start a command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def status_text(status):
    if 300 <= status < 400:
        return f"HTTP {status} (a redirect, which this check does not follow)"
    return f"HTTP {status}"


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def expect_status(response, what):
    if response.status != 200:
        raise RegistryUnavailable(f"{what} answered {status_text(response.status)}")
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


def tag_published(tag, fetch, sleep):
    """True for HTTP 200 on Docker Hub's tag API, False for 404. HTTP 429,
    5xx and network errors are retried (HUB_RETRY_DELAYS); any other answer,
    a redirect included, fails at once, and so does the last retry."""
    url = HUB_TAG_URL.format(tag=tag)
    attempts = len(HUB_RETRY_DELAYS) + 1
    last = ""
    for attempt in range(attempts):
        try:
            response = fetch("GET", url, {"Accept": "application/json"})
        except (OSError, http.client.HTTPException) as error:
            last = f"{type(error).__name__}: {error}"
        else:
            if response.status == 404:
                return False
            if response.status == 200:
                return True
            if response.status != 429 and not 500 <= response.status <= 599:
                raise CheckFailed(
                    f"Docker Hub's tag API answered {status_text(response.status)} for"
                    f" {REPOSITORY}:{tag}; re-run the job"
                )
            last = f"HTTP {response.status}"
        if attempt < len(HUB_RETRY_DELAYS):
            sleep(HUB_RETRY_DELAYS[attempt])
    raise CheckFailed(
        f"Docker Hub's tag API for {REPOSITORY}:{tag} failed {attempts} times (last: {last});"
        " re-run the job"
    )


def anonymous_auth(fetch):
    """The Authorization header of an anonymous pull token for REPOSITORY."""
    token_response = fetch("GET", TOKEN_URL, {})
    expect_status(token_response, "auth.docker.io")
    token_document = parse_object(token_response.body, "the auth.docker.io answer")
    token = token_document.get("token") or token_document.get("access_token")
    if not isinstance(token, str) or not token:
        raise CheckFailed("auth.docker.io answered without a token")
    return "Bearer " + token


def confirm_unpublished(tag, fetch):
    """The registry itself must answer exactly 404 for the tag (an anonymous
    HEAD, no redirect followed); anything else fails."""
    auth = anonymous_auth(fetch)
    response = fetch(
        "HEAD", f"{REGISTRY_URL}/manifests/{tag}", {"Authorization": auth, "Accept": TAG_ACCEPT}
    )
    if response.status == 404:
        return
    if response.status == 200:
        raise CheckFailed(
            f"Docker Hub's tag API answered 404 for {REPOSITORY}:{tag}, but the registry"
            " serves the tag (HTTP 200)"
        )
    raise RegistryUnavailable(
        f"the registry ({REPOSITORY}:{tag}) answered {status_text(response.status)}, not 404"
    )


def by_digest(kind, digest, headers, fetch):
    """GET manifests/<digest> or blobs/<digest>; the body must hash to it.
    Only a blob GET follows a redirect (the registry's CDN): https only, the
    token is not sent on the redirected request, and the body that comes
    back is checked against the digest like any other."""
    response = fetch("GET", f"{REGISTRY_URL}/{kind}/{digest}", headers, redirects=kind == "blobs")
    expect_status(response, f"the registry ({kind}/{digest})")
    actual = "sha256:" + hashlib.sha256(response.body).hexdigest()
    if actual != digest:
        raise CheckFailed(f"{kind}/{digest} returned content with digest {actual}")
    return response


def published_revision(tag, fetch, pinned_digest=""):
    """(revision, platforms, index digest): R, the revision label (the
    org.opencontainers.image.revision label every linux platform's config of
    the tag carries, the same on all). A pinned digest must be the index
    digest the tag resolves to."""
    auth = anonymous_auth(fetch)
    index_headers = {"Authorization": auth, "Accept": TAG_ACCEPT}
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
    kind = media_type(index_response, index)
    if kind in MANIFEST_TYPES:
        raise CheckFailed(
            f"{REPOSITORY}:{tag} ({index_digest}) is not a multi-arch index but a single image"
            f" manifest ({shown(kind)}); publish the base with"
            " .github/workflows/base-image-publish.yml, which pushes a linux/amd64 and"
            " linux/arm64 index"
        )
    if kind not in INDEX_TYPES:
        raise CheckFailed(
            f"{REPOSITORY}:{tag} ({index_digest}) is not a multi-arch index (media type {shown(kind)})"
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
        os_name = platform.get("os")
        architecture = platform.get("architecture")
        if os_name == "unknown" and architecture == "unknown":
            continue  # the attestation manifest buildx adds; not an image
        if os_name != "linux":
            raise CheckFailed(
                f"index {index_digest} has an entry that is neither linux nor an attestation"
                f" (os {shown(os_name)}, architecture {shown(architecture)})"
            )
        variant = platform.get("variant")
        if not isinstance(architecture, str) or not architecture or not (
            variant is None or isinstance(variant, str)
        ):
            raise CheckFailed(
                f"index {index_digest} has a linux entry without a usable architecture"
                f" (architecture {shown(architecture)}, variant {shown(variant)})"
            )
        name = "/".join(part for part in ("linux", architecture, variant) if part)
        # imagetools indexes built from native arm64 legs usually say
        # linux/arm64/v8; that is the same platform as linux/arm64.
        key = "linux/arm64" if architecture == "arm64" and variant in (None, "", "v8") else name
        if key not in PLATFORMS:
            raise CheckFailed(
                f"index {index_digest} has the linux platform {shown(name)}; a base index has"
                f" exactly {' and '.join(PLATFORMS)}"
            )
        if key in revisions:
            raise CheckFailed(f"index {index_digest} lists {shown(key)} twice")
        digest = entry.get("digest")
        if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
            raise CheckFailed(f"{shown(name)} has no sha256 manifest digest (got {shown(digest)})")
        listed_type = entry.get("mediaType")
        if listed_type not in MANIFEST_TYPES:
            raise CheckFailed(f"{shown(name)} is not an image manifest (media type {shown(listed_type)})")
        if listed_type != INDEX_ENTRY_TYPE[kind]:
            raise CheckFailed(
                f"{shown(name)} is listed as {shown(listed_type)}, but index {index_digest} is"
                f" {shown(kind)}, which lists only {shown(INDEX_ENTRY_TYPE[kind])}"
            )

        manifest_response = by_digest("manifests", digest, manifest_headers, fetch)
        manifest = parse_object(manifest_response.body, f"manifest {digest}")
        fetched_type = media_type(manifest_response, manifest)
        if fetched_type not in MANIFEST_TYPES:
            raise CheckFailed(f"manifest {digest} ({shown(name)}) is not an image manifest")
        if fetched_type != listed_type:
            raise CheckFailed(
                f"manifest {digest} ({shown(name)}) is {shown(fetched_type)}, but index"
                f" {index_digest} lists it as {shown(listed_type)}"
            )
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
        revisions[key] = revision

    if not revisions:
        raise CheckFailed(f"index {index_digest} has no linux platform")
    if set(revisions) != set(PLATFORMS):
        raise CheckFailed(
            f"index {index_digest} has only {', '.join(sorted(revisions))}; a base index has"
            f" exactly {' and '.join(PLATFORMS)}"
        )
    if len(set(revisions.values())) != 1:
        listed = ", ".join(f"{shown(n)}={shown(r)}" for n, r in sorted(revisions.items()))
        raise CheckFailed(f"the linux platforms disagree on {REVISION_LABEL}: {listed}")
    revision = next(iter(revisions.values()))
    if not SHA_RE.fullmatch(revision):
        raise CheckFailed(f"{REVISION_LABEL} {shown(revision)} is not a full 40-hex commit sha")
    return revision, sorted(revisions), index_digest


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------


def tree_entry(git, sha, path):
    """(mode, blob) of a regular file at sha:path; a missing path, a symlink
    (120000), a directory or a submodule fails."""
    code, out = git(["ls-tree", "--full-tree", sha, "--", path])
    if code != 0:
        raise CheckFailed(f"cannot list {path} at {sha} (git exit {code})")
    if not out:
        raise CheckFailed(f"{path} is missing at {sha}")
    match = LS_TREE_RE.fullmatch(out)
    if match is None or match.group(4) != path:
        raise CheckFailed(f"git ls-tree {sha} -- {path} answered {shown(out)}")
    mode, kind, blob = match.group(1, 2, 3)
    if kind != "blob" or mode not in REGULAR_MODES:
        raise CheckFailed(f"{path} at {sha} is not a regular file (mode {mode}, {kind})")
    return mode, blob


def check_source(revision, head, git, tested=None):
    """R (revision: the image's revision label) is a commit here and an
    ancestor of the head, and every RECIPE file has the same mode and blob at
    R as at the head and at the tested checkout (on pull_request the test
    merge commit; elsewhere the head itself)."""
    tested = head if tested is None else tested
    labelled = f"the revision {revision} (the image's {REVISION_LABEL} label)"
    compared = [(head, f"the head {head}")]
    if tested != head:
        compared.append((tested, f"the checkout {tested}"))
    for sha, what in ((revision, labelled), *compared):
        code, _ = git(["cat-file", "-e", sha + "^{commit}"])
        if code != 0:
            raise CheckFailed(f"{what} is not a commit in this clone (full history was fetched)")
    code, _ = git(["merge-base", "--is-ancestor", revision, head])
    if code == 1:
        raise CheckFailed(f"{labelled} is not an ancestor of the head {head}")
    if code != 0:
        raise CheckFailed(f"git merge-base --is-ancestor {revision} {head} failed (exit {code})")

    for path in RECIPE:
        published = tree_entry(git, revision, path)
        for sha, what in compared:
            here = tree_entry(git, sha, path)
            if here != published:
                raise CheckFailed(
                    f"{path} differs between {labelled} ({' '.join(published)})"
                    f" and {what} ({' '.join(here)})"
                )


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def verdict(tag, head, fetch, git, digest="", tested=None, sleep=time.sleep):
    """(passed, message, annotated file or None). Never raises an Exception.

    digest is the one the pin names after the tag ("" for none); tested is
    the checked-out commit (None: the head itself); sleep waits between
    retries of the Docker Hub tag lookup."""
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
        published = tag_published(tag, fetch, sleep)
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
        try:
            confirm_unpublished(tag, fetch)
        except CheckFailed as error:
            return False, f"{REPOSITORY}:{tag} could not be confirmed unpublished ({error}); re-run the job", None
        except Exception as error:  # network or other transport error: fail closed
            return (
                False,
                f"{REPOSITORY}:{tag} could not be confirmed unpublished"
                f" ({type(error).__name__}: {error}); re-run the job",
                None,
            )
        return (
            True,
            f"{REPOSITORY}:{tag} is not published yet (Docker Hub's tag API and the registry both"
            " answer 404); the next release publishes it.",
            None,
        )
    recipe = ", ".join(RECIPE)
    try:
        revision, platforms, index_digest = published_revision(tag, fetch, digest)
        check_source(revision, head, git, tested)
    except RegistryUnavailable as error:
        return False, f"the published {REPOSITORY}:{tag} could not be read ({error}); re-run the job", None
    except CheckFailed as error:
        return (
            False,
            "the code-executor base build recipe changed, but CODE_EXECUTOR_BASE pins the"
            f" published {tag}, and that tag was not published first from this change ({error})."
            " Bump the pin to a new version, or publish the tag with"
            " .github/workflows/base-image-publish.yml from a commit of this branch whose build"
            f" recipe ({recipe}) matches the head (that commit becomes the image's {REVISION_LABEL}"
            f" label), and pin it as {tag}@<the index digest it resolves to>.",
            DOCKERFILE,
        )
    except Exception as error:  # network or other transport error: fail closed
        return (
            False,
            f"the published {REPOSITORY}:{tag} could not be read ({type(error).__name__}: {error});"
            " re-run the job",
            None,
        )
    tested_note = f" and the checkout {tested}" if tested != head else ""
    if not digest:
        return (
            False,
            f"{REPOSITORY}:{tag} is published ({', '.join(platforms)}) as an index whose revision"
            f" label is {revision} ({REVISION_LABEL}), with the same build recipe at {revision} as at"
            f" the head{tested_note}, but CODE_EXECUTOR_BASE pins it without"
            " a digest. A published tag must be pinned by the index checked here: ARG"
            f" CODE_EXECUTOR_BASE={REPOSITORY}:{tag}@{index_digest}",
            DOCKERFILE,
        )
    return (
        True,
        f"{REPOSITORY}:{tag} is published ({', '.join(platforms)}) as an index whose revision"
        f" label is {revision} ({REVISION_LABEL}), pinned by its index digest {digest}; {revision}"
        f" is an ancestor of the head {head}, and the build recipe ({recipe}) is the same at"
        f" {revision} as at the head{tested_note} (published first). This pass is advisory until"
        " a maintainer verifies the base-image-publish.yml run that produced"
        f" {digest}: run id, workflow path, checkout sha == {revision} (the revision label),"
        f" output digest == {digest}.",
        None,
    )


# ---------------------------------------------------------------------------
# Real HTTP and Git
# ---------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect: the 3xx comes back as the answer. A subclass of
    HTTPRedirectHandler, so build_opener does not add the default one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.URLError("refusing a redirect away from https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_fetch(method, url, headers, redirects=False):
    """One request. HTTP error statuses, a 3xx included, come back as a
    Response; network errors raise. Only redirects=True (blob GETs) follows a
    redirect, to https only; the Authorization header is an unredirected
    header, so the redirected request goes without the token. by_digest
    checks the body that comes back against the digest."""
    request = urllib.request.Request(url, method=method)
    request.add_header("User-Agent", USER_AGENT)
    for name, value in headers.items():
        if name.lower() == "authorization":
            request.add_unredirected_header(name, value)
        else:
            request.add_header(name, value)
    opener = urllib.request.build_opener(_HttpsOnlyRedirect if redirects else _NoRedirect)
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


def main(argv=None, fetch=http_fetch, git=run_git, sleep=time.sleep):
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
    passed, message, where = verdict(args.tag, args.head, fetch, git, args.digest, args.tested, sleep)
    if passed:
        print(escape(message))
        if args.digest:
            # verdict passes a pin with a digest only as published first.
            note = f"CODE_EXECUTOR_BASE {args.tag}@{args.digest}: {ADVISORY}."
            print(f"::warning file={DOCKERFILE}::{escape(note)}")
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf-8") as handle:
                    handle.write("**Advisory:** " + " ".join(note.split()) + "\n")
        return 0
    location = f" file={where}" if where else ""
    print(f"::error{location}::{escape(message)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
