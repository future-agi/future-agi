#!/usr/bin/env python3
"""The E2E stacks' saved database dumps: their names, records and checks.

Every E2E leg boots a stack and migrates its Postgres from zero. One leg per
stack of a dev push migrates a scratch database with that stack's own image
and saves a dump of it (.ci/e2e-db-control.sh); this file names that dump by
what the migrate reads and checks a saved record before anything trusts it.
The dump itself is made, restored and compared by the backend's tool,
db_dump.py.

Each stack has its own dump, made by its own image under its own settings,
so a difference between the stacks is never a failure.

The dump is the database after `manage.py migrate` alone has applied every
migration and before it sends post_migrate (.ci/e2e_db_migrate.py): no
receiver's rows, no cache table, no seed command. So the key needs what the
migrations read and nothing the receivers read. It is a public artifact.
"""

import argparse
import ast
import builtins
import functools
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "db_dump", Path(__file__).with_name("db_dump.py")
)
db_dump = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(db_dump)

# Raise this to stop using every saved E2E dump.
VERSION = 1
BACKEND = "futureagi/"
# The backend key's list says what a migrate imports or opens; these entries
# of it are read by pytest only.
PYTEST_ONLY = frozenset({"pytest.ini", "conftest.py", ".ci/migrated_db.py"})
# The image the migrate runs in, this file, and the scripts that run the
# migrate.
IMAGE_FILES = frozenset(
    {
        "Dockerfile.oss",
        ".ci/e2e_db.py",
        ".ci/e2e-db-control.sh",
        ".ci/e2e_db_migrate.py",
    }
)
# What builds the backend image of both stacks: the bake file picks its variant
# and the folder is the E2E layer on top. Standalone's migrate also runs under
# that folder's settings (tfc.settings.e2e); Distributed's does not.
E2E_IMAGE = ("e2e/stack/docker-bake.hcl", "e2e/stack/backend/")
# Per stack: what names its Postgres image, builds its image on top of the
# backend's and holds the settings its migrate runs under. Whole files and
# folders: any edit misses, which costs one slow run.
STACKS = {
    "distributed": (
        *E2E_IMAGE,
        "docker-compose.distributed.yml",
        "e2e/stack/docker-compose.e2e.yml",
        "e2e/stack/e2e.env",
    ),
    "standalone": (
        *E2E_IMAGE,
        "docker-compose.yml",
        "e2e/stack/docker-compose.standalone-e2e.yml",
        "e2e/stack/standalone-e2e.env",
        "deploy/standalone/",
    ),
}
RECORD = ("dump.sql.gz", "preseed", "recipe")
# The repository variable that turns restoring on, per stack: a comma list of
# stack names. Unset, empty or naming no stack: every leg migrates from zero.
SWITCH = "E2E_DB_REUSE"
# A run restores only with a leg that still boots from zero (shard 2) and one
# that compares the dump with a fresh migrate (shard 3).
ZERO_SHARD = 2
CONTROL_SHARD = 3
SAFE_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")
SKIP_DIRS = frozenset({"node_modules", "site-packages", "__pycache__"})
# What a plain dump of one database, taken without owners and privileges,
# does not carry.
NOT_CARRIED = (
    ("a grant", r"\bGRANT\s+[\w, ]+\s+ON\s+[\w.\" ]+\s+TO\b"),
    ("a revoke", r"\bREVOKE\s+[\w, ]+\s+ON\s+[\w.\" ]+\s+FROM\b"),
    ("a role", r"\b(?:CREATE|ALTER|DROP)\s+(?:ROLE|USER)\b"),
    ("a database setting", r"\bALTER\s+(?:DATABASE|SYSTEM)\b"),
    ("an owner", r"\bOWNER\s+TO\b"),
)


def _say(text):
    sys.stdout.write(text + "\n")


def key_input(path, stack):
    """Whether a path of the repository is read by that stack's migrate."""
    if any(
        path.startswith(entry) if entry.endswith("/") else path == entry
        for entry in STACKS[stack]
    ):
        return True
    if not path.startswith(BACKEND):
        return False
    inner = path[len(BACKEND) :]
    return (
        "migrations" in inner.split("/")[:-1]
        or inner in IMAGE_FILES
        or inner in db_dump.KEY_FILES - PYTEST_ONLY
        or inner.startswith(db_dump.KEY_DIRS)
    )


def _key_entries(root, stack, rev):
    """A commit's migrate inputs for a stack: path -> its ls-tree entry, in order."""
    if stack not in STACKS:
        raise db_dump.DumpError(f"no E2E stack is called {stack!r}")
    listing = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-r", "-z", "--full-tree", rev],
        check=True,
        stdout=subprocess.PIPE,
        timeout=120,
    ).stdout
    entries = {}
    for entry in listing.split(b"\0"):
        path = entry.partition(b"\t")[2].decode("utf-8", "surrogateescape")
        if key_input(path, stack):
            entries[path] = entry
    return entries


