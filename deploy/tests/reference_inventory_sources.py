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
import warnings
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


def supported_releases():
    """Every stable release tag at or above the upgrade floor, newest first."""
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
    return sorted(tags, key=_version, reverse=True)


def seedable_releases(limit=SEEDABLE_RELEASES):
    """The newest `limit` stable release tags at or above the upgrade floor."""
    return supported_releases()[:limit]


def older_releases(limit=SEEDABLE_RELEASES):
    """The supported releases below the newest `limit`, newest first."""
    return supported_releases()[limit:]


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


class GitReadError(AssertionError):
    """Git failed to read a revision: not the same as a file being absent."""


def _run_git(*args):
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=False
    )


def _read(revision, path):
    """The file's text, or None when `path` is not in that revision's tree.

    Any other failure (an unknown revision, a blob a partial clone cannot
    fetch) raises with git's own message instead of reading as missing.
    """
    if revision is None:
        target = ROOT / path
        return target.read_text(encoding="utf-8") if target.is_file() else None
    found = _run_git("rev-parse", "--verify", "--quiet", revision + "^{commit}")
    if found.returncode:
        raise GitReadError(f"unknown revision {revision}: {found.stderr.strip()}")
    # The tree lists the path without fetching its blob.
    listed = _run_git("ls-tree", "--name-only", revision, "--", path)
    if listed.returncode:
        raise GitReadError(
            f"git could not list {path} at {revision}: {listed.stderr.strip()}"
        )
    if listed.stdout.strip() != path:
        return None
    shown = _run_git("show", f"{revision}:{path}")
    if shown.returncode:
        raise GitReadError(
            f"git could not read {path} at {revision}: {shown.stderr.strip()}"
        )
    return shown.stdout


def read_source(revision, path):
    """Text of a repository file at a release tag, or in this checkout when revision is None."""
    text = _read(revision, path)
    assert text is not None, f"{path} missing at {revision or 'this checkout'}"
    return text


# The files of every seeded model, written out so the planner's scan of the unit
# modules sees each one (.github/scripts/ci_scope.py UPDATE_CI_PR_PATHS). A model
# that moves keeps its old file and gains the new one: each revision reads the
# first listed file that defines the class.
MODEL_FILES = {
    ("model_hub", "AnnotationQueue"): (
        "futureagi/model_hub/models/annotation_queues.py",
    ),
    (
        "model_hub",
        "AnnotationsLabels",
    ): ("futureagi/model_hub/models/develop_annotations.py",),
    ("model_hub", "Cell"): ("futureagi/model_hub/models/develop_dataset.py",),
    ("model_hub", "Column"): ("futureagi/model_hub/models/develop_dataset.py",),
    ("model_hub", "Dataset"): ("futureagi/model_hub/models/develop_dataset.py",),
    ("model_hub", "EvalTemplate"): ("futureagi/model_hub/models/evals_metric.py",),
    ("model_hub", "QueueItem"): ("futureagi/model_hub/models/annotation_queues.py",),
    ("model_hub", "Row"): ("futureagi/model_hub/models/develop_dataset.py",),
    ("model_hub", "Score"): ("futureagi/model_hub/models/score.py",),
    ("simulate", "CallExecution"): ("futureagi/simulate/models/test_execution.py",),
    (
        "simulate",
        "CallExecutionSnapshot",
    ): ("futureagi/simulate/models/test_execution.py",),
    ("simulate", "TestExecution"): ("futureagi/simulate/models/test_execution.py",),
    ("tracer", "CustomEvalConfig"): ("futureagi/tracer/models/custom_eval_config.py",),
    ("tracer", "ErrorClusterTraces"): (
        "futureagi/tracer/models/trace_error_analysis.py",
    ),
    ("tracer", "EvalLogger"): ("futureagi/tracer/models/observation_span.py",),
    ("tracer", "EvalTask"): ("futureagi/tracer/models/eval_task.py",),
    ("tracer", "ObservationSpan"): ("futureagi/tracer/models/observation_span.py",),
    ("tracer", "Project"): ("futureagi/tracer/models/project.py",),
    ("tracer", "Trace"): ("futureagi/tracer/models/trace.py",),
    ("tracer", "TraceErrorGroup"): ("futureagi/tracer/models/trace_error_analysis.py",),
    (
        "tracer",
        "TraceInvestigationAttempt",
    ): ("futureagi/tracer/models/trace_investigation.py",),
    (
        "tracer",
        "TraceInvestigationFinding",
    ): ("futureagi/tracer/models/trace_investigation.py",),
    (
        "tracer",
        "TraceInvestigationJob",
    ): ("futureagi/tracer/models/trace_investigation.py",),
    (
        "tracer",
        "TraceInvestigationReport",
    ): ("futureagi/tracer/models/trace_investigation.py",),
    ("tracer", "TraceSession"): ("futureagi/tracer/models/trace_session.py",),
}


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
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            target = statement.target  # `name: Type = models.XField(...)`
        else:
            continue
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
    paths = MODEL_FILES.get((app, name))
    if paths is None:
        raise AssertionError(f"no reviewed source file for {app}.{name} in MODEL_FILES")
    defines = re.compile(rf"^class {re.escape(name)}\(", re.MULTILINE)
    for path in paths:
        source = _read(revision, path)
        if source is not None and defines.search(source):
            break
    else:
        raise AssertionError(
            f"model {app}.{name} not in {', '.join(paths)} "
            f"at {revision or 'this checkout'}"
        )
    fields = _class_fields(revision, source, name)
    if not any(fields.values()):
        fields["id"] = True  # Django's implicit automatic primary key
    return frozenset(fields)


