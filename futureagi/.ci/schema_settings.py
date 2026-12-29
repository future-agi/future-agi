"""Whether a migrate forward from an ancestor's saved dump applies what a fresh one does.

Both saved-dump fallbacks use this: Backend CI's (fetch_migrated_db.py
--ancestor-of) and E2E CI's (e2e_db.py ancestor-keys). Each names its migrate
inputs by path; an ancestor qualifies when this commit's inputs are its own
plus added files under migrations/, and changed settings modules that build
the same schema settings (SCHEMA_SETTINGS) for the settings module that
migrate loads. A fresh migrate then applies the same files, the dump's first;
each workflow's control job compares the two. Fails closed: whatever it
cannot read or parse counts as a change.
"""

import ast
import builtins
import functools
import re
import subprocess

BACKEND = "futureagi/"
SETTINGS = "futureagi/tfc/settings/"
EE_LOADER = "futureagi/tfc/ee_loader.py"
EE_LOADER_MODULE = "tfc.ee_loader"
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


def _module_path(name):
    return EE_LOADER if name == EE_LOADER_MODULE else f"{SETTINGS}{name}.py"


def _module_package(name):
    return "tfc" if name == EE_LOADER_MODULE else "tfc.settings"


def _is_analyzed_settings_path(path):
    return (path.startswith(SETTINGS) and path.endswith(".py")) or path == EE_LOADER