def _entries_key(stack, entries):
    digest = hashlib.sha256(f"{VERSION}\0{stack}\0".encode())
    for entry in entries.values():
        digest.update(entry + b"\0")
    return f"e2e-migrated-db-v{VERSION}-{stack}-{digest.hexdigest()[:40]}"


def inputs_key(root, stack, rev="HEAD"):
    """The name a stack's saved dump is published under: its committed migrate inputs."""
    return _entries_key(stack, _key_entries(root, stack, rev))


# On a miss, a stack's legs may restore an ancestor's saved dump and let the
# boot's migrate apply the rest, when this commit's migrate inputs are the
# ancestor's plus added files under migrations/, and changed settings modules
# that build the same schema settings (SCHEMA_SETTINGS): a fresh migrate then
# applies the same files, the dump's first. Shard 3 compares the two.
# First-parent commits read, and distinct keys handed to the fetch, at most
# (the backend's fetch_migrated_db.py reads as many).
ANCESTOR_REVS = 20
ANCESTOR_KEYS = 3
# Both stacks' migrate imports tfc.settings.settings first: as itself, or from
# tfc.settings.e2e (e2e/stack/backend/settings_e2e.py, a key file of its own).
# The other settings modules it reads come from its imports. The package's
# test, openapi and xdist_isolation modules are pytest's and the API schema's.
SETTINGS = "futureagi/tfc/settings/"
# What Django's migrate reads from settings: the apps and migration modules it
# applies, the database, router and tablespaces it writes them to, and the
# swappable user model, key type and time zone the migrations resolve.
SCHEMA_SETTINGS = frozenset(
    {
        "INSTALLED_APPS",
        "MIGRATION_MODULES",
        "DATABASES",
        "DATABASE_ROUTERS",
        "DEFAULT_TABLESPACE",
        "DEFAULT_INDEX_TABLESPACE",
        "AUTH_USER_MODEL",
        "DEFAULT_AUTO_FIELD",
        "USE_TZ",
        "TIME_ZONE",
    }
)
# Methods that change a list, dict or set in place: INSTALLED_APPS.append(...).
MUTATORS = frozenset(
    {"append", "extend", "insert", "update", "setdefault", "pop", "popitem"}
    | {"remove", "clear", "add", "discard", "sort", "reverse"}
)
# Calls that can bind any module name: globals().update(...) and the like.
DYNAMIC = frozenset(
    {"globals", "locals", "vars", "exec", "eval", "setattr", "__import__"}
)
# Handing int or str to a call changes neither.
BUILTINS = frozenset(dir(builtins))
# Every name of a module: a star import, a dynamic write, or a whole module.
ALL = "*"
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _path(path):
    """A path fit for a log line; a pull request names its own files."""
    return (
        path
        if re.fullmatch(r"[\w./@+-]{1,200}", path)
        else "a path with other characters"
    )


def _blob(root, entry):
    sha = entry.partition(b"\t")[0].split()[2].decode()
    return subprocess.run(
        ["git", "-C", str(root), "cat-file", "blob", sha],
        check=True,
        stdout=subprocess.PIPE,
        timeout=60,
    ).stdout


def _base_name(node):
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Starred)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _in_scope(node):
    """What runs when the node runs: a def's or lambda's body only when called.

    A class body runs where it stands; a def's decorators and defaults too.
    """
    nodes = [node]
    for current in nodes:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = current.args
            nodes.extend([*args.defaults, *filter(None, args.kw_defaults)])
            nodes.extend(getattr(current, "decorator_list", ()))
        else:
            nodes.extend(ast.iter_child_nodes(current))
    return nodes


def _writes(nodes):
    """The names these nodes bind or change in place; ALL when any name can be."""
    names = set()
    for node in nodes:
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.Starred)):
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                names.add(_base_name(node))
            if isinstance(node, ast.Attribute) and (
                node.attr == "__dict__"
                or (node.attr == "modules" and _base_name(node) == "sys")
            ):
                # sys.modules[__name__].X = ..., or a __dict__: any name.
                names.add(ALL)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                names.add(ALL if name == "*" else name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, SCOPES[:3]):
            names.add(node.name)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping):
            names.add(node.rest)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in DYNAMIC:
                names.add(ALL)
            elif isinstance(func, ast.Attribute) and func.attr in MUTATORS:
                names.add(_base_name(func.value))
            # The callee may change what it is handed: validate(settings),
            # tune(DATABASES["default"]). Not a module's attribute: os.environ.
            for value in [*node.args, *(k.value for k in node.keywords)]:
                while isinstance(value, (ast.Subscript, ast.Starred)):
                    value = value.value
                if isinstance(value, ast.Name) and value.id not in BUILTINS:
                    names.add(value.id)
    names.discard(None)
    return names


