"""How the downloaded files of a version start with plain Node: what to install first, and the command.

The files import `@omega/<name>`, the names inside a checkout of Omega. On npm the same packages have
other names, and a package that is there under the short name is not Omega's. So the names to install
always say both.

The answer is made from the files once, when the version is published, and stored with it. A page only
reads it, so it never waits for the storage."""

from __future__ import annotations

import json
import re
import shlex

import structlog

from omega_hub import official_seed
from omega_hub.models import Version
from omega_hub.services import bundles

logger = structlog.get_logger(__name__)

# Where the answer stands in Version.capabilities. The API gives it as a field of its own.
STORED = "start"
# The oldest Node that the published packages run on.
NODE = (22, 18)
SCOPE = "@omega/"
CODE = (*bundles.CODE_EXTENSIONS, ".cjs")
TEST = re.compile(r"\.(test|spec)\.[a-z]+$")
# A comment, a text, a regular expression. An import that stands in one of them is none.
TOKEN = re.compile(
    rb"(?P<comment>//[^\n]*|/\*(?:.*?\*/|.*\Z))"
    rb"|(?P<text>\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)"
    rb"|(?P<regex>(?<=[=(,:\[!&|?{}; \n])/(?![/*\s])"
    rb"(?:\\.|\[(?:\\.|[^\]\\\n])*\]?|[^/\\\n\[])+/?)",
    re.DOTALL,
)
# What stands before the text that names an imported package.
IMPORTS = re.compile(rb"(?:\bfrom|\bimport|\b(?:import|require|resolve)\s*\()\s*\Z")
PACKAGE = re.compile(rb"@omega/([a-z0-9-]+)(?:/|\Z)")
# `npm install` in the folder also fetches what stands in these fields of its package.json.
ASKED = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
)
# With one of these a package manager fetches packages that nobody sees in the line. The checker
# refuses them in an upload (services/omega-hub-checker/src/deps.mjs).
STEERS = (
    "overrides",
    "resolutions",
    "workspaces",
    "bundleDependencies",
    "bundledDependencies",
    "pnpm",
    "packageManager",
    "devEngines",
)


# What an entry's scripts may be called, as in the checker.
SCRIPTS = frozenset({"build", "dev", "format", "lint", "start", "test", "typecheck"})


# The settings and lock files of package managers that an upload may not have, as in the checker.
SETTINGS = frozenset(
    {
        ".npmrc",
        ".yarnrc",
        ".yarnrc.yml",
        "pnpm-workspace.yaml",
        ".pnpmfile.cjs",
        ".pnpmfile.mjs",
        "pnpmfile.js",
        "package.yaml",
        "package.json5",
        "bunfig.toml",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
    }
)


def _name(path: str) -> str:
    return path.rsplit("/", 1)[-1].lower()


def settings_files(files: dict[str, bytes]) -> list[str]:
    return sorted(path for path in files if _name(path) in SETTINGS)


def other_scripts(files: dict[str, bytes]) -> list[str]:
    """What stands under `scripts` in the package.json files of an entry and is not on the list, and
    commands of its own (`bin`). A package.json that is no object, such as a list, has none."""
    found = set()
    for path, data in files.items():
        if _name(path) != "package.json":
            continue
        package = json.loads(data)
        if not isinstance(package, dict):
            continue
        folders = package.get("directories")
        if "bin" in package or (isinstance(folders, dict) and "bin" in folders):
            found.add(f"{path}: bin")
        scripts = package.get("scripts", {})
        if isinstance(scripts, dict):
            found |= {f"{path}: {name}" for name in scripts if name not in SCRIPTS}
        else:
            found.add(f"{path}: no list of names")
    return sorted(found)


def other_places(files: dict[str, bytes]) -> list[str]:
    """The Omega packages that the package.json files of an entry do not ask for by their published
    names. The checker refuses them in an upload; the lines on a page always say both names."""
    found = set()
    for path, data in files.items():
        package = json.loads(data) if _name(path) == "package.json" else None
        for field in ASKED:
            names = package.get(field) if isinstance(package, dict) else None
            for name, asked in names.items() if isinstance(names, dict) else ():
                short = name.removeprefix(SCOPE)
                if short != name and not str(asked).startswith(
                    f"npm:@future-agi/omega-{short}@"
                ):
                    found.add(f"{path}: {name} {str(asked)[:80]}")
    return sorted(found)


def _imported(code: bytes) -> set[str]:
    """The Omega packages that this code imports."""
    names, before, at = set(), b"", 0
    for token in TOKEN.finditer(code):
        before = (before + code[at : token.start()])[-200:]
        at = token.end()
        if token["comment"] is not None:
            before += b" "
            continue
        found = PACKAGE.match(token["text"][1:-1]) if token["text"] else None
        if found is not None and IMPORTS.search(before):
            names.add(found[1].decode())
        before = b""
    return names


def _asked(files: dict[str, bytes]) -> set[str] | None:
    """The Omega packages in package.json. None when npm would do something else with that file."""
    package = json.loads(files.get("package.json", b"{}"))
    if any(package.get(field) for field in STEERS) or other_scripts(files):
        return None
    asked = [package.get(field, {}) for field in ASKED]
    # npm takes the places of any other value as names of packages.
    if not all(isinstance(names, dict) for names in asked):
        return None
    names = {name for field in asked for name in field}
    if not all(name.startswith(SCOPE) for name in names):
        return None
    return {name.removeprefix(SCOPE) for name in names}


def _node(manifest: dict) -> str:
    """The newer of what the packages and the entry need."""
    asked = re.search(
        r"(\d+)(?:\.(\d+))?", str((manifest.get("requires") or {}).get("node"))
    )
    major, minor = max(NODE, (int(asked[1]), int(asked[2] or 0)) if asked else NODE)
    return f"{major}.{minor}" if minor else str(major)


def _start(manifest: dict, files: dict[str, dict[str, bytes]]) -> dict | None:
    run = (manifest.get("run") or {}).get("keyless")
    if not isinstance(run, list) or not run or not all(isinstance(x, str) for x in run):
        return None
    entry = files["entry"]
    asked = _asked(entry)
    if asked is None:
        return None
    names = asked.union(
        *(
            _imported(data)
            for path, data in entry.items()
            if path.endswith(CODE) and not TEST.search(path)
        )
    )
    # Files from outside the entry's folder, or a package that npm does not have.
    checkout = bool(files["source"] or names - official_seed.npm_packages())
    packages = sorted(
        f"{SCOPE}{name}@npm:@future-agi/omega-{name}@^1" for name in names
    )
    return {
        "node": _node(manifest),
        "checkout": checkout,
        "packages": [] if checkout else [*packages, *(["tsx"] if "tsx" in run else [])],
        "chromium": not checkout
        and bool((manifest.get("requires") or {}).get("playwright")),
        "run": None if checkout else shlex.join(run),
    }


def to_store(manifest: dict, files: dict[str, dict[str, bytes]]) -> dict:
    """What a version keeps in `capabilities`. Nothing when the files are not as expected: they are an
    upload, and a version is published also without these lines."""
    try:
        return {STORED: _start(manifest, files)}
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning(
            "omega_hub_start_not_made",
            entry=str(manifest.get("id"))[:80],
            error=exc.__class__.__name__,
        )
        return {}


def how_to_start(version: Version) -> dict | None:
    """None when the version names no command, or when nothing was stored for it."""
    return (version.capabilities or {}).get(STORED)


def capabilities(version: Version) -> dict:
    """The version's capabilities without the stored answer."""
    return {
        key: value
        for key, value in (version.capabilities or {}).items()
        if key != STORED
    }
