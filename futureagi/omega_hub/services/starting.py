"""How the downloaded files of a version start with plain Node: what to install first, and the command.

The files import `@omega/<name>`, the names inside a checkout of Omega. On npm the same packages have
other names, and a package that is there under the short name is not Omega's. So the names to install
always say both."""

from __future__ import annotations

import json
import re
import shlex

from omega_hub.errors import HubError
from omega_hub.models import Version
from omega_hub.services import bundles, cache_keys, storage

# The oldest Node that the published packages run on.
NODE = "22.18"
SCOPE = "@omega/"
# What npm has of Omega, each as @future-agi/omega-<name>.
ON_NPM = {
    "browser-tools-provider",
    "core",
    "gateway",
    "hub",
    "memory",
    "sdk",
    "studio",
}
NAMED = re.compile(rb"""["'`]@omega/([a-z0-9-]+)(?=["'`/])""")
TEST = re.compile(r"\.(test|spec)\.[a-z]+$")
CODE = (*bundles.CODE_EXTENSIONS, ".cjs")


def _named_in(files: dict[str, bytes]) -> set[str]:
    """The Omega packages that the code names, and those that package.json asks for."""
    names = {
        name.decode()
        for path, data in files.items()
        if path.endswith(CODE) and not TEST.search(path)
        for name in NAMED.findall(data)
    }
    try:
        asked = json.loads(files.get("package.json", b"{}")).get("dependencies") or {}
        return names | {
            name.removeprefix(SCOPE) for name in asked if name.startswith(SCOPE)
        }
    except (ValueError, AttributeError):
        return names


def _start(version: Version) -> dict | None:
    manifest = version.manifest or {}
    run = (manifest.get("run") or {}).get("keyless")
    if not isinstance(run, list) or not run or not all(isinstance(x, str) for x in run):
        return None
    files = bundles.read_canonical(storage.read_bytes(version.bundle_key))
    names = _named_in(files["entry"])
    # Files from outside the entry's folder, or a package that npm does not have.
    if files["source"] or names - ON_NPM:
        return {
            "node": NODE,
            "checkout": True,
            "packages": [],
            "chromium": False,
            "run": None,
        }
    packages = [f"{SCOPE}{name}@npm:@future-agi/omega-{name}@^1" for name in names]
    return {
        "node": NODE,
        "checkout": False,
        "packages": [*sorted(packages), *(["tsx"] if "tsx" in run else [])],
        "chromium": bool((manifest.get("requires") or {}).get("playwright")),
        "run": shlex.join(run),
    }


def how_to_start(version: Version) -> dict | None:
    """None when the version names no command, or while its files cannot be read."""
    try:
        return cache_keys.kept(f"start:{version.digest}", lambda: _start(version))
    except HubError:
        return None