def _reads(nodes):
    return {
        node.id
        for node in nodes
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }


def _binds(node):
    """Whether the node binds a name of the scope it is in (not changes one)."""
    if isinstance(node, (ast.Name, ast.Starred)):
        return isinstance(node.ctx, (ast.Store, ast.Del))
    return not isinstance(node, (ast.Attribute, ast.Subscript, ast.Call))


def _held(nodes):
    """{name bound: names whose objects its value may be}, for each assignment.

    Not a call's arguments or result, nor a module's attribute: os.environ.
    """
    held = {}
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            value = list(ast.walk(node.value))
            inside = {
                id(n)
                for v in value
                if isinstance(v, (ast.Call, ast.Attribute))
                for n in ast.walk(v)
            }
            names = _reads(n for n in value if id(n) not in inside)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for name in _writes(ast.walk(target)) - {ALL}:
                    held.setdefault(name, set()).update(names)
    return held


def _function(node):
    """(module names a def, lambda or class changes when run, module names it reads).

    Each scope's own arguments and bindings are its own; a class counts as if
    each of its methods ran. A local bound to a module object changes that
    object: x = INSTALLED_APPS; x.append(...).
    """
    scope = list(ast.iter_child_nodes(node))
    for current in scope:
        if not isinstance(current, SCOPES):
            scope.extend(ast.iter_child_nodes(current))
    declared = {name for n in scope if isinstance(n, ast.Global) for name in n.names}
    own = {n.arg for n in scope if isinstance(n, ast.arg)}
    own |= _writes(n for n in scope if _binds(n)) - {ALL}
    own -= declared
    writes, reads = _writes(scope) | declared, _reads(scope)
    for nested in scope:
        if isinstance(nested, SCOPES):
            inner = _function(nested)
            writes |= inner[0]
            reads |= inner[1]
    changed = _writes(n for n in scope if not _binds(n))
    for name, names in _held(scope).items():
        if name in changed & own:
            writes |= names
    return writes - own, reads - own


def _settings_imports(node):
    """(settings module, None for all of it, or (its name, the name bound)).

    The module is None for an import by a name computed at run time.
    """
    prefix = "tfc.settings"
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name in ("import_module", "__import__"):
            yield None, None
        return
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name.startswith(prefix + "."):
                yield alias.name[len(prefix) + 1 :].split(".")[0], None
        return
    if not isinstance(node, ast.ImportFrom):
        return
    # Relative to tfc.settings (level 1) or to tfc (level 2).
    module = {0: "", 1: prefix + ".", 2: "tfc."}.get(node.level, "-")
    module += node.module or ""
    if module.startswith(prefix + "."):
        inner = module[len(prefix) + 1 :].split(".")[0]
    elif module.rstrip(".") == prefix:
        # `from tfc.settings import settings`: each name is a module.
        for alias in node.names:
            yield alias.name, None
        return
    else:
        return
    for alias in node.names:
        bound = alias.asname or alias.name
        yield inner, (ALL if alias.name == "*" else (alias.name, bound))