def _settings_imports(node, package="tfc.settings"):
    """(analyzed module, None for all of it, or (its name, the name bound)).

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
            elif alias.name == EE_LOADER_MODULE:
                yield EE_LOADER_MODULE, None
        return
    if not isinstance(node, ast.ImportFrom):
        return
    # Relative to the current package: tfc.settings (level 1 -> tfc.settings,
    # level 2 -> tfc) or tfc (level 1 -> tfc).
    if package == "tfc":
        module = {0: "", 1: "tfc."}.get(node.level, "-")
    else:
        module = {0: "", 1: prefix + ".", 2: "tfc."}.get(node.level, "-")
    module += node.module or ""
    if module.startswith(prefix + "."):
        inner = module[len(prefix) + 1 :].split(".")[0]
    elif module.rstrip(".") == prefix:
        # `from tfc.settings import settings`: each name is a module.
        for alias in node.names:
            yield alias.name, None
        return
    elif module == EE_LOADER_MODULE:
        for alias in node.names:
            bound = alias.asname or alias.name
            yield EE_LOADER_MODULE, (ALL if alias.name == "*" else (alias.name, bound))
        return
    elif module.rstrip(".") == "tfc":
        for alias in node.names:
            if alias.name == "ee_loader":
                yield EE_LOADER_MODULE, None
            elif alias.name == "settings":
                yield "__init__", None
        return
    else:
        return
    for alias in node.names:
        bound = alias.asname or alias.name
        yield inner, (ALL if alias.name == "*" else (alias.name, bound))


def settings_slice(
    source, wanted, whole=False, read=frozenset(), package="tfc.settings"
):
    """The part of a settings module that builds the `wanted` names (or ALL).

    Returns (each top-level statement of that part, in order, as ast.dump
    text; what it imports from other settings modules: {module: the names,
    or ALL}; what it only reads through a star import: {module: the names}).
    A statement is in when it binds or changes in place a wanted name, an
    alias of one, a name the part reads or one in `read`, or can bind any
    name (a star import, globals().update(...)). A statement that reads a
    wanted name or an alias makes an alias of each name it binds:
    _d = DATABASES["default"]. A name in `read` is one the part reads, not an
    alias: as for any name the part reads, a change made through another
    name bound to its object (_e = EXTRA; _e.append(...)) is not followed.
    The control job's compare is what catches that. Naming a def, lambda or class changes what running it changes.
    Raises SyntaxError, ValueError or RecursionError when the file does not
    parse.

    With `whole`, the caller compares the module whole, so every statement is
    in. Then a star import wants from its module the aliases (the names whose
    objects this module's wanted names may be) and its __all__, and reads the
    other names this module reads anywhere. Without `whole`, a star import
    wants all of its module: the part could miss a statement that changes an
    object the two modules share.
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
            for name in list(reads & runs.keys()):
                if not runs[name][0] <= writes:
                    writes |= runs[name][0]
                    grew = True
                if not runs[name][1] <= reads:
                    reads |= runs[name][1]
                    grew = True
    facts = []
    for statement in body:
        nodes = _in_scope(statement)
        writes, top_reads = _writes(nodes), _reads(nodes)
        for name in list(top_reads & runs.keys()):
            top_reads |= runs[name][1]
        body_reads = set()
        for node in nodes:
            if isinstance(node, SCOPES):
                body_reads |= _function(node)[1]
        reads = top_reads | body_reads
        for name in reads & runs.keys():
            writes |= runs[name][0]
        held = set().union(*_held(nodes).values())
        facts.append((statement, writes - {ALL}, top_reads, reads, ALL in writes, held))
    everything = wanted == ALL
    names = set() if everything else set(wanted) | read
    # Names whose objects a wanted name may be: changing one changes it.
    aliases = set() if everything else set(wanted)
    kept = set(range(len(facts))) if everything or whole else set()
    grew = True
    while grew:
        grew = False
        for index, (_statement, writes, top_reads, reads, any_name, held) in enumerate(
            facts
        ):
            if not (index in kept or any_name or writes & names or top_reads & aliases):
                continue
            more = set(writes) if top_reads & aliases else set()
            if writes & aliases:
                more |= held
            if index not in kept or not (reads | more) <= names or not more <= aliases:
                kept.add(index)
                names |= reads | more
                aliases |= more
                grew = True
    imports, reads = {}, {}
    for index in sorted(kept):
        for node in ast.walk(facts[index][0]):
            for module, name in _settings_imports(node, package):
                if name is None or (name == ALL and not whole):
                    imports[module] = ALL
                elif name == ALL:
                    if imports.get(module) != ALL:
                        imports.setdefault(module, set()).update(aliases | {"__all__"})
                    reads.setdefault(module, set()).update(names - aliases)
                elif imports.get(module) != ALL and (everything or name[1] in names):
                    imports.setdefault(module, set()).add(name[0])
    return [ast.dump(facts[index][0]) for index in sorted(kept)], imports, reads


@functools.lru_cache(maxsize=256)
def _module_slice(root, entry, wanted, whole, read, package="tfc.settings"):
    """settings_slice of one blob; the ancestor walk meets the same ones again."""
    return settings_slice(_blob(root, entry), wanted, whole, read, package)


def _settings_change(root, base, head, settings, whole):
    """Why HEAD's settings modules may make another schema than base's, or None.

    Follows SCHEMA_SETTINGS from tfc/settings/<settings>.py through the
    imports between the settings modules (and tfc/ee_loader.py), and compares
    the part of each module that builds what is followed. The package's
    __init__.py, and each module in `whole`, count whole.
    """
    wanted = {settings: set(SCHEMA_SETTINGS), "__init__": ALL}
    # Per module, the names only read through a star import (settings_slice).
    read = {}
    slices = {}
    queue = list(wanted)
    while queue:
        name = queue.pop()
        path = _module_path(name)
        if path not in base and path not in head and name == "__init__":
            continue
        for side, entries in (("base", base), ("head", head)):
            if path not in entries:
                return f"{_path(path)}, read by the settings, is not in both commits"
            want = wanted[name]
            try:
                part, imports, reads = _module_slice(
                    str(root),
                    entries[path],
                    want if want == ALL else frozenset(want),
                    name in whole,
                    frozenset(read.get(name, ())),
                    _module_package(name),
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
            for module, names in reads.items():
                if module not in wanted or not names <= read.get(module, set()):
                    read[module] = read.get(module, set()) | names
                    wanted.setdefault(module, set())
                    queue.append(module)
    for name, want in wanted.items():
        path = _module_path(name)
        if base.get(path) == head.get(path):
            continue
        if (
            want == ALL
            or name in whole
            or slices[(name, "base")] != slices[(name, "head")]
        ):
            return f"{_path(path)} changes what builds the settings migrate reads"
    return None


def forward_only(root, base, head, settings, whole=frozenset()):
    """Why HEAD's inputs are not base's plus added migrations, or None.

    `base` and `head` map each migrate input's path to its ls-tree entry. A
    changed settings module (or tfc/ee_loader.py) is fine when the settings the
    migrate reads are built the same way (_settings_change) from `settings`,
    the module of tfc.settings the migrate loads; the modules in `whole` must
    not change.
    """
    changed = False
    for path, entry in base.items():
        if head.get(path) == entry:
            continue
        if _is_analyzed_settings_path(path) and path in head:
            changed = True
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
    if not changed:
        return None
    return _settings_change(root, base, head, settings, frozenset(whole))
