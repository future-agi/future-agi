#!/usr/bin/env python3
"""Check the code executor's digest pin against the image it names.

deploy/code-executor-image.json records the image the compose files run when
CODE_EXECUTOR_VERSION is unset: its version tag, its index digest and the
commit it was built from. This script checks that the image behind that
digest really carries that commit in its org.opencontainers.image.revision
label (on every platform), so the pin cannot silently point at another build.

  --source registry  (default) reads Docker Hub anonymously: the index by
                     digest, then each platform's manifest and config blob.
                     Every body is hashed against the digest it was asked by.
  --source local     reads `docker image inspect IMAGE@DIGEST` on this host
                     (pull it first): RepoDigests must hold IMAGE@DIGEST.
  --compose FILE...  also checks that each file's
                     ${CODE_EXECUTOR_VERSION:-...} default is VERSION@DIGEST.

The version label is checked too when the image carries one; the revision
label is required. Python 3 standard library only, so it runs with -I.

Exit 0 with one OK line, 1 with one line per mismatch.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PIN = ROOT / "deploy/code-executor-image.json"
REVISION = "org.opencontainers.image.revision"
VERSION = "org.opencontainers.image.version"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json",
                  "application/vnd.docker.distribution.manifest.v2+json")
TIMEOUT = 30


class PinError(Exception):
    pass


def load_pin(path: Path) -> dict:
    try:
        pin = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PinError(f"{path}: {exc}") from None
    problems = []
    if not isinstance(pin, dict):
        raise PinError(f"{path}: not a JSON object")
    if not re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+", str(pin.get("image"))):
        problems.append(f"image {pin.get('image')!r} is not a repository name")
    if not re.fullmatch(r"v\d+\.\d+\.\d+", str(pin.get("version"))):
        problems.append(f"version {pin.get('version')!r} is not vX.Y.Z")
    if not DIGEST_RE.fullmatch(str(pin.get("digest"))):
        problems.append(f"digest {pin.get('digest')!r} is not sha256:<64 hex>")
    if not re.fullmatch(r"[0-9a-f]{40}", str(pin.get("revision"))):
        problems.append(f"revision {pin.get('revision')!r} is not a 40-hex commit")
    platforms = pin.get("platforms", {})
    if not isinstance(platforms, dict) or not all(DIGEST_RE.fullmatch(str(d)) for d in platforms.values()):
        problems.append("platforms must map os/arch to sha256 manifest digests")
    if problems:
        raise PinError(f"{path}: " + "; ".join(problems))
    return pin


def check_labels(where: str, labels: dict, pin: dict) -> list[str]:
    labels = labels or {}
    problems = []
    revision = labels.get(REVISION)
    if revision != pin["revision"]:
        problems.append(f"{where}: revision label {REVISION} is {revision or 'missing'}, "
                        f"the pin records {pin['revision']}")
    if VERSION in labels and labels[VERSION] != pin["version"]:
        problems.append(f"{where}: version label {VERSION} is {labels[VERSION]}, the pin records {pin['version']}")
    return problems


def strip_registry(ref: str) -> str:
    for prefix in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if ref.startswith(prefix):
            return ref[len(prefix):]
    return ref


def verify_local(pin: dict) -> list[str]:
    ref = f"{pin['image']}@{pin['digest']}"
    result = subprocess.run(["docker", "image", "inspect", ref], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return [f"{ref} is not on this host ({result.stderr.strip() or 'docker image inspect failed'}); "
                f"run `docker pull {ref}` first"]
    try:
        image = json.loads(result.stdout)[0]
    except (ValueError, IndexError, KeyError):
        return [f"docker image inspect {ref} did not return an image"]
    found = [strip_registry(str(entry)) for entry in image.get("RepoDigests") or []]
    problems = []
    if ref not in found:
        problems.append(f"{ref}: the local image's RepoDigests are {', '.join(found) or 'empty'}, "
                        "not the pinned digest")
    return problems + check_labels(ref, (image.get("Config") or {}).get("Labels"), pin)


class Registry:
    """Anonymous reads from Docker Hub for one repository."""

    def __init__(self, image: str) -> None:
        self.image = image
        url = ("https://auth.docker.io/token?service=registry.docker.io"
               f"&scope=repository:{image}:pull")
        self.token = json.loads(self._get(url, {}))["token"]

    @staticmethod
    def _get(url: str, headers: dict, auth: str = "") -> bytes:
        request = urllib.request.Request(url, headers=headers)
        if auth:
            # Not sent on to the blob store a registry redirects to.
            request.add_unredirected_header("Authorization", f"Bearer {auth}")
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.read()

    def fetch(self, kind: str, digest: str, accept: tuple = ()) -> bytes:
        url = f"https://registry-1.docker.io/v2/{self.image}/{kind}/{digest}"
        body = self._get(url, {"Accept": ", ".join(accept)} if accept else {}, self.token)
        actual = "sha256:" + hashlib.sha256(body).hexdigest()
        if actual != digest:
            raise PinError(f"{self.image} {kind}/{digest} returned content whose digest is {actual}")
        return body


def verify_registry(pin: dict) -> list[str]:
    if "." in pin["image"].split("/", 1)[0]:
        return [f"{pin['image']}: only Docker Hub images are supported"]
    registry = Registry(pin["image"])
    index = json.loads(registry.fetch("manifests", pin["digest"], INDEX_TYPES + MANIFEST_TYPES))
    if index.get("mediaType") in MANIFEST_TYPES or "config" in index:
        manifests = {"(single platform)": (pin["digest"], index)}
    else:
        manifests = {}
        for entry in index.get("manifests") or []:
            platform = entry.get("platform") or {}
            # BuildKit attestation manifests are listed as unknown/unknown.
            if platform.get("os") in (None, "unknown"):
                continue
            name = "/".join(p for p in (platform.get("os"), platform.get("architecture"), platform.get("variant")) if p)
            body = registry.fetch("manifests", entry["digest"], MANIFEST_TYPES)
            manifests[name] = (entry["digest"], json.loads(body))
    problems = []
    if not manifests:
        problems.append(f"{pin['image']}@{pin['digest']} lists no platform image")
    recorded = pin.get("platforms") or {}
    seen = {name: digest for name, (digest, _) in manifests.items()}
    if recorded and seen != recorded:
        problems.append(f"{pin['image']}@{pin['digest']} lists platforms {json.dumps(seen, sort_keys=True)}, "
                        f"the pin records {json.dumps(recorded, sort_keys=True)}")
    for name, (_, manifest) in sorted(manifests.items()):
        config = json.loads(registry.fetch("blobs", manifest["config"]["digest"]))
        labels = (config.get("config") or {}).get("Labels")
        problems += check_labels(f"{pin['image']}@{pin['digest']} {name}", labels, pin)
    return problems


def verify_compose(pin: dict, files: list[Path]) -> list[str]:
    want = f"{pin['version']}@{pin['digest']}"
    line = re.compile(r"(?m)^\s*image:\s*[\"']?" + re.escape(pin["image"]) + r":\$\{CODE_EXECUTOR_VERSION:-([^}]*)\}")
    problems = []
    for path in files:
        try:
            defaults = line.findall(path.read_text(encoding="utf-8"))
        except OSError as exc:
            problems.append(f"{path}: {exc}")
            continue
        if not defaults:
            problems.append(f"{path}: no {pin['image']}:${{CODE_EXECUTOR_VERSION:-...}} image line")
        problems += [f"{path}: the compose default is {d or 'empty'}, the pin records {want}"
                     for d in defaults if d != want]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--pin", type=Path, default=DEFAULT_PIN, help="pin record (default: %(default)s)")
    parser.add_argument("--source", choices=("registry", "local"), default="registry")
    parser.add_argument("--compose", type=Path, nargs="+", default=[], metavar="FILE")
    args = parser.parse_args(argv)
    try:
        pin = load_pin(args.pin)
        problems = verify_compose(pin, args.compose)
        problems += verify_local(pin) if args.source == "local" else verify_registry(pin)
    except PinError as exc:
        problems = [str(exc)]
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
        problems = [f"cannot read {args.source}: {exc}"]
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(f"OK {pin['image']}:{pin['version']}@{pin['digest']} is revision {pin['revision']} ({args.source})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