def settings_slice(source, wanted):
    """The part of a settings module that builds the `wanted` names (or ALL).

    Returns (each top-level statement of that part, in order, as ast.dump
    text; what it imports from other settings modules: {module: the names,
    or ALL}). A statement is in when it binds or changes in place a wanted
    name, an alias of one, or a name the part reads, or can bind any name (a
    star import, globals().update(...)). A statement that reads a wanted name
    or an alias makes an alias of each name it binds: _d = DATABASES["default"].
    Naming a def, lambda or class changes what running it changes. Raises
    SyntaxError, ValueError or RecursionError when the file does not parse.
    """
    body = ast.parse(source).body
    runs = {}
    for statement in body:
        for node in _in_scope(statement):
            if isinstance(node, SCOPES[:3]):
                found = [(node.name, node)]
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Lambda):
                # _add = lambda: INSTALLED_APPS.append("x")
                found = [
                    (t.id, node.value) for t in node.targets if isinstance(t, ast.Name)
                ]
            else:
                continue
            for name, scope in found:
                writes, reads = _function(scope)
                old = runs.get(name, (set(), set()))
                runs[name] = (writes | old[0], reads | old[1])
    grew = True
    while grew:
        grew = False
        for writes, reads in runs.values():
            for name in reads & runs.keys():
                if not runs[name][0] <= writes:
                    writes |= runs[name][0]
                    grew = True
    facts = []
    for statement in body:
        nodes = _in_scope(statement)
        writes, reads = _writes(nodes), _reads(nodes)
        for node in nodes:
            if isinstance(node, SCOPES):
                reads |= _function(node)[1]
        for name in reads & runs.keys():
            writes |= runs[name][0]
        held = set().union(*_held(nodes).values())
        facts.append((statement, writes - {ALL}, reads, ALL in writes, held))
    everything = wanted == ALL
    names = set() if everything else set(wanted)
    # Names whose objects a wanted name may be: changing one changes it.
    aliases = set(names)
    kept = set(range(len(facts))) if everything else set()
    grew = True
    while grew:
        grew = False
        for index, (_statement, writes, reads, any_name, held) in enumerate(facts):
            if not (index in kept or any_name or writes & names or reads & aliases):
                continue
            more = set(writes) if reads & aliases else set()
            if writes & aliases:
                more |= held
            if index not in kept or not (reads | more) <= names or not more <= aliases:
                kept.add(index)
                names |= reads | more
                aliases |= more
                grew = True
    imports = {}
    for index in sorted(kept):
        for node in ast.walk(facts[index][0]):
            for module, name in _settings_imports(node):
                if name is None or name == ALL:
                    imports[module] = ALL
                elif imports.get(module) != ALL and (everything or name[1] in names):
                    imports.setdefault(module, set()).add(name[0])
    return [ast.dump(facts[index][0]) for index in sorted(kept)], imports


@functools.lru_cache(maxsize=256)
def _module_slice(root, entry, wanted):
    """settings_slice of one blob; the ancestor walk meets the same ones again."""
    return settings_slice(_blob(root, entry), wanted)


def _settings_change(root, base, head):
    """Why HEAD's settings modules may make another schema than base's, or None.

    Follows SCHEMA_SETTINGS from tfc/settings/settings.py through the imports
    between the settings modules, and compares the part of each module that
    builds what is followed. The package's __init__.py counts whole.
    """
    wanted = {"settings": set(SCHEMA_SETTINGS), "__init__": ALL}
    slices = {}
    queue = list(wanted)
    while queue:
        name = queue.pop()
        path = f"{SETTINGS}{name}.py"
        if path not in base and path not in head and name == "__init__":
            continue
        for side, entries in (("base", base), ("head", head)):
            if path not in entries:
                return f"{_path(path)}, read by the settings, is not in both commits"
            want = wanted[name]
            try:
                part, imports = _module_slice(
                    str(root), entries[path], want if want == ALL else frozenset(want)
                )
            except (SyntaxError, ValueError, RecursionError):
                return f"{_path(path)} does not parse"
            slices[(name, side)] = part
            if None in imports:
                return f"{_path(path)} imports a module named at run time"
            for module, names in imports.items():
                before = wanted.get(module, set())
                after = ALL if ALL in (before, names) else before | names
                if module not in wanted or after != before:
                    wanted[module] = after
                    queue.append(module)
    for name, want in wanted.items():
        path = f"{SETTINGS}{name}.py"
        if base.get(path) == head.get(path):
            continue
        if want == ALL or slices[(name, "base")] != slices[(name, "head")]:
            return f"{_path(path)} changes what builds the settings migrate reads"
    return None


def _forward_only(root, base, head):
    """Why HEAD's inputs are not base's plus added migrations, or None.

    A changed settings module is fine when the settings the migrate reads are
    built the same way (_settings_change).
    """
    settings = False
    for path, entry in base.items():
        if head.get(path) == entry:
            continue
        if path.startswith(SETTINGS) and path.endswith(".py") and path in head:
            settings = True
            continue
        return f"{_path(path)} is changed or deleted"
    for path in sorted(head.keys() - base.keys()):
        inner = path[len(BACKEND) :].split("/")[:-1]
        if not path.startswith(BACKEND) or "migrations" not in inner:
            return f"{_path(path)} is added outside a migrations folder"
        # A migration that must run before one the dump holds cannot be
        # applied after it: Django refuses that history, and the boot fails.
        if b"run_before" in _blob(root, head[path]):
            return f"{_path(path)} sets run_before"
    return _settings_change(root, base, head) if settings else None


