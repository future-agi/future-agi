"""Field names of seeded models at release tags and in this checkout, read as source.

Never imports historical application code: `git show` at a tag, then `ast`, as
the earlier pinned comparisons did. The releases come from the tags, not from
hand-kept pins: the newest stable tags at or above the upgrade floor, the
offline form of select_predecessors. Update CI's unit job checks out full
history and tags; with no such tag the comparison fails, it never skips.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The release proof seeds on up to three predecessors; a PR's Real legs on the
# latest stable release or the one before it.
SEEDABLE_RELEASES = 3
STABLE_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
FOREIGN = ("ForeignKey", "OneToOneField")


def _git(*args):
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True
    ).stdout


def _version(tag):
    match = STABLE_TAG.fullmatch(tag)
    return tuple(int(part) for part in match.groups()) if match else None


def upgrade_floor():
    lines = [
        line.strip()
        for line in (ROOT / "deploy/update/upgrade-floor").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if len(lines) != 1 or _version(lines[0]) is None:
        raise AssertionError(
            "deploy/update/upgrade-floor must name exactly one stable version"
        )
    return lines[0]


def seedable_releases(limit=SEEDABLE_RELEASES):
    """The newest `limit` stable release tags at or above the upgrade floor."""
    floor = _version(upgrade_floor())
    tags = {
        tag
        for tag in _git("tag", "-l", "v*").split()
        if _version(tag) and _version(tag) >= floor
    }
    if not tags:
        raise AssertionError(
            "no stable release tag at or above the upgrade floor; "
            "the comparison needs the tags (Update CI checks out full history)"
        )
    return sorted(tags, key=_version, reverse=True)[:limit]


# Releases are cut on main, not dev, so main can carry a shape dev has moved past.
MAIN = "origin/main"


def source_revisions(limit=SEEDABLE_RELEASES):
    """Every revision a reviewed shape must match: the seedable releases, then main."""
    found = subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "rev-parse",
            "--verify",
            "--quiet",
            MAIN + "^{commit}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode:
        raise AssertionError(
            MAIN
            + " is missing; the comparison needs it (Update CI checks out full history)"
        )
    return [*seedable_releases(limit), MAIN]


def _read(revision, path):
    if revision is None:
        target = ROOT / path
        return target.read_text(encoding="utf-8") if target.is_file() else None
    result = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{revision}:{path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def read_source(revision, path):
    """Text of a repository file at a release tag, or in this checkout when revision is None."""
    text = _read(revision, path)
    assert text is not None, f"{path} missing at {revision or 'this checkout'}"
    return text


def _model_files(revision, app):
    base = f"futureagi/{app}"
    if revision is None:
        root = ROOT / base
        found = [root / "models.py"] + sorted((root / "models").rglob("*.py"))
        return [str(path.relative_to(ROOT)) for path in found if path.is_file()]
    listed = _git(
        "ls-tree",
        "-r",
        "--name-only",
        revision,
        "--",
        base + "/models.py",
        base + "/models",
    )
    return sorted(listed.split())


def _module_path(module):
    path = "futureagi/" + module.replace(".", "/")
    return [path + ".py", path + "/__init__.py"]


def _classes(source):
    return {
        node.name: node
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef)
    }


def _imports(source):
    names = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                names[alias.asname or alias.name] = (node.module, alias.name)
    return names


def _class_fields(revision, source, name, depth=0):
    if depth > 8:
        raise AssertionError("model inheritance too deep: " + name)
    classes = _classes(source)
    node = classes[name]
    fields = {}
    for base in node.bases:
        base_name = ast.unparse(base)
        if base_name in ("models.Model", "Model"):
            continue
        short = base_name.split(".")[-1]
        if short in classes:
            fields.update(_class_fields(revision, source, short, depth + 1))
            continue
        imported = _imports(source).get(short)
        if imported is None:
            raise AssertionError(f"unresolved base {base_name} of {name}")
        for path in _module_path(imported[0]):
            text = _read(revision, path)
            if text is not None and imported[1] in _classes(text):
                fields.update(_class_fields(revision, text, imported[1], depth + 1))
                break
        else:
            raise AssertionError(f"unresolved base {base_name} of {name}")
    for statement in node.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            continue
        target = statement.targets[0]
        if not isinstance(target, ast.Name):
            continue
        value = statement.value
        if isinstance(value, ast.Constant) and value.value is None:
            fields.pop(target.id, None)  # a subclass removing an inherited field
            continue
        if not isinstance(value, ast.Call):
            continue
        if ast.unparse(value.func).split(".")[-1] == "Deprecated" and value.args:
            value = value.args[
                0
            ]  # tfc.utils.base_model.Deprecated still maps the field it wraps
            if not isinstance(value, ast.Call):
                continue
        kind = ast.unparse(value.func).split(".")[-1]
        if kind == "ManyToManyField" or not (kind.endswith("Field") or kind in FOREIGN):
            continue
        primary = any(
            k.arg == "primary_key"
            and isinstance(k.value, ast.Constant)
            and k.value.value is True
            for k in value.keywords
        )
        fields[target.id] = primary
    return fields


def field_names(revision, app, name):
    """Concrete field names of `app`'s model class `name` at `revision` (None: this checkout)."""
    for path in _model_files(revision, app):
        source = _read(revision, path)
        if source is None or not re.search(
            rf"^class {re.escape(name)}\(", source, re.MULTILINE
        ):
            continue
        fields = _class_fields(revision, source, name)
        if not any(fields.values()):
            fields["id"] = True  # Django's implicit automatic primary key
        return frozenset(fields)
    raise AssertionError(
        f"model {app}.{name} not found at {revision or 'this checkout'}"
    )


def inventory_mismatches(inventory, models, releases=None):
    """Every release, main and dev shape that is not one of the reviewed shapes, in one list.

    A release and main must each equal one reviewed shape exactly. This checkout must equal
    the newest (last) shape, so a dev change is reviewed when it lands.
    """
    problems = []
    for revision in [*(source_revisions() if releases is None else releases), None]:
        for key, (app, name) in models.items():
            actual = field_names(revision, app, name)
            shapes = [frozenset(names) for names in inventory[key].values()]
            ok = actual == shapes[-1] if revision is None else actual in shapes
            if not ok:
                nearest = min(shapes, key=lambda shape: len(shape ^ actual))
                problems.append(
                    f"{revision or 'dev'} {key}: unreviewed {sorted(actual - nearest)}, "
                    f"missing {sorted(nearest - actual)}"
                )
    return problems