class RetiredShapeWarning(UserWarning):
    """A reviewed shape only an older supported release still has."""


def _shapes_at(inventory, models, releases, older):
    """(problems, retired): every revision that is not a reviewed shape, every
    shape no supported release has, and every retired shape with the newest
    older release that has it.

    A shape the window (the seedable releases, main and this checkout) does not
    match is looked up at the older supported releases, newest first. A model
    an older release cannot read is no match there; a git failure is raised.
    """
    window = source_revisions() if releases is None else list(releases)
    if older is None:
        older = older_releases() if releases is None else []
    problems = []
    seen = {key: set() for key in models}
    for revision in [*window, None]:
        for key, (app, name) in models.items():
            actual = field_names(revision, app, name)
            shapes = [frozenset(names) for names in inventory[key].values()]
            if actual in shapes:
                seen[key].add(actual)
                continue
            nearest = min(shapes, key=lambda shape: len(shape ^ actual))
            problems.append(
                f"{revision or 'dev'} {key}: unreviewed {sorted(actual - nearest)}, "
                f"missing {sorted(nearest - actual)}"
            )
    retired = []
    cache = {}
    for key, (app, name) in models.items():
        for label, names in inventory[key].items():
            if frozenset(names) in seen[key]:
                continue
            for release in older:
                if (release, key) not in cache:
                    try:
                        cache[release, key] = field_names(release, app, name)
                    except GitReadError:
                        raise
                    except AssertionError:
                        cache[release, key] = None  # the model is not readable there
                if cache[release, key] == frozenset(names):
                    retired.append((key, label, release))
                    break
            else:
                problems.append((key, label))
    return problems, retired


def retired_shapes(inventory, models, releases=None, older=None):
    """[(model, label, newest older supported release with it)], for the log."""
    return _shapes_at(inventory, models, releases, older)[1]


def inventory_mismatches(
    inventory, models, releases=None, older=None, name="inventory"
):
    """Every release, main and checkout shape that is not reviewed, and every stale shape, in one list.

    A release, main and this checkout must each equal one reviewed shape exactly.
    The checkout need not equal the newest shape: a main or hotfix checkout can
    have a release's. A shape none of them has is retired when an older release
    at or above the upgrade floor has it: it never fails, and it is reported as
    a RetiredShapeWarning. A shape no supported release has is stale and fails.
    `name` is the inventory's own name, so the failure says what to delete.
    """
    problems, retired = _shapes_at(inventory, models, releases, older)
    for key, label, release in retired:
        warnings.warn(
            f"retired shape {name} {key} {label}: the newest supported release with "
            f"it is {release}; remove it with this model's next shape change",
            RetiredShapeWarning,
            stacklevel=2,
        )
    return [
        problem
        if isinstance(problem, str)
        else f"stale shape {name} {problem[0]} {problem[1]}: "
        "no supported release has it; delete it"
        for problem in problems
    ]