def ancestor_keys(root, stack, start):
    """The keys of `start` and its first parents HEAD migrates forward from.

    That is, HEAD only adds migrations to their inputs, or changes settings
    modules but not the settings the migrate reads (_forward_only). Newest
    first; stops at the first commit whose inputs HEAD changes in any other
    way, and raises with that reason when no key is found. Never HEAD's
    own key: that one already missed.
    """
    head = _key_entries(root, stack, "HEAD")
    seen = {_entries_key(stack, head)}
    revs = subprocess.run(
        ["git", "-C", str(root), "rev-list", "--first-parent"]
        + [f"--max-count={ANCESTOR_REVS}", start, "--"],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=60,
    ).stdout.split()
    keys = []
    why = f"{len(revs)} commits read, all with this commit's own key"
    for rev in revs:
        entries = _key_entries(root, stack, rev)
        changed = _forward_only(root, entries, head)
        if changed:
            why = f"against commit {rev[:12]}, {changed}"
            break
        key = _entries_key(stack, entries)
        if key not in seen:
            seen.add(key)
            keys.append(key)
            if len(keys) == ANCESTOR_KEYS:
                break
    if not keys:
        raise db_dump.DumpError(f"no ancestor to migrate forward from: {why}")
    return keys


def recipe(key, server_version_num):
    """The key plus the Postgres that made the dump (`SHOW server_version_num`).

    The key is taken from files before any Postgres runs; the server version
    is what actually ran.
    """
    if not re.fullmatch(r"\d{5,6}", server_version_num):
        raise db_dump.DumpError("the Postgres server version is not a version number")
    return f"{key}-pg{server_version_num}"


def _checksums(directory):
    return "".join(
        f"{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}\n"
        for name in RECORD
    )


def write_record(out, dump, preseed, saved_recipe):
    """The four files of a saved dump, in the backend record's layout."""
    out = Path(out)
    shutil.copyfile(dump, out / "dump.sql.gz")
    (out / "preseed").write_text(preseed + "\n")
    (out / "recipe").write_text(saved_recipe + "\n")
    (out / "checksums").write_text(_checksums(out))


def verify(directory, key):
    """The recipe of an intact record saved under `key`, or raise."""
    directory = Path(directory)
    entries = sorted(directory.iterdir()) if directory.is_dir() else []
    if sorted(p.name for p in entries) != sorted((*RECORD, "checksums")) or not all(
        p.is_file() and not p.is_symlink() for p in entries
    ):
        raise db_dump.DumpError("the saved dump is not exactly its four files")
    if (directory / "checksums").read_text() != _checksums(directory):
        raise db_dump.DumpError("the saved dump does not match its checksums")
    if not re.fullmatch(r"[0-9a-f]{64}\n", (directory / "preseed").read_text()):
        raise db_dump.DumpError("the saved dump's row digest is not a digest")
    saved = (directory / "recipe").read_text().removesuffix("\n")
    if not re.fullmatch(re.escape(key) + r"-pg\d{5,6}", saved):
        raise db_dump.DumpError("the saved dump is for other migrate inputs")
    return saved


def _sections(path):
    """The comparable lines of a dump, by table; the rest under "(schema)"."""
    sections = {"(schema)": []}
    table = None
    for line in db_dump.normalise(db_dump.read_dump(path)):
        if table is not None:
            if line == "\\.":
                table = None
            else:
                sections[table].append(line)
        elif line.startswith("COPY ") and line.endswith(" FROM stdin;"):
            table = line.split(" ", 2)[1]
            sections["(schema)"].append(line)
            sections.setdefault(table, [])
        else:
            sections["(schema)"].append(line)
    return sections


def differing(first, second):
    """Where two dumps differ: table names, or "(schema)". Never a value."""
    one, two = _sections(first), _sections(second)
    return sorted(
        name for name in one.keys() | two.keys() if one.get(name) != two.get(name)
    )


def not_carried(root):
    """(migration file, what) for each statement a restored dump would lack."""
    found = []
    for folder, dirs, files in os.walk(root):
        # Installed packages bring migrations of their own; Django's and the
        # other libraries' are not this repository's to judge.
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS
        )
        if Path(folder).name != "migrations":
            continue
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            path = Path(folder) / name
            text = path.read_text(encoding="utf-8", errors="replace")
            for what, pattern in NOT_CARRIED:
                if re.search(pattern, text, re.IGNORECASE):
                    found.append((path, what))
    return found


CONNECT = re.compile(r"\bpost_migrate\s*\.\s*connect\(\s*([\w.]+)")
DECORATED = re.compile(
    r"@receiver\(\s*(?:[\w.]+\.)?post_migrate\b[^)]*\)\s*\n\s*def\s+(\w+)"
)


def post_migrate_receivers(root):
    """(file, receiver) for each post_migrate receiver this repository connects.

    The dump stops before post_migrate, so a restoring leg gets these rows
    only from its own boot's migrate, which applies nothing. A receiver must
    do its work then too. Test files are not searched.
    """
    root = Path(root)
    found = set()
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".") and d not in SKIP_DIRS and d != "tests"
        )
        for name in files:
            if not name.endswith(".py") or name.startswith("test_"):
                continue
            path = Path(folder) / name
            text = path.read_text(encoding="utf-8", errors="replace")
            for match in (*CONNECT.finditer(text), *DECORATED.finditer(text)):
                found.add((path.relative_to(root).as_posix(), match.group(1)))
    return sorted(found)


def read_switch(value):
    """(the stacks and consumers the switch names, the other names), each once, in order."""
    named, unknown = [], []
    for name in (value or "").split(","):
        name = name.strip()
        if not name:
            continue
        target = named if name in STACKS or name in CONSUMERS else unknown
        if name not in target:
            target.append(name)
    return named, unknown


def _shown(name):
    return repr(name) if SAFE_NAME.fullmatch(name) else "a name with other characters"


# Stacks whose restore needs a bridge in e2e-db-restore.sh for an effect a
# migration makes outside Postgres: the text that is the bridge. Distributed:
# tracer 0093 registers the eval-task search attributes in Temporal, and the
# stack refuses that migration's own command outside migrate. Bridged by CI
# until the stack's start-up registers them; the product change that does it
# deletes the bridge and this entry.
BRIDGES = {"distributed": "temporal operator search-attribute"}
# In this commit's restore step when its legs can restore a dump saved under
# another key than their own, and let the boot's migrate apply the rest.
FORWARD = "DUMP_KEY"
# Stacks with no dump of their own that restore another stack's, and let the
# boot's migrate apply what they add. Error Feed runs the Distributed
# topology, image and settings; its licence adds ee.falcon_ai to
# INSTALLED_APPS (tfc/ee_loader.py). Every leg restores; its db control job
# compares that with a fresh migrate.
CONSUMERS = {"error-feed": "distributed"}
SEARCH_ATTRIBUTES = "tfc/temporal/eval_tasks/search_attributes.py"


def search_attributes(path):
    """The eval-task search attributes a product file defines: [(name, type)].

    Every `SearchAttributeKey.for_<type>("<name>")` call in the file. The
    bridge can create Keyword attributes only, so anything else, or a name
    that is not a plain string, is an error, and so is a file with none.
    """
    found = []
    for node in ast.walk(ast.parse(Path(path).read_text(), str(path))):
        func = node.func if isinstance(node, ast.Call) else None
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "SearchAttributeKey"
        ):
            continue
        args = node.args
        if (
            func.attr != "for_keyword"
            or len(args) != 1
            or node.keywords
            or not isinstance(args[0], ast.Constant)
            or not isinstance(args[0].value, str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", args[0].value)
        ):
            raise ValueError(
                f"{path}:{node.lineno}: the bridge creates Keyword search "
                f"attributes named by a plain string only, not SearchAttributeKey.{func.attr}(...)"
            )
        found.append((args[0].value, "Keyword"))
    if not found:
        raise ValueError(f"{path}: no search attributes found")
    return found


def plan(switch, totals, db, bridged=None, forward=False):
    """What each stack's legs do with the saved dump in this run.

    `totals` gives each stack's leg count, `db` each stack's key, whether a
    saved dump was found and, for an ancestor's dump, the key it was saved
    under (`dump`). `bridged` names the stacks whose bridge (BRIDGES) is in
    this commit's restore step, `forward` whether that step can restore a
    dump saved under another key (FORWARD). Returns (lines to print,
    {name: {key, found, restore[, dump]}}), one entry per stack and per
    consumer (CONSUMERS). A stack restores only when the switch names it, a
    dump was found, it has a zero leg and a control leg, and any bridge it
    needs is there; a consumer, when its source stack's dump was found.
    """
    bridged = set(bridged or ())
    named, unknown = read_switch(switch)
    if not named and not unknown:
        lines = [f"{SWITCH} is not set or names nothing: every leg migrates from zero."]
    elif SAFE_NAME.fullmatch(switch.replace(",", "").replace(" ", "")):
        lines = [f"{SWITCH} is {switch.strip()!r}."]
    else:
        lines = [f"{SWITCH} is set, with characters a stack name never has."]
    for name in unknown:
        lines.append(
            f"::warning title=E2E database reuse::{SWITCH} names {_shown(name)}, "
            f"which is no E2E stack ({', '.join([*STACKS, *CONSUMERS])}). It is ignored."
        )
    result = {}
    cannot_forward = (
        "migrates from zero: this commit's restore step cannot restore a dump "
        "saved under another key"
    )
    no_bridge = (
        "migrates from zero: this commit's restore step cannot add "
        "Temporal's eval-task search attributes (migration tracer 0093)"
    )
    for stack, total in totals.items():
        entry = db.get(stack) or {}
        found = entry.get("found") is True
        ancestor = found and entry.get("dump", entry.get("key")) != entry.get("key")
        if stack not in named:
            restore, why = False, f"migrates from zero: {SWITCH} does not name it"
        elif not found:
            restore, why = False, "migrates from zero: no saved dump for this commit"
        elif ancestor and not forward:
            restore, why = False, cannot_forward
        elif stack in BRIDGES and stack not in bridged:
            restore, why = False, no_bridge
        elif total < CONTROL_SHARD:
            restore, why = (
                False,
                f"migrates from zero: {total} legs, and restoring needs a zero leg "
                f"and a control leg (shards {ZERO_SHARD} and {CONTROL_SHARD})",
            )
        elif ancestor:
            restore, why = (
                True,
                f"restores an ancestor's saved dump on every leg but shard "
                f"{ZERO_SHARD} (boots from zero), and each boot migrates it "
                f"forward; shard {CONTROL_SHARD} compares that with a fresh migrate",
            )
        else:
            restore, why = (
                True,
                f"restores the saved dump on every leg but shard {ZERO_SHARD} "
                f"(boots from zero); shard {CONTROL_SHARD} compares it with a fresh migrate",
            )
        lines.append(f"{stack}: {why}.")
        result[stack] = {
            "key": entry.get("key", ""),
            "found": found,
            "restore": restore,
        }
        if ancestor:
            result[stack]["dump"] = entry["dump"]
    for consumer, source in CONSUMERS.items():
        entry = result.get(source) or {}
        found = entry.get("found") is True
        if consumer not in named:
            restore, why = False, f"migrates from zero: {SWITCH} does not name it"
        elif not found:
            restore, why = False, f"migrates from zero: no saved {source} dump"
        elif not forward:
            restore, why = False, cannot_forward
        elif source in BRIDGES and source not in bridged:
            restore, why = False, no_bridge
        else:
            restore, why = (
                True,
                f"restores the saved {source} dump on every leg, and each boot "
                f"migrates it forward; its db control job compares that with a "
                f"fresh migrate",
            )
        lines.append(f"{consumer}: {why}.")
        result[consumer] = {
            "key": entry.get("key", ""),
            "found": found,
            "restore": restore,
        }
        if "dump" in entry:
            result[consumer]["dump"] = entry["dump"]
    return lines, result


RESULT_DIR = re.compile(
    r"db-reuse-(?P<stack>[a-z]+)-(?P<shard>\d+)-attempt-(?P<attempt>\d+)"
)
RESULT_FILE = "e2e-db-result"


def summary(directory, stack, total):
    """A table of what each leg of a restoring run did with the saved dump.

    `directory` holds one folder per leg and attempt, as download-artifact
    writes them (db-reuse-<stack>-<shard>-attempt-<n>/e2e-db-result). The
    last attempt of each shard counts. The file's first line is the restore
    step's result; a later `suite: <job status>` line, the leg's outcome.
    """
    last = {}
    for folder in sorted(Path(directory).iterdir()) if Path(directory).is_dir() else []:
        match = RESULT_DIR.fullmatch(folder.name)
        if not match or match["stack"] != stack:
            continue
        shard, attempt = int(match["shard"]), int(match["attempt"])
        if attempt >= last.get(shard, (0, ""))[0]:
            text = (
                (folder / RESULT_FILE).read_text()
                if (folder / RESULT_FILE).is_file()
                else ""
            )
            lines_ = text.strip().splitlines()
            outcome = next(
                (x.split(":", 1)[1].strip() for x in lines_ if x.startswith("suite:")),
                "",
            )
            last[shard] = (attempt, lines_[0] if lines_ else "", outcome)
    counts = {kind: [] for kind in ROLES}
    reasons = []
    failed = []
    for shard in range(1, total + 1):
        _attempt, result, outcome = last.get(shard, (0, "", ""))
        kind = next(
            (k for k in ROLES if k != "no result" and result.startswith(k)),
            "no result",
        )
        counts[kind].append(shard)
        if kind in ("fell back", "could not be undone", "miss"):
            reasons.append(f"- shard {shard}: {result}")
        if outcome == "failure":
            failed.append((shard, kind))
    lines = [
        f"### Saved database, {stack}",
        "",
        "| Legs | Count | Shards |",
        "|---|---|---|",
    ]
    for kind, shards in counts.items():
        if shards or kind not in ("no result", "could not be undone"):
            lines.append(
                f"| {kind} | {len(shards)} | {', '.join(map(str, shards)) or '-'} |"
            )
    lines += [""] + reasons if reasons else []
    if failed:
        lines += ["", "Failed legs:"]
        lines += [f"- shard {shard}: {ROLES[kind](shard)}" for shard, kind in failed]
    if any(kind == "restored" for _shard, kind in failed):
        lines += ["", RESTORED_FAILED]
    return "\n".join(lines)


ROLES = {
    "restored": lambda shard: (
        "restored the saved dump"
        + (", and compared it with a fresh migrate" if shard == CONTROL_SHARD else "")
    ),
    "fell back": lambda shard: "migrated from zero after its restore fell back",
    "could not be undone": lambda shard: (
        "stopped before its boot: its restore could not be undone"
    ),
    "miss": lambda shard: "migrated from zero: the dump was not for its Postgres",
    "zero": lambda shard: "migrated from zero, by design",
    "no result": lambda shard: (
        "no database result (it stopped before or during the restore)"
    ),
}
# Not "likely": most legs restore, so an ordinary failure looks the same.
RESTORED_FAILED = (
    "A leg that restored the saved dump failed. A restored database that lacks "
    "something the stack needs is possible: the dump holds only Postgres, and "
    "the boot's migrate applies nothing on it. To tell: take this stack out of "
    "the E2E_DB_REUSE repository variable (or clear it), then re-run all jobs "
    "of this run. Every leg then migrates from zero. If the same tests pass, "
    "the saved database is the cause; if they fail the same way, it is not."
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("key")
    sub.add_argument("stack")
    sub.add_argument("--root", default=str(db_dump.ROOT))
    sub = commands.add_parser("recipe")
    sub.add_argument("key")
    sub.add_argument("server_version_num")
    sub = commands.add_parser("verify")
    sub.add_argument("directory")
    sub.add_argument("key")
    sub = commands.add_parser("differing")
    sub.add_argument("first")
    sub.add_argument("second")
    sub = commands.add_parser("record")
    for name in ("out", "dump", "preseed", "recipe"):
        sub.add_argument(name)
    sub = commands.add_parser("summary")
    sub.add_argument("directory")
    sub.add_argument("stack")
    sub.add_argument("total", type=int)
    sub = commands.add_parser("named")
    sub.add_argument("switch")
    sub = commands.add_parser("plan")
    sub.add_argument("switch")
    sub.add_argument("totals", help="JSON: {stack: leg count}")
    sub.add_argument("db", help="JSON: {stack: {key, found}}")
    sub.add_argument("out", help="file for the JSON result")
    sub.add_argument(
        "--restore-script",
        help="the restore step the legs run: which stacks' bridges it holds",
    )
    sub = commands.add_parser("ancestor-keys")
    sub.add_argument("stack")
    sub.add_argument("start", help="the commit whose first parents are read")
    sub.add_argument("--root", default=str(db_dump.ROOT))
    sub = commands.add_parser("search-attributes")
    sub.add_argument("file")
    args = parser.parse_args(argv)
    try:
        if args.command == "key":
            _say(inputs_key(args.root, args.stack))
        elif args.command == "recipe":
            _say(recipe(args.key, args.server_version_num))
        elif args.command == "verify":
            _say(verify(args.directory, args.key))
        elif args.command == "differing":
            for name in differing(args.first, args.second):
                _say(name)
        elif args.command == "summary":
            _say(summary(args.directory, args.stack, args.total))
        elif args.command == "named":
            # The stacks whose dumps this run fetches: a consumer's source too.
            names = [CONSUMERS.get(name, name) for name in read_switch(args.switch)[0]]
            _say(" ".join(dict.fromkeys(names)))
        elif args.command == "ancestor-keys":
            try:
                keys = ancestor_keys(args.root, args.stack, args.start)
            except (
                db_dump.DumpError,
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
                OSError,
            ) as exc:
                # A miss, not an error: the legs migrate from zero.
                why = (
                    str(exc)
                    if isinstance(exc, db_dump.DumpError)
                    else f"could not read the history ({type(exc).__name__})"
                )
                _say(f"dump-fallback: {args.stack}: {why}; migrating from zero")
                return 1
            for key in keys:
                _say(key)
        elif args.command == "search-attributes":
            _say(" ".join(name for name, _type in search_attributes(args.file)))
        elif args.command == "plan":
            script = (
                Path(args.restore_script).read_text() if args.restore_script else ""
            )
            bridged = {s for s, text in BRIDGES.items() if text in script}
            lines, result = plan(
                args.switch,
                json.loads(args.totals),
                json.loads(args.db),
                bridged,
                FORWARD in script,
            )
            for line in lines:
                _say(line)
            Path(args.out).write_text(json.dumps(result, separators=(",", ":")))
        else:
            write_record(args.out, args.dump, args.preseed, args.recipe)
    except (
        db_dump.DumpError,
        OSError,
        subprocess.CalledProcessError,
        ValueError,
        AttributeError,
        SyntaxError,
    ) as exc:
        _say(f"::error title=E2E database dump::{exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
