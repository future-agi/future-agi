#!/usr/bin/env python3
"""Honest-mistake PR checks for the supported unattended Standalone upgrade layout.

Host/static code uses Python 3.9+ stdlib only. --django runs in the backend's
locked environment, never on a customer installation. No database is mutated.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import fnmatch
import functools
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
DATA = Path("deploy/update")
SAFE_PATTERNS = "add a nullable column, backfill in batches, add the index in its own migration"
RISK_CLASSES = {"type_change", "not_null", "volatile_default", "index", "constraint",
                "data_migration", "table_rewrite", "raw_sql_rewrite", "raw_sql_mutation", "raw_sql_change"}
DOMAINS = {"postgres_app", "trajectdb", "pg_mirror", "object_store", "temporal", "shared_files"}
# Schema/mutation SQL outside Django migrations, PostgreSQL and TrajectDB alike: where it is
# looked for, and the human review of every change to it.
SQL_SOURCES = DATA / "raw-sql-sources.json"
SQL_REVIEWS = DATA / "raw-sql-change-reviews.json"
# The review register up to the last ClickHouse release. Read from git history only, so that a
# comparison of two releases across the TrajectDB crossing still finds the older reviews.
LEGACY_SQL_REVIEWS = "deploy/update/clickhouse-change-reviews.json"
# Sentinel names that stand in for a reviewer instead of naming one (any case;
# anything starting with PENDING is one too).
PLACEHOLDER_REVIEWERS = {"TBD", "TODO", "OWNER", "REVIEWER", "NONE", "NA", "N-A",
                         "UNKNOWN", "PLACEHOLDER", "XXX", "SOMEONE",
                         "REVIEWER-LOGIN", "GITHUB-LOGIN"}  # the docs' examples


class GateError(ValueError):
    pass


def require(condition, message, update):
    if not condition:
        raise GateError(f"{message}; update {update}")


def document(path):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, f"{path}: duplicate key {key}", str(path))
            result[key] = value
        return result
    return json.loads(Path(path).read_text(), object_pairs_hook=pairs)


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, timeout=60)


def changed_paths(root, base, head=None):
    """Triple-dot PR comparison, plus untracked files for the developer's tree."""
    git(root, "rev-parse", "--verify", base + "^{commit}")
    start = git(root, "merge-base", base, head or "HEAD").strip()
    args = ["diff", "--name-status", "--no-renames", start]
    if head:
        args.append(head)
    result = []
    for line in git(root, *args, "--").splitlines():
        status, path = line.split("\t", 1)
        result.append((status, path))
    if head is None:
        result += [("A", p) for p in git(root, "ls-files", "--others", "--exclude-standard").splitlines()]
    return result


def migration_path(path):
    p = Path(path)
    return p.suffix == ".py" and p.parent.name == "migrations" and p.stem != "__init__"


def registry_tables(registry, database):
    require(registry.get("schema_version") == 1, "unsupported table registry schema", DATA / "high-volume-tables.json")
    rows = registry.get("tables", [])
    keys = [(row["database"], row["table"]) for row in rows]
    require(len(keys) == len(set(keys)) and all(row.get("reason") and row.get("source") for row in rows),
            "duplicate tables or missing table rationale/source", DATA / "high-volume-tables.json")
    return {r["table"] for r in rows if r["database"] == database}


def compose_model(root):
    """Compose is the YAML parser; config is daemon-free, all profiles included.

    Ignore the developer's shell/.env overrides: this is the shipped default
    layout, not qualification of a particular customer's retained installation.
    """
    command = ["docker", "compose"]
    if shutil.which("docker-compose"):
        command = ["docker-compose"]
    env = {key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONTEXT", "DOCKER_CONFIG") if key in os.environ}
    env["COMPOSE_PROJECT_NAME"] = "futureagi"
    if env.get("DOCKER_CONTEXT"):
        command += ["--context", env["DOCKER_CONTEXT"]]
    command += ["--env-file", os.devnull, "-f", str(root / "docker-compose.yml"),
                "--profile", "*", "config", "--no-path-resolution", "--no-env-resolution", "--format", "json"]
    try:
        return json.loads(subprocess.check_output(command, env=env, text=True, stderr=subprocess.PIPE, timeout=60))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise GateError("docker-compose.yml: cannot render the all-profile default model; "
                        "update/install Docker Compose >=2.30 (config --no-env-resolution), or pass --compose-model JSON") from exc


def layout_projection(model):
    result = {"services": {}, "volumes": {}}
    require(not any(model.get(key) for key in ("configs", "secrets", "include")),
            "docker-compose.yml: unqualified config/secret/include mounts", DATA / "automatic-layout.json and backup coverage together")
    for name, service in model.get("services", {}).items():
        require(not any(service.get(k) for k in ("volumes_from", "configs", "secrets")),
                f"docker-compose.yml {name}: unqualified indirect/temporary mount", DATA / "automatic-layout.json and backup coverage together")
        tmpfs = service.get("tmpfs") or []
        tmpfs = [tmpfs] if isinstance(tmpfs, str) else tmpfs
        require(isinstance(tmpfs, list) and all(isinstance(t, str) and t.startswith("/") for t in tmpfs),
                f"docker-compose.yml {name}: unsupported tmpfs entry", DATA / "automatic-layout.json and backup coverage together")
        tmpfs_targets = sorted(t.split(":", 1)[0] for t in tmpfs)
        require(len(set(tmpfs_targets)) == len(tmpfs_targets),
                f"docker-compose.yml {name}: duplicate tmpfs target", DATA / "automatic-layout.json and backup coverage together")
        require(not service.get("deploy", {}).get("restart_policy"),
                f"docker-compose.yml {name}: deploy.restart_policy is unsupported", "docker-compose.yml (restart: unless-stopped or 'no')")
        restart = service.get("restart", "no")
        require(restart in ("unless-stopped", "no"), f"docker-compose.yml {name}: restart {restart!r} is unsafe",
                "docker-compose.yml (restart: unless-stopped or 'no') and deploy/update/automatic-layout.json")
        mounts = []
        for mount in service.get("volumes", []):
            require(isinstance(mount, dict) and mount.get("source") and mount.get("type") in ("bind", "volume"),
                    f"docker-compose.yml {name}: anonymous/unsupported mount {mount!r}", DATA / "automatic-layout.json and backup coverage together")
            projected = {k: mount.get(k, False) if k == "read_only" else mount[k]
                         for k in ("type", "source", "target", "read_only")}
            extra = {k: v for k, v in mount.items() if k not in projected}
            if extra.get("bind") in ({}, {"create_host_path": True}):
                extra.pop("bind", None)  # Compose's defaults for short bind syntax.
            if not extra.get("volume"):
                extra.pop("volume", None)
            projected.update(extra)
            mounts.append(projected)
            require(not mount.get("volume", {}).get("subpath") and not mount.get("volume", {}).get("nocopy"),
                    f"docker-compose.yml {name}: unsupported volume options", DATA / "automatic-layout.json and backup coverage together")
        result["services"][name] = {"profiles": sorted(service.get("profiles", [])), "restart": restart,
                                     "mounts": sorted(mounts, key=lambda m: m["target"])}
        if tmpfs_targets:
            result["services"][name]["tmpfs"] = tmpfs_targets
    for name, volume in model.get("volumes", {}).items():
        # Compose synthesizes the default physical name; an explicit nondefault
        # name, external volume, driver or options must change the contract.
        result["volumes"][name] = {k: v for k, v in (volume or {}).items()
                                     if not (k == "name" and v == "futureagi_" + name)}
    return result


def check_layout(model, contract):
    update = "deploy/update/automatic-layout.json and backup coverage together"
    require(contract.get("schema_version") == 1, "unsupported automatic layout schema", update)
    actual = layout_projection(model)
    for key in ("services", "volumes"):
        require(actual[key] == contract.get(key), f"docker-compose.yml: {key} differ from reviewed automatic layout", update)
    require(contract.get("automatic_profiles") == [], "only base Standalone is qualified", update)
    # Known services and volumes that automatic updates do not cover yet, each by name with
    # a reason. The updater refuses an install that runs one; everything else stays covered.
    unsupported = contract.get("automatic_unsupported")
    require(isinstance(unsupported, dict) and set(unsupported) == {"services", "volumes"},
            "automatic_unsupported must list services and volumes by name", update)
    for kind in ("services", "volumes"):
        rows = unsupported[kind]
        require(isinstance(rows, dict) and all(isinstance(r, str) and r.strip() for r in rows.values()),
                f"automatic_unsupported {kind}: every entry needs a reason", update)
        require(set(rows) <= set(actual[kind]), f"automatic_unsupported {kind}: names one that Compose does not define", update)
    unsupported_volumes = set(unsupported["volumes"])
    coverage = contract.get("backup_coverage", {})
    require(set(coverage) == set(actual["volumes"]) - unsupported_volumes,
            "named volume missing/extraneous backup coverage", update)
    covered = set()
    for name, row in coverage.items():
        require(row.get("method") == "cold_archive" and row.get("domains") and
                set(row["domains"]) <= DOMAINS and row.get("restore") == "same_named_volume",
                f"volume {name}: unsupported or incomplete backup/restore coverage", update)
        covered.update(row["domains"])
    require(covered == DOMAINS, "persistent logical domains not completely covered", update)
    storage = contract.get("service_storage", {})
    require(set(storage) == set(actual["services"]), "service added/removed without backup/ephemeral-state coverage", update)
    for name, entry in actual["services"].items():
        volumes = {m["source"] for m in entry["mounts"] if m["type"] == "volume"}
        require(set(storage[name].get("volumes", [])) == volumes and
                storage[name].get("ephemeral") is (not bool(volumes)) and storage[name].get("reason"),
                f"service {name}: storage coverage disagrees with Compose", update)
        require(not set(entry.get("tmpfs", [])) & {m["target"] for m in entry["mounts"]},
                f"service {name}: a tmpfs target is also a mount target", update)
    binds = {f"{service}:{m['target']}" for service, entry in actual["services"].items()
             for m in entry["mounts"] if m["type"] == "bind"}
    require(set(contract.get("bind_coverage", {})) == binds, "bind backup coverage does not match Compose", update)
    for name, row in contract.get("bind_coverage", {}).items():
        require(row.get("method") in ("saved_private_config", "retained_deployment", "empty_device") and row.get("reason"),
                f"bind {name}: missing coverage reason/method", update)
    for name, entry in actual["services"].items():
        for mount in entry["mounts"]:
            if mount["type"] != "volume":
                continue
            if mount["source"] in unsupported_volumes:
                require(name in unsupported["services"],
                        f"service {name}: mounts {mount['source']}, which automatic updates do not cover", update)
            else:
                require(mount["source"] in coverage, f"service {name}: unknown named volume {mount['source']}", update)


def reference_default(raw):
    """Parse schema-1's string or inline setup/string table on Python 3.9.

    This is deliberately bounded metadata, not a permissive TOML approximation:
    unsupported values or trailing data fail closed rather than become defaults.
    Quoted group keys (e.g. "S D") and TOML literal strings are supported.
    """
    string = r'''"(?:[^"\\]|\\.)*"|'[^']*' '''.strip()
    update = "deploy/env-reference.toml (single-line string or per-setup string defaults)"

    def decode(token):
        return token[1:-1] if token.startswith("'") else json.loads(token)

    raw = raw.strip()
    scalar = re.fullmatch(r"(" + string + r")\s*(?:#.*)?", raw)
    if scalar:
        return decode(scalar[1])
    table = re.fullmatch(r"\{(.*)\}\s*(?:#.*)?", raw)
    require(table is not None, "env reference has an unsupported default value", update)
    rest, result = table[1].strip(), {}
    while rest:
        entry = re.match(r"(" + string + r"|[A-Za-z_][A-Za-z_0-9-]*)\s*=\s*(" + string + r")\s*", rest)
        require(entry is not None, "env reference has an invalid setup default", update)
        key = decode(entry[1]) if entry[1].startswith(('"', "'")) else entry[1]
        require(key and key not in result, "env reference has duplicate/empty setup defaults", update)
        result[key] = decode(entry[2])
        rest = rest[entry.end():]
        if rest:
            require(rest.startswith(",") and rest[1:].strip(), "env reference has invalid inline-table defaults", update)
            rest = rest[1:].strip()
    return result


def standalone_default(row):
    default = row["default"]
    if isinstance(default, str):
        return default
    matches = [value for codes, value in default.items() if "S" in codes.split()]
    require(len(matches) == 1, "env reference needs exactly one Standalone-specific default",
            "deploy/env-reference.toml (unambiguous S default)")
    return matches[0]


def toml_line(line):
    """Remove only unquoted TOML comments, including after table headers."""
    quote, escaped = None, False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
        elif quote == '"' and char == "\\":
            escaped = True
        elif quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#":
            return line[:index].strip()
    return line.strip()


def env_rows(text):
    """Read the reference's row metadata without a third-party TOML dependency.

    A deliberately bounded subset, not a TOML parser: quoted keys, setups,
    default and generator metadata are single-line values in schema 1. Unknown
    or multiline metadata fails closed. Prose and multiline bodies are ignored.
    """
    rows = {}
    generated = False
    legacy = False
    # Split only at actual table headers, never a header inside quoted prose.
    blocks, block, multiline = [], [], None
    for line in text.splitlines():
        stripped = line.strip()
        if multiline:
            if multiline in stripped:
                multiline = None
            continue
        stripped = toml_line(stripped)
        if "'''" in stripped or '\"\"\"' in stripped:
            marker = "'''" if "'''" in stripped else '\"\"\"'
            if stripped.count(marker) == 1:
                multiline = marker
            continue
        if stripped.startswith("["):
            header = re.fullmatch(r"\[\[\s*([A-Za-z_][A-Za-z_0-9]*(?:\s*\.\s*[A-Za-z_][A-Za-z_0-9]*)*)\s*\]\]", stripped)
            require(header is not None, "env reference has an unsupported table header", "deploy/env-reference.toml")
            if block:
                blocks.append(block)
            block = ["[[" + re.sub(r"\s", "", header[1]) + "]]"]
        else:
            block.append(stripped)
    if block:
        blocks.append(block)
    for block in blocks:
        if block[0] == "[[part]]":
            generated = any(re.fullmatch(r'role\s*=\s*"generated"', s) for s in block)
            legacy = any(re.fullmatch(r'role\s*=\s*"legacy"', s) for s in block)
        if block[0] != "[[part.section.row]]":
            continue
        fields = {}
        for line in block[1:]:
            match = re.match(r"(keys|setups|default|generator)\s*=\s*(.+)$", line)
            if match:
                fields[match[1]] = match[2]
        if legacy:
            fields.setdefault("default", '"legacy; not required"')
            fields.setdefault("setups", "[]")
        require("keys" in fields and "default" in fields and "setups" in fields,
                "env reference row lacks single-line keys/default/setups", "deploy/env-reference.toml")
        keys, setups = json.loads(fields["keys"]), json.loads(fields["setups"])
        require(isinstance(keys, list) and all(isinstance(key, str) for key in keys) and
                isinstance(setups, list) and all(isinstance(code, str) for code in setups),
                "env reference has invalid keys/setups metadata", "deploy/env-reference.toml")
        fields.update(default=reference_default(fields["default"]), setups=setups)
        for key in keys:
            rows.setdefault(key, []).append({**fields, "generated": generated})
    return rows


def references(text):
    """Compose substitutions, including nested defaults and escaped dollars."""
    i = 0
    while i < len(text):
        if text.startswith("$$", i):
            i += 2
            continue
        match = re.match(r"\$\{([A-Za-z_][A-Za-z_0-9]*)", text[i:])
        if match:
            j, depth = i + match.end(), 1
            k = j
            while k < len(text) and depth:
                if text.startswith("${", k):
                    depth += 1
                    k += 2
                    continue
                if text[k] == "}":
                    depth -= 1
                k += 1
            require(depth == 0, "docker-compose.yml: unterminated substitution", "docker-compose.yml")
            body = text[j:k - 1]
            op = next((p for p in (":-", ":?", ":+", "-", "?", "+") if body.startswith(p)), "")
            yield match[1], op
            yield from references(body[len(op):])
            i = k
        elif text[i] == "$":
            match = re.match(r"\$([A-Za-z_][A-Za-z_0-9]*)", text[i:])
            if match:
                yield match[1], ""
                i += match.end()
            else:
                i += 1
        else:
            i += 1


def closed(value, fields, path):
    require(isinstance(value, dict) and set(value) == set(fields),
            f"{path}: expected exactly {sorted(fields)}", path)


def strings(value, path, nonempty=True):
    require(isinstance(value, list) and (value or not nonempty) and
            all(isinstance(v, str) and v.strip() == v and v for v in value) and
            len(value) == len(set(value)), f"{path}: expected a duplicate-free string list", path)


def relative_path(value, path, pattern=False):
    require(isinstance(value, str) and value and not value.startswith("/") and
            "\\" not in value and all(part not in ("", ".", "..") for part in value.split("/")) and
            (pattern or not any(c in value for c in "*?[]")), f"{path}: invalid repository path", path)
    return value


def generator_definitions(source, language, path):
    """Locate definitions, not calls/log messages. Never source a shell file.

    Shell registry sources deliberately support only files without heredocs.
    An unsupported source is refused, rather than treating its quoted payload
    as a generator. posix=False retains quotes, including multiline log strings.
    """
    if language == "python":
        return {node.name for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
    require(language == "shell", f"{path}: unknown generator language", DATA / "env-generators.json")
    require("<<" not in source, f"{path}: generator source with heredocs is unsupported",
            "deploy/update/env-generators.json (use a dedicated generator file)")
    lexer = shlex.shlex(source, posix=False, punctuation_chars="();{}&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        words = list(lexer)
    except ValueError as exc:
        raise GateError(f"{path}: malformed generator source; update that source") from exc
    # Split punctuation runs, not quoted tokens or ordinary words.
    tokens = [part for word in words for part in (list(word) if word and all(c in "();{}&|\n" for c in word) else [word])]
    found = set()
    for index in range(len(tokens) - 3):
        name = tokens[index]
        if (index == 0 or tokens[index - 1] in ("\n", ";", "}")) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name) and tokens[index + 1:index + 4] == ["(", ")", "{"]:
            # A definition must also occur literally at the beginning of a line.
            if re.search(r"(?m)^" + re.escape(name) + r"\(\)\s*\{", source):
                found.add(name)
    return found


def check_generators(root, registry):
    path = DATA / "env-generators.json"
    closed(registry, {"schema_version", "generators"}, path)
    require(type(registry["schema_version"]) is int and registry["schema_version"] == 1 and
            isinstance(registry["generators"], list), "invalid generator registry", path)
    result = set()
    for row in registry["generators"]:
        closed(row, {"variables", "path", "language", "symbol", "entrypoint", "availability", "reason"}, path)
        strings(row["variables"], path)
        require(all(re.fullmatch(r"[A-Z][A-Z_0-9]*", v) for v in row["variables"]) and
                not result.intersection(row["variables"]), "invalid/duplicate generated variables", path)
        source_path = root / relative_path(row["path"], path)
        require(source_path.is_file() and source_path.resolve() == root.resolve() / row["path"],
                f"{source_path}: generator file is missing/indirect", path)
        require(row["availability"] in ("fresh_install", "every_install") and
                isinstance(row["reason"], str) and len(row["reason"].strip()) >= 20,
                "generator availability/reason is required", path)
        require(all(isinstance(row[k], str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", row[k])
                    for k in ("symbol", "entrypoint")), "invalid generator definition names", path)
        definitions = generator_definitions(source_path.read_text(), row["language"], row["path"])
        for name in (row["symbol"], row["entrypoint"]):
            require(name in definitions, f"{row['path']}: exact generator/entrypoint definition {name} is missing", path)
        result.update(row["variables"])
    return result


def check_env(compose_text, reference_text, generators):
    """The explicit reviewed registry supplies generators, never source inference."""
    require(isinstance(generators, set), "generator registry must be validated first", DATA / "env-generators.json")
    rows = env_rows(reference_text)
    compose_text = "\n".join(s for s in compose_text.splitlines() if not s.lstrip().startswith("#"))
    used = list(references(compose_text))
    defaults = {key for key, operator in used if operator in ("-", ":-")}
    for key, operator in used:
        require(key in rows, f"docker-compose.yml: {key} is undocumented", "deploy/env-reference.toml")
        # `:+` adds something only when the variable is set. That is an unattended default once
        # another reference says what unset means; on its own it says nothing about that.
        optional = operator in ("+", ":+") and key in defaults
        require(operator in ("-", ":-") or optional or key in generators,
                f"docker-compose.yml: {key} has no unattended default or registered generator",
                "docker-compose.yml or deploy/update/env-generators.json, and deploy/env-reference.toml")
    for key, candidates in rows.items():
        for row in candidates:
            if "S" not in row["setups"]:
                continue
            required = standalone_default(row).lower().strip('"\' ') in ("required", "no default")
            require(not required or key in defaults or key in generators,
                    f"deploy/env-reference.toml: required Standalone {key} has no Compose default or registered generator",
                    "docker-compose.yml or deploy/update/env-generators.json, and deploy/env-reference.toml")


def check_migration_layout(apps, loader, settings, mapping, inventory="oss"):
    update = "deploy/update/migration-apps.json and the fixed host observer together"
    require(mapping.get("schema_version") == 1, "unsupported migration app mapping", update)
    require(not getattr(settings, "MIGRATION_MODULES", {}), "custom MIGRATION_MODULES is unsupported", "tfc/settings/settings.py; use default app migrations")
    expected = {r["label"]: r for r in mapping["apps"]}
    require(len(expected) == len(mapping["apps"]), "duplicate app labels in mapping", update)
    actual = {a.label: a for a in apps.get_app_configs()}
    for label, config in actual.items():
        require(label in expected and expected[label]["module"] == config.name,
                f"INSTALLED_APPS: unknown label/module {label} ({config.name})", update)
        row = expected[label]
        require(row["condition"] != "unsupported_ee" or inventory == "ee", f"{label}: not a supported OSS app", "tfc/settings/settings.py and deploy/update/migration-apps.json")
        require(Path(config.path).as_posix().endswith("/" + row["source_root"]),
                f"{label}: source root differs from mapping", update)
        require((label in loader.migrated_apps) == row["migrations"], f"{label}: migration package presence changed", update)
    backend_roots = {Path(config.path).parents[len(Path(expected[label]["source_root"]).parts) - 1]
                     for label, config in actual.items() if expected[label].get("location", "backend") == "backend"}
    require(len(backend_roots) == 1, "active backend apps do not share a supported source root", update)
    backend_root = next(iter(backend_roots))
    for label, row in expected.items():
        if row["condition"] == "always":
            require(label in actual, f"INSTALLED_APPS: required label {label} disappeared", update)
        elif row["condition"] == "if_present":
            # Repo-shipped conditional apps must not silently disappear.
            root = backend_root / row["source_root"]
            require((label in actual) == root.is_dir(), f"conditional app {label}: presence differs from registry", update)
        elif row["condition"] == "unsupported_ee" and inventory == "ee":
            # An EE pass that silently fell back to OSS settings would lint nothing.
            require((label in actual) == (backend_root / row["source_root"]).is_dir(),
                    f"EE pass: {label} presence differs from source", "scripts/check_update_safety.py gate_env and tfc/settings/settings.py")
    require(inventory != "ee" or getattr(settings, "EE_LICENSE_KEY", ""), "EE pass: settings carry no EE license key",
            "scripts/check_update_safety.py gate_env")
    for (label, name), migration in loader.disk_migrations.items():
        require(label in actual and label in expected, f"MigrationLoader: unknown active label {label}", update)
        require(not migration.replaces, f"{label}.{name}: squashed/replaces migrations are unsupported", "that migration; retain the unsquashed migration chain")


def declaration_assignment(node):
    """Use the same assignment forms for declarations and history comparisons."""
    return isinstance(node, (ast.Assign, ast.AnnAssign)) and any(
        isinstance(target, ast.Name) and target.id == "UPDATE_SAFETY" for target in
        (node.targets if isinstance(node, ast.Assign) else [node.target]))


def declaration_only_addition(root, baseline, path):
    """Allow one new declaration statement, never a changed migration AST."""
    before = base_bytes(root, baseline, path)
    if before is None:
        return False
    try:
        old = ast.parse(before)
        new = ast.parse((root / path).read_text())
    except (OSError, SyntaxError, ValueError, UnicodeError):
        return False
    if any(declaration_assignment(node) for node in old.body):
        return False
    added = [node for node in new.body if declaration_assignment(node)]
    if len(added) != 1:
        return False
    new.body.remove(added[0])
    # Literal/schema/risk validation still runs through the normal gate below.
    return ast.dump(new, include_attributes=False) == ast.dump(old, include_attributes=False)


def latest_release_tag(root, head="HEAD"):
    """The highest plain vX.Y.Z tag reachable from head, by version; None if none.

    Fails closed: a tree git cannot read (no repository, no HEAD) has no release.
    """
    try:
        listed = git(root, "tag", "--merged", head, "--list", "v*")
    except (subprocess.CalledProcessError, OSError):
        return None
    tags = [t for t in listed.split() if RELEASE_TAG.fullmatch(t)]
    # RELEASE_TAG (module-level, shared with release_span_history) has no groups;
    # order by numeric version, never lexically (v1.10.0 > v1.9.0).
    return max(tags, key=lambda t: tuple(int(n) for n in t[1:].split(".")), default=None)


def shipped_release_restore(root, path):
    """Release-tag restoration: name the latest release whose exact blob this
    migration file now carries.

    The file equals the latest vX.Y.Z tag reachable from HEAD, so it is that
    release's text, not a new edit. This does not prove what any environment
    runs; the deploy baseline is verified separately in the release rehearsal
    and promotion packet. An older release's text is refused, as is any file
    when no release tag is reachable. Exact bytes, no normalisation.
    """
    tag = latest_release_tag(root)
    current = root / path
    if tag is None or not current.is_file():
        return None
    released = base_bytes(root, tag, path)
    if released is None or released != current.read_bytes():
        return None
    return tag, git(root, "rev-parse", f"{tag}:{path}").strip()


def declaration(source, path):
    tree = ast.parse(source)
    values = [n.value for n in tree.body if declaration_assignment(n)]
    assignments = [n for n in ast.walk(tree) if declaration_assignment(n)]
    require(len(values) == len(assignments), f"{path}: UPDATE_SAFETY must be module-level", path)
    require(len(values) <= 1, f"{path}: duplicate UPDATE_SAFETY declaration", str(path))
    if values:
        # literal_eval itself accepts duplicate dict keys. Reject them first,
        # recursively, so a malformed declaration cannot silently become valid.
        for node in ast.walk(values[0]):
            if isinstance(node, ast.Dict):
                try:
                    keys = [ast.literal_eval(key) for key in node.keys]
                    require(len(keys) == len(set(keys)), f"{path}: duplicate declaration key", path)
                except (ValueError, TypeError) as exc:
                    raise GateError(f"{path}: declaration needs literal keys; update {path}") from exc
        try:
            value = ast.literal_eval(values[0])
            require(isinstance(value, dict), f"{path}: UPDATE_SAFETY must be a literal dict", path)
            return value
        except (ValueError, TypeError) as exc:
            raise GateError(f"{path}: UPDATE_SAFETY must be a literal dict; update {path}") from exc
    return None


def validate_declaration(value, risks, registry, path):
    tables = sorted({r["table"] for r in risks if "table" in r})
    classes = sorted({r["risk_class"] for r in risks})
    update = f"{path} UPDATE_SAFETY (see deploy/update/UPDATE_SAFETY.md)"
    # Name the parent-table locks so the mitigation can plan for them.
    locks = sorted({f"{r['table']} {r['lock']} (FK from {r['via']})" for r in risks if "lock" in r})
    locks = f"; locks taken: {locks}" if locks else ""
    if value is None:
        require(not risks, f"{path}: reviewed declaration required for {classes} on {tables}; safe patterns: {SAFE_PATTERNS}{locks}", update)
        return
    fields = {"schema_version", "risk_classes", "tables", "mitigation", "review", "reviewer", "large_volume_rehearsal"}
    closed(value, fields, update)
    require(type(value["schema_version"]) is int and value["schema_version"] == 1,
            f"{path}: invalid risk declaration schema", update)
    strings(value["risk_classes"], update)
    strings(value["tables"], update)
    require(set(value["risk_classes"]) <= RISK_CLASSES, f"{path}: invalid risk_classes", update)
    # Arbitrary code is intentionally NOT analyzed. Its reviewer declares the
    # complete actual table roster, including small/non-model tables. No '*' or
    # sentinel identities can masquerade as measurable qualification inputs.
    require(all(re.fullmatch(r"(?:postgres|trajectdb):[A-Za-z_][A-Za-z_0-9]*", table)
                for table in value["tables"]), f"{path}: invalid tables", update)
    require(set(classes) <= set(value["risk_classes"]) and set(tables) <= set(value["tables"]),
            f"{path}: declaration does not cover detected tables/classes {tables}/{classes}; safe patterns: {SAFE_PATTERNS}{locks}", update)
    require(isinstance(value["mitigation"], str) and 30 <= len(value["mitigation"].strip()) <= 2000 and
            isinstance(value["review"], str) and
            re.fullmatch(r"https://github\.com/future-agi/future-agi/pull/[1-9][0-9]*#discussion_r[1-9][0-9]*", value["review"]) and
            isinstance(value["reviewer"], str) and len(value["reviewer"]) <= 39 and
            re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", value["reviewer"]) and
            value["large_volume_rehearsal"] is True,
            f"{path}: mitigation, reviewer, review-comment URL and large-volume rehearsal are mandatory; safe patterns: {SAFE_PATTERNS}", update)
    reviewer = value["reviewer"].upper()
    placeholder = reviewer.startswith("PENDING") or reviewer in PLACEHOLDER_REVIEWERS
    require(not placeholder,
            f"{path}: reviewer {value['reviewer']!r} is a placeholder; "
            "name the GitHub login of the person who reviewed it", update)


def model_table(state, app, model):
    key = (app, model.lower())
    require(key in state.models, f"cannot resolve historical model {app}.{model}", "the new migration and deploy/update/high-volume-tables.json")
    return state.models[key].options.get("db_table", f"{app}_{model.lower()}")


def migrates_on_postgres(meta):
    from types import SimpleNamespace

    target = SimpleNamespace(vendor="postgresql")
    if meta.required_db_features:
        from django.db.backends.postgresql.features import DatabaseFeatures

        # Static flags need no connection. A server-dependent feature may be
        # available, so keep its risk rather than querying a particular server.
        target.features = DatabaseFeatures
    return meta.can_migrate(target)


def physical_column(field):
    return field.model._meta.db_table, field.column


class PhysicalFK(NamedTuple):
    """A physical column pair, distinguished by constraint name when known."""

    source: tuple[str, str]
    target: tuple[str, str | None]
    name: str | None = None


def fk_constraints(fields):
    """Physical source and target columns, including implicit join tables."""
    from django.db.models import ForeignKey

    for field in fields:
        if field.many_to_many:
            through = field.remote_field.through
            if not through._meta.auto_created:
                continue
            local_fields = through._meta.local_fields
        else:
            local_fields = (field,)
        for fk in local_fields:
            if isinstance(fk, ForeignKey) and fk.db_constraint:
                yield PhysicalFK(physical_column(fk), physical_column(fk.target_field))


def model_fks(meta):
    return fk_constraints((*meta.local_fields, *meta.local_many_to_many))


def state_fks(state):
    for model in state.apps.get_models():
        if migrates_on_postgres(model._meta):
            yield from model_fks(model._meta)


CONSTRAINT_TIMING = re.compile(
    r"(?:\s+(?:NOT\s+DEFERRABLE|DEFERRABLE|INITIALLY\s+(?:DEFERRED|IMMEDIATE)))+"
    r"(?=(?:\s+NOT\s+VALID)?\s*;?\s*$)",
    re.IGNORECASE,
)


def sql_table_alters(statement):
    """Yield parsed table alterations in action order."""
    from sqlglot import exp, parse_one, tokenize
    from sqlglot.errors import SqlglotError
    from sqlglot.tokens import TokenType

    if isinstance(statement, exp.Alter):
        if statement.args["kind"] == "TABLE":
            yield statement
        return
    if not isinstance(statement, exp.Command) or statement.name.upper() != "ALTER":
        return

    # Mixed actions can be returned as a Command. Keep the relation prefix and
    # parse each action separately; commas inside expressions aren't separators.
    text = statement.text("expression")
    tokens = tokenize(text, read="postgres")
    if not tokens or tokens[0].token_type != TokenType.TABLE:
        return
    table = 1
    if [token.text.upper() for token in tokens[1:3]] == ["IF", "EXISTS"]:
        table += 2
    if table < len(tokens) and tokens[table].token_type == TokenType.ONLY:
        table += 1
    if table >= len(tokens):
        return
    while table + 2 < len(tokens) and tokens[table + 1].token_type == TokenType.DOT:
        table += 2
    start = tokens[table].end + 1
    prefix = text[:start]
    commas = []
    depth = 0
    for token in tokens[table + 1 :]:
        if token.token_type in (TokenType.L_PAREN, TokenType.L_BRACKET):
            depth += 1
        elif token.token_type in (TokenType.R_PAREN, TokenType.R_BRACKET):
            depth -= 1
        elif token.token_type == TokenType.COMMA and depth == 0:
            commas.append(token.start)
    for end in (*commas, len(text)):
        action = text[start:end]
        start = end + 1
        # The parser leaves a trailing constraint timing clause unconsumed and
        # then returns a generic command, so retry the action without it.
        for candidate in dict.fromkeys((action, CONSTRAINT_TIMING.sub("", action))):
            try:
                alter = parse_one(f"ALTER {prefix} {candidate}", read="postgres")
            except SqlglotError:
                continue
            if isinstance(alter, exp.Alter):
                yield alter
                break


class MigrationFKs:
    """Physical constraints across migrations, with a queue per schema editor."""

    def __init__(self, state):
        self._baseline = state.clone()
        self.pending = set()
        self.opaque_operations = 0
        self.constraint_drops = 0
        self.original_names = {}

    @functools.cached_property
    def installed(self):
        # Render the migration's entry state only when physical FKs are needed.
        state = self._baseline
        del self._baseline
        return set(state_fks(state))

    def remember_sql_state(self, before, after):
        """Treat the fields described alongside database code as possibly installed."""
        for key, model in after.models.items():
            old = before.models.get(key)
            table = model.options.get("db_table")
            whole_table = old is None or old.options.get("db_table") != table
            # ModelState clones share field objects until an operation replaces one.
            names = [
                name
                for name, field in model.fields.items()
                if whole_table or old.fields.get(name) is not field
            ]
            if not (names or whole_table):
                continue
            meta = after.apps.get_model(*key)._meta
            if not migrates_on_postgres(meta):
                continue
            if whole_table:
                self.installed.update(model_fks(meta))
            else:
                self.installed.update(fk_constraints(meta.get_field(n) for n in names))

    def remember_alter(self, alter, queued, state):
        from sqlglot import exp
        from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

        normalize_identifiers(alter, dialect="postgres")
        table = alter.this.name
        for action in alter.args["actions"]:
            if isinstance(action, exp.Drop) and action.args["kind"] == "CONSTRAINT":
                dropped = {
                    fk
                    for fk in self.installed
                    if fk.source[0] == table and fk.name == action.this.name
                }
                self.installed.difference_update(dropped)
                if dropped:
                    self.constraint_drops += 1
            if not queued:
                continue
            for key in action.find_all(exp.ForeignKey):
                reference = key.find(exp.Reference)
                parent = key.find(exp.Table)
                if reference is None or parent is None:
                    continue
                constraint = key.find_ancestor(exp.Constraint)
                name = constraint.name if constraint is not None else None
                targets = [col.name for col in reference.this.expressions]
                if not targets:
                    models = state.apps.get_models(include_auto_created=True)
                    primary_keys = (
                        model._meta.pk.column
                        for model in models
                        if model._meta.db_table == parent.name
                    )
                    targets = [next(primary_keys, None)]
                for column, target in zip(key.expressions, targets):
                    source = table, column.name
                    if source in queued:
                        fk = PhysicalFK(source, (parent.name, target), name)
                        self.installed.add(fk)

    def remember_sql(self, sql, state):
        """Record explicit constraints and return whether SQL may change the schema."""
        from sqlglot import exp, parse
        from sqlglot.errors import SqlglotError

        may_change_schema = False
        queued = {fk.source for fk in self.pending}
        entries = sql if isinstance(sql, (list, tuple)) else (sql,)
        for entry in entries:
            text = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
            if not isinstance(text, str):
                may_change_schema = True
                continue
            try:
                statements = parse(text, read="postgres")
            except SqlglotError:
                may_change_schema = True
                continue
            for statement in statements:
                if statement is None or isinstance(statement, exp.Semicolon):
                    continue
                if (
                    isinstance(statement, exp.Query)
                    and statement.find(exp.Anonymous, exp.DML, exp.Into) is None
                ):
                    continue
                may_change_schema = True
                for alter in sql_table_alters(statement):
                    self.remember_alter(alter, queued, state)
        return may_change_schema

    def flush_pending(self):
        if self.pending:
            self.installed.update(self.pending)
            self.pending.clear()

    def drop(self, tables, columns, fresh):
        def removed(point):
            return point[0] in tables or point in columns

        parents = {fk.target[0] for fk in self.installed if removed(fk.source)}
        parents.difference_update(fresh)
        # A name borrowed from another physical table still identifies that table.
        names = parents.difference(self.original_names, self.original_names.values())
        for parent in parents.intersection(self.original_names):
            names.add(self.original_names[parent])
        for refs in (self.installed, self.pending):
            refs.difference_update(
                {fk for fk in refs if removed(fk.source) or removed(fk.target)}
            )
        for table in tables:
            self.original_names.pop(table, None)
        fresh.difference_update(tables)
        return sorted(names)

    def move(self, old_table, new_table, fresh, columns=None):
        if old_table != new_table:
            fresh.discard(new_table)
            if old_table in fresh:
                fresh.remove(old_table)
                fresh.add(new_table)
            else:
                origin = self.original_names.pop(old_table, old_table)
                if origin != new_table:
                    self.original_names[new_table] = origin
        if old_table == new_table and not columns:
            return
        columns = columns or {}

        def move_point(point):
            table, column = point
            if table == old_table:
                return new_table, columns.get(column, column)
            return point

        for refs in (self.installed, self.pending):
            moved = {
                PhysicalFK(move_point(fk.source), move_point(fk.target), fk.name)
                for fk in refs
            }
            refs.clear()
            refs.update(moved)


def move_field_refs(fks, before, current, fresh):
    if before.many_to_many and current.many_to_many:
        old = before.remote_field.through._meta
        new = current.remote_field.through._meta
        if old.auto_created and new.auto_created:
            # The implicit table has a primary key and two FKs in endpoint order.
            columns = {
                a.column: b.column
                for a, b in zip(old.local_fields, new.local_fields)
                if a.column != b.column
            }
            fks.move(old.db_table, new.db_table, fresh, columns)
    elif before.column != current.column:
        table = before.model._meta.db_table
        fks.move(table, table, fresh, {before.column: current.column})


def alter_fks(fks, before, current, editor, fresh):
    from django.db.backends.base.schema import _related_non_m2m_objects

    move_field_refs(fks, before, current, fresh)

    def alter_source(old, new):
        if getattr(old, "db_constraint", False):
            if not editor._field_should_be_altered(old, new, ignore={"db_comment"}):
                return
            source = physical_column(new)
            dropped = {fk for fk in fks.installed if fk.source == source}
            if not dropped:
                return
            fks.installed.difference_update(dropped)
        fks.installed.update(fk_constraints((new,)))

    if current.many_to_many:
        old = before.remote_field.through._meta
        new = current.remote_field.through._meta
        if old.auto_created and new.auto_created:
            for a, b in zip(old.local_fields, new.local_fields):
                alter_source(a, b)
        return
    alter_source(before, current)
    if before.unique and current.unique:
        old = before.db_parameters(editor.connection)
        new = current.db_parameters(editor.connection)
        if any(old.get(key) != new.get(key) for key in ("type", "collation")):
            # The schema editor reinstalls only relations referencing the altered key.
            fields = (rel.field for _, rel in _related_non_m2m_objects(before, current))
            fks.installed.update(fk_constraints(fields))


def rename_fks(fks, operation, app, state, model, fresh):
    from django.db import migrations

    after = state.clone()
    operation.state_forwards(app, after)
    renamed_model = isinstance(operation, migrations.RenameModel)
    name = operation.new_name if renamed_model else model
    new = after.apps.get_model(app, name)._meta
    if not migrates_on_postgres(new):
        return
    old = state.apps.get_model(app, model)._meta
    if isinstance(operation, migrations.RenameField):
        from django.db import connection

        alter_fks(
            fks,
            old.get_field(operation.old_name),
            new.get_field(operation.new_name),
            connection.schema_editor(atomic=False),
            fresh,
        )
        return
    fks.move(old.db_table, new.db_table, fresh)
    for field in old.local_many_to_many:
        move_field_refs(fks, field, new.get_field(field.name), fresh)
    if renamed_model:
        # A join owned by another model can also have a renamed FK column.
        for rel in old.related_objects:
            if rel.many_to_many and rel.related_model is not old.model:
                owner = after.apps.get_model(rel.related_model._meta.label)
                field = owner._meta.get_field(rel.field.name)
                move_field_refs(fks, rel.field, field, fresh)


# PostgreSQL takes this on the referenced table to add an FK and holds it until
# the (atomic) migration commits; a new or empty child table does not shorten it.
FK_PARENT_LOCK = "SHARE ROW EXCLUSIVE"


def fk_parents(state, app, model, table, name, field):
    """(parent table, constraint table) pairs for the FK constraints a new field adds.

    Reads the unrendered ModelState: rendering per CreateModel would slow calibration.
    """
    from django.db import connection
    from django.db.backends.utils import strip_quotes, truncate_name
    from django.db.migrations.utils import resolve_relation
    remote = getattr(field, "remote_field", None)
    if remote is None:
        return []

    def target(reference):
        to_app, to_model = resolve_relation(reference, app, model)
        found = model_table(state, to_app, to_model)  # unresolvable targets fail closed
        # model_table would name the proxy's own (nonexistent) table, not its concrete one.
        require(not state.models[(to_app, to_model.lower())].options.get("proxy", False),
                f"{app}.{model}.{name}: foreign key to proxy model {to_app}.{to_model}",
                "the migration (target the concrete model) or scripts/check_update_safety.py")
        return found
    if getattr(field, "many_to_many", False):
        # M2M keeps db_constraint on remote_field. An explicit through model's own
        # CreateModel reports its FKs; an auto-created one references both ends.
        if remote.through is not None or not getattr(remote, "db_constraint", True):
            return []
        through = field.db_table or truncate_name(f"{strip_quotes(table)}_{name}", connection.ops.max_name_length())
        return [(table, through), (target(remote.model), through)]
    if not getattr(field, "db_constraint", False):
        return []
    return [(target(remote.model), table)]


def through_fields_missing(state, app, operation):
    """A new model's M2M fields whose explicit through model is not yet in state."""
    from django.db.migrations.utils import resolve_relation

    missing = set()
    for name, field in operation.fields:
        through = getattr(getattr(field, "remote_field", None), "through", None)
        if getattr(field, "many_to_many", False) and through is not None:
            # State keys pair the app label as given with the lower-cased model
            # name; fk_parents looks targets up the same way.
            to_app, to_model = resolve_relation(through, app, operation.name)
            if (to_app, to_model.lower()) not in state.models:
                missing.add(name)
    return missing


def operation_risks(
    operation, app, state, registry, fresh=None, fks=None, *, state_only=False
):
    """Use real Django operation objects + historical ProjectState table options."""
    from django.db import migrations
    from django.db.models import NOT_PROVIDED, Value

    fresh = fresh if fresh is not None else set()
    fks = fks if fks is not None else MigrationFKs(state)
    kind = type(operation).__name__
    if registry is None:
        # Dependency replay collects physical facts, not declaration requirements.
        if state_only and not isinstance(
            operation,
            (
                migrations.AlterModelOptions,
                migrations.SeparateDatabaseAndState,
                migrations.RunSQL,
            ),
        ):
            return []
        if not isinstance(
            operation,
            (
                migrations.CreateModel,
                migrations.AddField,
                migrations.AlterField,
                migrations.AlterModelOptions,
                migrations.RenameModel,
                migrations.RenameField,
                migrations.AlterModelTable,
                migrations.RemoveField,
                migrations.DeleteModel,
                migrations.RunSQL,
                migrations.RunPython,
                migrations.SeparateDatabaseAndState,
            ),
        ):
            return []
        pg = set()
    else:
        pg = registry_tables(registry, "postgres")
        module = type(operation).__module__
        standard = module.startswith(
            ("django.db.migrations.operations.", "django.contrib.postgres.operations")
        )
        require(
            standard or isinstance(operation, (migrations.RunPython, migrations.RunSQL)),
            f"unclassified custom migration operation {module}.{kind}",
            "the migration and scripts/check_update_safety.py (explicit classifier)",
        )
    risks = []

    def add(table, risk, *, any_table=False, **detail):
        row = {"table": "postgres:" + table, "risk_class": risk, "operation": kind, **detail}
        if (any_table or table in pg) and table not in fresh and row not in risks:
            risks.append(row)

    if isinstance(operation, migrations.SeparateDatabaseAndState):
        opaque_before = fks.opaque_operations
        for operations, nested_state_only in (
            (operation.database_operations, state_only),
            (operation.state_operations, True),
        ):
            nested_state = state.clone()
            for op in operations:
                # State-only operations cannot certify a physical create or drop.
                risks += operation_risks(
                    op, app, nested_state, registry, fresh, fks,
                    state_only=nested_state_only,
                )
                op.state_forwards(app, nested_state)
        if operation.state_operations and fks.opaque_operations != opaque_before:
            fks.remember_sql_state(state, nested_state)
        return risks
    if isinstance(operation, migrations.CreateModel):
        # A state-only model creates no table and adds no FK constraint.
        if state_only:
            return []
        table = operation.options.get("db_table", f"{app}_{operation.name.lower()}")
        locks = []
        if (
            registry is not None
            and operation.options.get("managed", True)
            and not operation.options.get("proxy", False)
        ):
            # Shallow state plus the new model resolves self/forward references
            # without cloning (and re-rendering) the historical apps. Targets
            # resolve before rendering, so an unresolvable one fails closed.
            from django.db.migrations.state import ProjectState

            shallow = ProjectState(dict(state.models), state.real_apps)
            operation.state_forwards(app, shallow)
            for name, field in operation.fields:
                locks += fk_parents(shallow, app, operation.name, table, name, field)
        # Django renders a model only once its explicit through models exist.
        # Such an M2M field adds no constraint of its own, so the model is
        # rendered without it and its other FKs are queued as usual.
        waiting = through_fields_missing(state, app, operation)
        create = operation
        if waiting:
            create = migrations.CreateModel(
                operation.name,
                [(n, f) for n, f in operation.fields if n not in waiting],
                operation.options,
                operation.bases,
                operation.managers,
            )
        after = state.clone()
        create.state_forwards(app, after)
        meta = after.apps.get_model(app, operation.name)._meta
        # Unmanaged, proxy, swapped and other-vendor models create no
        # PostgreSQL table, so they never make a table fresh.
        if migrates_on_postgres(meta):
            historical = {model_table(state, a, m) for a, m in state.models}
            if meta.db_table not in historical:
                fresh.add(meta.db_table)
                fks.original_names.pop(meta.db_table, None)
            # PostgreSQL queues table-creation FKs until schema-editor exit.
            fks.pending.update(model_fks(meta))
        for parent, via in locks:
            # A self-FK or a parent created earlier in this migration is fresh;
            # add() skips it.
            add(parent, "constraint", lock=FK_PARENT_LOCK, via="postgres:" + via)
        return risks
    if isinstance(operation, (migrations.RunPython, migrations.RunSQL)):
        # Both directions must be positively identified as Django's own no-op.
        # Subclasses can override behavior/equality, so are not exempt.
        noop_python = (
            type(operation) is migrations.RunPython
            and operation.code is migrations.RunPython.noop
        )
        noop_sql = (
            type(operation) is migrations.RunSQL
            and type(operation.sql) is str
            and operation.sql == migrations.RunSQL.noop
        )
        if not (
            (noop_python and operation.reverse_code is migrations.RunPython.noop)
            or (
                noop_sql
                and type(operation.reverse_sql) is str
                and operation.reverse_sql == migrations.RunSQL.noop
            )
        ):
            risks.append({"risk_class": "data_migration", "operation": kind})
        empty_sql = (
            type(operation) is migrations.RunSQL
            and (type(operation.sql) is list or type(operation.sql) is tuple)
            and not operation.sql
        )
        may_change_schema = not (state_only or noop_python or noop_sql or empty_sql)
        drops_before = fks.constraint_drops
        if may_change_schema and type(operation) is migrations.RunSQL:
            may_change_schema = fks.remember_sql(operation.sql, state)
        if may_change_schema:
            if type(operation) is not migrations.RunSQL:
                fks.flush_pending()
            # After a recognised constraint drop, the state's other FK fields
            # are not taken as newly installed.
            if fks.constraint_drops == drops_before:
                queued = {fk.source for fk in fks.pending}
                fks.installed.update(
                    fk for fk in state_fks(state) if fk.source not in queued
                )
            fks.opaque_operations += 1
        if isinstance(operation, migrations.RunSQL):
            nested_state = state.clone()
            for op in operation.state_operations:
                risks += operation_risks(
                    op, app, nested_state, registry, fresh, fks, state_only=True
                )
                op.state_forwards(app, nested_state)
            if may_change_schema and operation.state_operations:
                fks.remember_sql_state(state, nested_state)
        return risks
    model = getattr(operation, "model_name", getattr(operation, "name", getattr(operation, "old_name", None)))
    if not model:
        require(kind in ("AlterModelManagers", "AlterModelOptions"), f"unknown migration operation {kind}", "scripts/check_update_safety.py with a risk classifier")
        return []
    table = model_table(state, app, model)
    if isinstance(operation, migrations.AlterField):
        old = state.models[(app, model.lower())].fields[operation.name]
        new = operation.field
        # Field classes are not storage types: an unchanged ForeignKey class
        # can resolve to integer before this operation and varchar afterwards.
        # Compare rendered historical backend types, including inbound FKs on
        # hot tables when the operation changes a smaller target table's PK.
        from django.db import connection
        after = state.clone()
        operation.state_forwards(app, after)
        try:
            # Construct only; entering a schema-editor context or executing DDL
            # would require a database. Use Django's own comparison of rendered
            # fields, including its non-database attribute exclusions.
            editor = connection.schema_editor(atomic=False)
            if not state_only:
                after_meta = after.apps.get_model(app, model)._meta
                if migrates_on_postgres(after_meta):
                    before_meta = state.apps.get_model(app, model)._meta
                    alter_fks(
                        fks,
                        before_meta.get_field(operation.name),
                        after_meta.get_field(operation.name),
                        editor,
                        fresh,
                    )
            if registry is None:
                return []
            for before_model in state.apps.get_models(include_auto_created=True):
                hot_table = before_model._meta.db_table
                if hot_table not in pg or hot_table in fresh:
                    continue
                after_model = after.apps.get_model(before_model._meta.app_label, before_model._meta.model_name)
                for before_field in before_model._meta.local_fields:
                    after_field = after_model._meta.get_field(before_field.name)
                    before_db = before_field.db_parameters(connection)
                    after_db = after_field.db_parameters(connection)
                    if (before_db.get("type"), before_db.get("collation")) != (after_db.get("type"), after_db.get("collation")):
                        add(hot_table, "type_change")
                    # Django's backend-generated field CHECKs (e.g. positive
                    # integers) validate existing rows even on nullable columns.
                    if after_db.get("check") and before_db.get("check") != after_db.get("check"):
                        add(hot_table, "constraint")
                    # Django drops/recreates an existing FK for schema-relevant
                    # AlterField changes, even relaxing NOT NULL or changing a
                    # default. Re-adding the FK validates the existing rows.
                    # Checking only target/type/constraint additions misses it.
                    if (before_field.remote_field and getattr(before_field, "db_constraint", False) and
                            getattr(after_field, "db_constraint", False) and
                            editor._field_should_be_altered(before_field, after_field, ignore={"db_comment"})):
                        add(hot_table, "constraint")
        except Exception as exc:
            raise GateError(f"{app}.{model}.{operation.name}: cannot resolve historical backend column type; "
                            "update the migration/field implementation and scripts/check_update_safety.py") from exc
        if old.get_internal_type() != new.get_internal_type() or any(getattr(old, k, None) != getattr(new, k, None)
                for k in ("max_length", "max_digits", "decimal_places", "db_collation")):
            add(table, "type_change")
        if any(getattr(old, key, None) != getattr(new, key, None) for key in ("db_column", "db_tablespace")):
            add(table, "table_rewrite")
        if (getattr(old, "many_to_many", False) or getattr(new, "many_to_many", False)) and old.deconstruct() != new.deconstruct():
            add(table, "table_rewrite")
        if old.null and not new.null:
            add(table, "not_null", any_table=True)
        if (
            not new.null
            and getattr(old, "db_default", NOT_PROVIDED) is not NOT_PROVIDED
            and getattr(new, "db_default", NOT_PROVIDED) is NOT_PROVIDED
        ):
            add(table, "not_null", any_table=True)
        if (new.db_index and not old.db_index) or (new.unique and not old.unique):
            add(table, "index")
        if ((getattr(new, "db_constraint", False) and not getattr(old, "db_constraint", False)) or
                (getattr(old, "db_constraint", False) and not getattr(new, "db_constraint", False)) or
                (new.primary_key and not old.primary_key) or
                getattr(new.remote_field, "model", None) != getattr(old.remote_field, "model", None) or
                getattr(new, "to_fields", None) != getattr(old, "to_fields", None) or
                getattr(new, "from_fields", None) != getattr(old, "from_fields", None)):
            add(table, "constraint")
        owner = after.models[(app, model.lower())].options
        if owner.get("managed", True) and not owner.get("proxy", False):
            old_parents = fk_parents(state, app, model, table, operation.name, old)
            new_parents = fk_parents(after, app, model, table, operation.name, new)
            old_set = set(old_parents)
            new_set = set(new_parents)
            retargeted_fields = (
                getattr(new, "to_fields", None) != getattr(old, "to_fields", None)
                or getattr(new, "from_fields", None) != getattr(old, "from_fields", None)
            )
            for parent, via in new_parents:
                if (parent, via) not in old_set or retargeted_fields:
                    add(parent, "constraint", lock=FK_PARENT_LOCK, via="postgres:" + via)
            for parent, via in old_parents:
                if (parent, via) not in new_set:
                    add(parent, "constraint", lock=FK_PARENT_LOCK, via="postgres:" + via)
        if getattr(new, "generated", False) and old.deconstruct() != new.deconstruct():
            add(table, "table_rewrite")
    elif isinstance(operation, migrations.AddField):
        field = operation.field
        if (field.default is not NOT_PROVIDED and callable(field.default)) or (getattr(field, "db_default", NOT_PROVIDED) is not NOT_PROVIDED and
                                       not isinstance(field.db_default, (str, int, float, bool, type(None), Value))):
            add(table, "volatile_default")
        if field.db_index or field.unique or getattr(field, "many_to_many", False):
            add(table, "index")
        # Resolve the rendered field against the historical model/backend,
        # rather than hardcoding a list of Positive* field classes. This also
        # covers backend CHECKs from other supported field implementations.
        from django.db import connection
        after = state.clone()
        operation.state_forwards(app, after)
        try:
            rendered = after.apps.get_model(app, model)._meta.get_field(operation.name)
            check = False
            if registry is not None:
                check = rendered.db_parameters(connection).get("check")
        except Exception as exc:
            raise GateError(f"{app}.{model}.{operation.name}: cannot resolve historical backend column constraint; "
                            "update the migration/field implementation and scripts/check_update_safety.py") from exc
        if (
            not state_only
            and getattr(rendered, "model", None) is not None
            and migrates_on_postgres(rendered.model._meta)
        ):
            # Adding an implicit join creates a table; an ordinary FK is inline.
            constraints = fk_constraints((rendered,))
            if rendered.many_to_many:
                fks.pending.update(constraints)
            else:
                fks.installed.update(constraints)
        if check or getattr(field, "db_constraint", False) or field.primary_key:
            add(table, "constraint")
        # Outside the try above, so a proxy target keeps its own message. An
        # unmanaged or proxy model gets no DDL, so its new FK takes no lock; a
        # state-only field runs no DDL either.
        owner = after.models[(app, model.lower())].options
        if (
            registry is not None
            and not state_only
            and owner.get("managed", True)
            and not owner.get("proxy", False)
        ):
            for parent, via in fk_parents(after, app, model, table, operation.name, field):
                add(parent, "constraint", lock=FK_PARENT_LOCK, via="postgres:" + via)
        if getattr(field, "generated", False):
            add(table, "table_rewrite")
        if not field.null and getattr(field, "db_default", NOT_PROVIDED) is NOT_PROVIDED:
            add(table, "not_null", any_table=True)
    elif kind in ("AddIndex", "AddIndexConcurrently", "RemoveIndex", "RemoveIndexConcurrently", "RenameIndex"):
        add(table, "index")
    elif kind in ("AlterIndexTogether", "AlterUniqueTogether"):
        option = "index_together" if kind == "AlterIndexTogether" else "unique_together"
        old = set(state.models[(app, model.lower())].options.get(option, []))
        if set(getattr(operation, option) or []) - old:
            add(table, "index")
    elif kind in ("AddConstraint", "AddConstraintNotValid", "ValidateConstraint", "RemoveConstraint", "AlterConstraint"):
        add(table, "constraint")
    elif kind in ("RemoveField", "DeleteModel"):
        add(table, "table_rewrite")
        if state_only:
            return risks
        meta = state.apps.get_model(app, model)._meta
        if not migrates_on_postgres(meta):
            return risks
        # Dropping an outbound FK constraint also locks the referenced table.
        if kind == "RemoveField":
            fields = (meta.get_field(operation.name),)
        else:
            fields = (*meta.local_fields, *meta.local_many_to_many)
        tables = {meta.db_table} if kind == "DeleteModel" else set()
        columns = set()
        for field in fields:
            if field.many_to_many:
                through = field.remote_field.through._meta
                if through.auto_created:
                    tables.add(through.db_table)
            elif field.column is not None:
                columns.add(physical_column(field))
        for parent in fks.drop(tables, columns, fresh):
            if parent in pg:
                risks.append(
                    {
                        "table": "postgres:" + parent,
                        "risk_class": "constraint",
                        "operation": kind,
                    }
                )
    elif kind in ("AlterModelTable", "RenameModel", "RenameField"):
        add(table, "table_rewrite")
        if not state_only:
            rename_fks(fks, operation, app, state, model, fresh)
    elif isinstance(operation, migrations.AlterModelOptions):
        options = state.models[app, model.lower()].options
        if not options.get("managed", True):
            after = state.clone()
            operation.state_forwards(app, after)
            meta = after.apps.get_model(app, model)._meta
            if migrates_on_postgres(meta):
                fks.installed.update(model_fks(meta))
    elif kind == "AlterOrderWithRespectTo":
        add(table, "table_rewrite")
    elif kind not in ("AlterModelManagers", "AlterModelTableComment"):
        require(False, f"unclassified migration operation {kind}", "scripts/check_update_safety.py with a risk classifier")
    return risks


def migration_entry(loader, key, migration, replay_cache=None):
    try:
        from django.db import migrations
    except ImportError:
        migrations = None

    def drops_storage(operation):
        if migrations is None:
            return False
        if isinstance(operation, migrations.SeparateDatabaseAndState):
            return any(map(drops_storage, operation.database_operations))
        return isinstance(operation, (migrations.RemoveField, migrations.DeleteModel))

    if not any(map(drops_storage, migration.operations)):
        if replay_cache is None:
            state = loader.project_state(key, at_end=False)
        else:
            state_cache = replay_cache.setdefault("state_cache", {})
            post_states = replay_cache.setdefault("post_states", {})
            parents = [node.key for node in loader.graph.node_map[key].parents]
            if not parents:
                # Same real_apps as loader.project_state: a child reusing this post-state
                # must still see the unmigrated apps its foreign keys may point at.
                from django.db.migrations.state import ProjectState

                state = ProjectState(real_apps=set(loader.unmigrated_apps))
            elif len(parents) == 1 and parents[0] in post_states:
                state = post_states[parents[0]].clone()
            else:
                cache_key = tuple(parents)
                if cache_key not in state_cache:
                    state_cache[cache_key] = loader.project_state(parents)
                state = state_cache[cache_key].clone()
        return state, MigrationFKs(state)

    from django.db.migrations.state import ProjectState

    state = ProjectState(real_apps=loader.unmigrated_apps)
    fks = MigrationFKs(state)
    for ancestor in loader.graph.forwards_plan(key)[:-1]:
        app, _ = ancestor
        fresh = set()
        for op in loader.graph.nodes[ancestor].operations:
            operation_risks(op, app, state, None, fresh, fks)
            op.state_forwards(app, state)
        fks.flush_pending()
        fks.opaque_operations = 0
        # A rename made by a dependency is already the table's name when the
        # next migration begins; only renames inside one migration are tracked.
        fks.original_names.clear()
    return state, fks


def lint_migrations(loader, paths, root, registry, mapping=None, *, inventory="oss", deferred=None,
                    replay_cache=None):
    """`deferred` collects EE-only paths the OSS loader cannot see, for the EE pass.

    Without a list they fail here rather than go unlinted.

    `replay_cache` is an optional dict shared across calls on the same loader
    (the loader child lints one path per call) so ProjectState replay stays
    bounded across the whole run; states are cloned on read and on store.
    """
    result = []
    by_path = {Path(inspect.getfile(type(m))).resolve(): (key, m) for key, m in loader.disk_migrations.items()}
    if replay_cache is None:
        replay_cache = {}
    state_cache = replay_cache.setdefault("state_cache", {})
    post_states = replay_cache.setdefault("post_states", {})
    for relative in paths:
        path = (root / relative).resolve()
        if path not in by_path and mapping:
            # Never infer migration labels from path basenames.
            conditions = {r["condition"] for r in mapping["apps"]
                          if Path(relative).parent == Path("futureagi") / r["source_root"] / "migrations"}
            if "if_present" in conditions:
                continue  # Not part of this image's active inventory.
            if "unsupported_ee" in conditions and inventory == "oss" and deferred is not None:
                deferred.append(relative)
                continue
        require(path in by_path, f"{relative}: added migration is not in the active {inventory.upper()} MigrationLoader",
                "that migration or deploy/update/migration-apps.json (EE-only apps are linted by the separate EE loader pass)")
        key, migration = by_path[path]
        app, name = key
        state, fks = migration_entry(loader, key, migration, replay_cache=replay_cache)
        risks, fresh = [], set()
        for operation in migration.operations:
            risks += operation_risks(operation, app, state, registry, fresh, fks)
            operation.state_forwards(app, state)
        value = declaration(path.read_text(), relative)
        validate_declaration(value, risks, registry, relative)
        # Only after the path passed: a GateError above leaves no post-state behind.
        post_states[(app, name)] = state.clone()
        if value:
            result.append({"path": relative, "tables": value["tables"], "risk_classes": value["risk_classes"], "large_volume_rehearsal": True})
    return result


# A9: an honest-mistake keyword alarm, not a SQL/program parser or security
# boundary. Client imports/calls, MergeTree names and SELECT builders alone are
# NOT schema changes. Deliberately split/obfuscated SQL is out of scope. Scan
# both changed blobs so removing a schema/mutation statement also needs review.
SQL_OBJECT = r"(?:TABLE|VIEW|DICTIONARY|DATABASE|INDEX|FUNCTION|USER|ROLE|QUOTA|ROW\s+POLICY|SETTINGS\s+PROFILE|NAMED\s+COLLECTION)"
DDL_DISCOVERY = re.compile(
    r"\b(?:(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:MATERIALIZED|LIVE|WINDOW|TEMPORARY)\s+)?|"
    r"ALTER\s+|DROP\s+(?:TEMPORARY\s+)?|RENAME\s+)" + SQL_OBJECT +
    r"|TRUNCATE\s+TABLE|OPTIMIZE\s+TABLE|DELETE\s+FROM|"
    r"ATTACH\s+(?:TABLE|DATABASE)|DETACH\s+(?:TABLE|DATABASE))\b|"
    r"(?:^|[;\"'`])[ \t]*TRUNCATE\s+(?:IF\s+EXISTS\s+)?[A-Za-z_`\"][A-Za-z_0-9.`\"]*"
    r"[ \t]*(?=[;\"'`\n]|$|(?:SYNC|ON\s+CLUSTER)\b)", re.I | re.M)

SOURCE_SUFFIXES = {".py", ".go", ".sql", ".sh", ".bash"}
SHELL_SHEBANG = re.compile(
    rb"\A#![ \t]*(?:/\S*/(?:bash|sh|dash|ksh|zsh)|"
    rb"/\S*/env[ \t]+(?:-S[ \t]+)?(?:bash|sh|dash|ksh|zsh))(?=[ \t\r\n]|$)")


def source_candidate(path):
    p = Path(path)
    return p.suffix in SOURCE_SUFFIXES or (not p.suffix and not p.name.startswith("."))


def source_blob(path, content):
    """Recognize source suffixes and plain shell shebangs, regardless of name.

    Extensionless binary/cache data is not source; existing extensionless
    shebang entrypoints remain supported. No source is executed or reconstructed.
    """
    suffix = Path(path).suffix
    return content is not None and (suffix in SOURCE_SUFFIXES or
        (not suffix and content.startswith(b"#!")) or bool(SHELL_SHEBANG.match(content)))


def schema_statements(content):
    if content is None:
        return []
    text = content.decode("utf-8", errors="strict")
    # Ignore whole-line source/SQL comments while preserving diagnostic lines.
    # No untrusted code is imported and no SQL strings are reconstructed.
    text = re.sub(r"(?m)^[ \t]*(?:#|//|--)[^\n]*", lambda m: " " * len(m.group()), text)
    return [{"line": text.count("\n", 0, match.start()) + 1,
             "keyword": " ".join(match.group().upper().split())}
            for match in DDL_DISCOVERY.finditer(text)]


TARGET_TABLE_KW = re.compile(
    r"\b(?:(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:MATERIALIZED|LIVE|WINDOW|TEMPORARY)\s+)?|"
    r"ALTER\s+|DROP\s+(?:TEMPORARY\s+)?|RENAME\s+|ATTACH\s+|DETACH\s+)(?:TABLE|VIEW)|"
    r"TRUNCATE(?:\s+TABLE)?|OPTIMIZE\s+TABLE|DELETE\s+FROM)\b",
    re.I,
)
_TARGET_QUAL_OR_NAME = re.compile(
    r"^\s*(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
    r"(?P<first>`?[A-Za-z_][A-Za-z_0-9]*`?|\{[^{}\s]+\}|\$\{?[A-Za-z_][A-Za-z_0-9]*\}?)"
    r"(?:\s*\.\s*(?P<second>`?[A-Za-z_][A-Za-z_0-9]*`?|\{[^{}\s]+\}|\$\{?[A-Za-z_][A-Za-z_0-9]*\}?))?",
    re.I,
)
_LITERAL_IDENT_RE = re.compile(r"^`?([A-Za-z_][A-Za-z_0-9]*)`?$")
_POSTGRES_STMT_RE = re.compile(
    r"\bpublic\s*\.|\bLANGUAGE\s+plpgsql\b|\bbigserial\b|\btimestamptz\b|\bENABLE\s+TRIGGER\b|=\s*ANY\s*\(",
    re.I,
)
ALTER_MUTATION_RE = re.compile(
    r"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?\S+(?:\s+ON\s+CLUSTER\s+\S+)?\s+(?:DELETE|UPDATE)\b",
    re.I,
)
RAW_SQL_REWRITE_RE = re.compile(
    r"^(?:TRUNCATE(?:\s+TABLE)?|OPTIMIZE\s+TABLE)\b|"
    r"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?\S+(?:\s+ON\s+CLUSTER\s+\S+)?\s+"
    r"(?:MODIFY\s+ORDER\s+BY|MATERIALIZE\s+(?:INDEX|PROJECTION|TTL|COLUMN)|CLEAR\s+(?:INDEX|PROJECTION|COLUMN))\b",
    re.I,
)
_SQL_NON_TABLE_IDENTS = frozenset({
    "IF", "EXISTS", "NOT", "ON", "CLUSTER", "AS", "SELECT", "FROM",
    "WHERE", "SET", "TO", "TEMP", "TEMPORARY",
})


def _flatten_py_string_expr(node):
    """Reconstruct a static Python string/f-string/concatenation expression without executing code."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("{expr}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _flatten_py_string_expr(node.left)
        right = _flatten_py_string_expr(node.right)
        if left is not None or right is not None:
            return (left if left is not None else "{expr}") + (right if right is not None else "{expr}")
    return None


def _is_postgres_execute_call(node):
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    if node.func.attr not in ("execute", "executemany"):
        return False
    recv = node.func.value
    if isinstance(recv, ast.Name) and (recv.id == "pg" or recv.id.startswith("pg_")):
        return True
    if isinstance(recv, ast.Attribute) and (recv.attr == "pg" or recv.attr.startswith("pg_")):
        return True
    return False


def _extract_python_sql_chunks(text):
    """(string literal, "postgres" when a pg cursor executes it) for every non-docstring literal, via AST."""
    tree = ast.parse(text)
    docstring_nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                docstring_nodes.add(id(first))

    chunks = []

    def visit(node, engine=None):
        if id(node) in docstring_nodes:
            return
        if _is_postgres_execute_call(node):
            engine = "postgres"
        if isinstance(node, (ast.JoinedStr, ast.BinOp)):
            flattened = _flatten_py_string_expr(node)
            if flattened is not None:
                chunks.append((flattened, engine))
                return
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            chunks.append((node.value, engine))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, engine)

    visit(tree)
    return chunks


def _extract_target_table(after_kw):
    """The unqualified name of a literal table target, never falling back to a schema qualifier."""
    match = _TARGET_QUAL_OR_NAME.match(after_kw)
    if not match:
        return None
    if match.group("second") is not None:
        raw_name = match.group("second")
    elif re.match(r"^\s*\.", after_kw[match.end():]):
        # Qualifier followed by a dot and non-literal expression (e.g. public.{_ident(t)}).
        return None
    else:
        raw_name = match.group("first")
    lit = _LITERAL_IDENT_RE.match(raw_name)
    if lit and lit.group(1).upper() not in _SQL_NON_TABLE_IDENTS:
        return lit.group(1)
    return None


def raw_sql_statement_risks(content, path=None, declared=()):
    """The risk classes and literal target tables a review of this blob must at least name.

    PostgreSQL is certain for a statement in its dialect or run on a pg cursor. Otherwise the text
    alone does not say which store runs it: the table counts as TrajectDB's unless the review
    (`declared`) names the PostgreSQL one. Either way the table has to be declared.
    """
    if content is None:
        return [{"risk_class": "raw_sql_change"}]
    text = content.decode("utf-8", errors="strict")
    if path is not None and str(path).endswith(".py"):
        try:
            chunks = _extract_python_sql_chunks(text)
        except SyntaxError:
            chunks = [(re.sub(r"(?m)^[ \t]*(?:#|//|--)[^\n]*", lambda m: " " * len(m.group()), text), None)]
    else:
        chunks = [(re.sub(r"(?m)^[ \t]*(?:#|//|--)[^\n]*", lambda m: " " * len(m.group()), text), None)]
    risks = []
    for chunk, chunk_engine in chunks:
        cleaned = re.sub(r"(?m)^[ \t]*(?:--)[^\n]*", lambda m: " " * len(m.group()), chunk)
        matches = list(DDL_DISCOVERY.finditer(cleaned))
        for idx, match in enumerate(matches):
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
            stmt = cleaned[match.start():min(end, match.start() + 500)]
            semi = stmt.find(";")
            if semi != -1:
                stmt = stmt[:semi]
            table = None
            kw_match = TARGET_TABLE_KW.search(stmt)
            if kw_match:
                name = _extract_target_table(stmt[kw_match.end():])
                if name:
                    postgres = (chunk_engine == "postgres" or _POSTGRES_STMT_RE.search(stmt)
                                or f"postgres:{name}" in declared)
                    table = f"{'postgres' if postgres else 'trajectdb'}:{name}"
            stripped = stmt.lstrip(" \t;\"'`")
            classes = {"raw_sql_change"}
            if re.match(r"^DELETE\s+FROM\b", stripped, re.I) or ALTER_MUTATION_RE.match(stripped):
                classes.add("raw_sql_mutation")
            if RAW_SQL_REWRITE_RE.match(stripped):
                classes.add("raw_sql_rewrite")
            for risk_class in sorted(classes):
                entry = {"risk_class": risk_class}
                if table:
                    entry["table"] = table
                risks.append(entry)
    return risks or [{"risk_class": "raw_sql_change"}]


def test_directory_pattern(pattern):
    # No filename heuristics: simulate/services/test_executor.py ships. Only
    # concrete reviewed test directories can exclude future fixture blobs.
    parts = pattern.split("/")
    return (len(parts) >= 2 and parts[-1] == "**" and parts[-2] in ("tests", "test", "testdata") and
            not any(c in "/".join(parts[:-1]) for c in "*?[]"))


def matches(path, rows):
    return any(fnmatch.fnmatchcase(path, row["pattern"]) for row in rows)


def source_registry(value):
    path = SQL_SOURCES
    closed(value, {"schema_version", "sources", "exclusions"}, path)
    require(type(value["schema_version"]) is int and value["schema_version"] == 1,
            "unsupported raw SQL source registry", path)
    for name in ("sources", "exclusions"):
        require(isinstance(value[name], list), f"invalid {name}", path)
        seen = set()
        for row in value[name]:
            closed(row, {"pattern", "reason", "sha256"} if name == "exclusions" else {"pattern", "reason"}, path)
            pattern = relative_path(row["pattern"], path, pattern=True)
            require(pattern not in seen and isinstance(row["reason"], str) and len(row["reason"].strip()) >= 20,
                    "duplicate pattern or missing source rationale", path)
            if name == "exclusions":
                digest = row["sha256"]
                require(digest is None and test_directory_pattern(pattern) or
                        isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) and
                        not any(c in pattern for c in "*?[]"),
                        "exclusions need a concrete reviewed test directory or one exact reviewed source SHA-256; test-like filenames are not exempt", path)
            seen.add(pattern)
    return value


def excluded_source(path, rows, content):
    return any(fnmatch.fnmatchcase(path, row["pattern"]) and
               (row["sha256"] is None or row["sha256"] == content_sha(content)) for row in rows)


def repository_paths(root):
    return sorted(set(git(root, "ls-files", "--cached", "--others", "--exclude-standard").splitlines()))


def check_source_coverage(root, registry, paths=None):
    registry = source_registry(registry)
    missing, covered = [], []
    for path in paths if paths is not None else repository_paths(root):
        target = root / path
        if source_candidate(path):
            require(not target.is_symlink() or not matches(path, registry["sources"]),
                    f"{path}: indirect source path is unsupported", SQL_SOURCES)
        if not target.is_file():
            continue
        # A suffix cannot rule out a shell script. Inspect only a short prefix
        # before reading any full blob, so binary/media assets remain cheap.
        with target.open("rb") as stream:
            if not source_blob(path, stream.read(256)):
                continue
        require(target.resolve() == root.resolve() / path, f"{path}: indirect source path is unsupported", SQL_SOURCES)
        # Django migration SQL is covered by the immutable-history check and
        # mandatory real-loader RunSQL/RunPython declarations, not two reviews.
        if migration_path(path):
            continue
        content = target.read_bytes()
        if not source_blob(path, content) or excluded_source(path, registry["exclusions"], content) or not schema_statements(content):
            continue
        if matches(path, registry["sources"]):
            covered.append(path)
        else:
            missing.append(path)
    require(not missing, f"unregistered schema/mutation statement sources: {missing}",
            f"{SQL_SOURCES} (source path/rationale, or an exact reviewed exclusion of SQL that never runs in the product), "
            f"then add human-reviewed entries to {SQL_REVIEWS}")
    return covered


def base_commit(root, base):
    return git(root, "merge-base", base, "HEAD").strip()


def base_bytes(root, base, path):
    entry = git(root, "ls-tree", "-z", base, "--", path)
    if not entry:
        return None
    require(" blob " in entry.split("\t", 1)[0], f"{path}: baseline source is not a blob", path)
    return subprocess.check_output(["git", "-C", str(root), "show", base + ":" + path], timeout=60)


def content_sha(content):
    return hashlib.sha256(content).hexdigest() if content is not None else None


def raw_sql_review_candidates(root, changes, baseline, sources, head=None):
    """Changed production blobs with literal schema/mutation statements.

    Paths define scan coverage, never a review trigger. A raw keyword scan is
    intentionally simple; it does not inspect client calls or reconstruct SQL.
    """
    source_registry(sources)
    result = []
    for status, relative in changes:
        if migration_path(relative):
            continue
        before = base_bytes(root, baseline, relative)
        current = root / relative
        after = base_bytes(root, head, relative) if head else (current.read_bytes() if current.is_file() else None)
        if before == after or excluded_source(relative, sources["exclusions"], after if after is not None else before):
            continue
        old_statements = schema_statements(before) if source_blob(relative, before) else []
        new_statements = schema_statements(after) if source_blob(relative, after) else []
        if old_statements or new_statements:
            result.append({"path": relative, "before_sha256": content_sha(before), "after_sha256": content_sha(after),
                           "before_statements": old_statements, "after_statements": new_statements})
    return result


def review_rows(reviews, registry, path):
    """The validated rows of one version of the raw SQL change-review registry, by path."""
    closed(reviews, {"schema_version", "changes"}, path)
    require(type(reviews["schema_version"]) is int and reviews["schema_version"] == 1 and isinstance(reviews["changes"], list),
            "invalid raw SQL change-review registry", path)
    entries = {}
    for row in reviews["changes"]:
        closed(row, {"path", "before_sha256", "after_sha256", "declaration"}, path)
        relative_path(row["path"], path)
        require(row["path"] not in entries, "duplicate raw SQL change review path", path)
        for key in ("before_sha256", "after_sha256"):
            require(row[key] is None or isinstance(row[key], str) and re.fullmatch(r"[0-9a-f]{64}", row[key]),
                    f"{row['path']}: invalid {key}", path)
        require(row["before_sha256"] != row["after_sha256"], "review must describe an actual blob change", path)
        validate_declaration(row["declaration"], [{"risk_class": "raw_sql_change"}], registry, str(path))
        entries[row["path"]] = row
    return entries


def review_history(root, baseline, registry):
    """Every reviewed transition the registry recorded after `baseline`, by path.

    The registry keeps one row per path: the review of the latest change. A
    pull request compares with its own base, so that row is the whole change.
    A scheduled run compares two releases, and between them a path can change
    several times, each under its own review that the next one replaced. Each
    version of the registry committed since `baseline` is read and validated
    as the current one is; an invalid past version fails the gate. The register
    of the ClickHouse releases links its reviewed changes too, but names no
    tables: those stores are gone, so nothing of them is left to rehearse.
    """
    edges = {}
    for relative in (str(SQL_REVIEWS), LEGACY_SQL_REVIEWS):
        # Newest first: a pair reviewed twice keeps its latest declaration.
        for commit in git(root, "log", "--format=%H", f"{baseline}..HEAD", "--", relative).split():
            blob = base_bytes(root, commit, relative)
            if blob is None:
                continue
            where = f"{relative}@{commit[:12]}"
            if relative == LEGACY_SQL_REVIEWS:
                rows = legacy_review_rows(json.loads(blob), where)
            else:
                rows = review_rows(json.loads(blob), registry, where)
            for path, row in rows.items():
                edges.setdefault(path, {}).setdefault((row["before_sha256"], row["after_sha256"]), row["declaration"])
    return edges


def legacy_review_rows(reviews, path):
    """Rows of the ClickHouse releases' register, already judged by the gate of their own release."""
    rows = {}
    for row in reviews["changes"]:
        require(all(row[key] is None or isinstance(row[key], str) and re.fullmatch(r"[0-9a-f]{64}", row[key])
                    for key in ("before_sha256", "after_sha256")) and row["declaration"]["reviewer"],
                f"{row['path']}: invalid legacy review", path)
        rows[row["path"]] = {**row, "declaration": {"tables": [], "risk_classes": ["raw_sql_change"]}}
    return rows


RELEASE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")


def release_span_history(root, base, baseline, registry):
    """The register history for a comparison of two releases, else None.

    Only scripts/update-safety-base.sh's release-span path (a scheduled or
    dispatched run on main) passes an exact release tag as --base; a pull
    request, a push or a merge group passes a commit. A pull request's own
    commits are not reviewed one by one, so there its change must match one
    row exactly. The history is read only if a row does not match.
    """
    if not RELEASE_TAG.fullmatch(base or ""):
        return None
    return functools.cache(lambda: review_history(root, baseline, registry))


def path_revisions(root, baseline, relative):
    """The contents `relative` had at `baseline`, then after each commit since that changed it.

    Oldest first, consecutive duplicates removed. Merge commits are included
    (--full-history), so a pull request's merge is one revision.
    """
    commits = git(root, "log", "--full-history", "--reverse", "--format=%H", f"{baseline}..HEAD", "--", relative).split()
    states = [base_bytes(root, baseline, relative)]
    for commit in commits:
        blob = base_bytes(root, commit, relative)
        if blob != states[-1]:
            states.append(blob)
    return states


def needs_review(relative, before, after, sources):
    """Whether a pull request making exactly this change would need a review row."""
    if before == after or excluded_source(relative, sources["exclusions"], after if after is not None else before):
        return False
    return bool((schema_statements(before) if source_blob(relative, before) else [])
                or (schema_statements(after) if source_blob(relative, after) else []))


def reviewed_chain(states, edges, relative, sources):
    """The reviewed declarations along a chain through the actual revisions, or None.

    A chain runs from the first revision to the last, only forward through
    revisions the file actually had in this span. Each link is a transition a
    review row records (from the registry's history), or one a pull request
    could make without a review: the same rule the gate applies per pull
    request. A row for contents the file never had in this span links nothing.
    """
    shas = [content_sha(state) for state in states]
    reached = {0: []}
    for later in range(1, len(states)):
        for earlier in range(later):
            if earlier not in reached:
                continue
            declaration = edges.get((shas[earlier], shas[later]))
            if declaration is not None:
                reached[later] = reached[earlier] + [declaration]
                break
            if not needs_review(relative, states[earlier], states[later], sources):
                reached[later] = reached[earlier]
                break
    return reached.get(len(states) - 1)


def check_raw_sql_changes(root, changes, baseline, sources, reviews, registry, history=None):
    """Require human declarations only for keyword-discovered statement sources.

    `history`, a callable returning review_history(), lets a change that
    spans several reviewed commits pass as a chain of those reviews. It is
    called only when a review does not match the change exactly. Every link must be a validated
    row; a gap, a changed hash or an unreviewed step fails as before.
    """
    path = SQL_REVIEWS
    source_registry(sources)
    entries = review_rows(reviews, registry, path)
    candidates = raw_sql_review_candidates(root, changes, baseline, sources)
    missing = [row for row in candidates if row["path"] not in entries]
    require(not missing,
            "schema/mutation statements require human-reviewed declarations: " + json.dumps(missing, sort_keys=True) +
            "; for EACH path add {path, before_sha256, after_sha256, declaration}; declaration needs schema_version=1, "
            "risk_classes including raw_sql_change, complete postgres:<table>/trajectdb:<table> roster, mitigation, actual reviewer, "
            "actual PR discussion review URL and large_volume_rehearsal=true; do not invent approval",
            path)
    required = []
    for candidate in candidates:
        relative = candidate["path"]
        row = entries[relative]
        declarations = [row["declaration"]]
        # An exact review is the whole change: no history is read for it.
        if not all(row[key] == candidate[key] for key in ("before_sha256", "after_sha256")):
            chain = None
            # The current review must end at the head blob; earlier links come
            # from the registry's own history, bound to the file's revisions.
            if history is not None and row["after_sha256"] == candidate["after_sha256"]:
                states = path_revisions(root, baseline, relative)
                edges = {**history().get(relative, {}), (row["before_sha256"], row["after_sha256"]): row["declaration"]}
                if content_sha(states[-1]) == candidate["after_sha256"]:
                    chain = reviewed_chain(states, edges, relative, sources)
            require(chain is not None,
                    f"{relative}: review hashes do not match this exact base-to-head change, and no chain of reviewed "
                    "changes through the file's revisions since the base leads from the base blob to the head blob", path)
            declarations = chain
        # Every reviewed link's tables are retained, not only the latest one's,
        # in first-declared order (one declaration: exactly as declared).
        after_path = root / relative
        after_blob = after_path.read_bytes() if after_path.is_file() else None
        if source_blob(relative, after_blob):
            validate_declaration(
                row["declaration"],
                raw_sql_statement_risks(after_blob, path=relative, declared=row["declaration"]["tables"]),
                registry,
                relative,
            )
        tables = list(dict.fromkeys(table for value in declarations for table in value["tables"]))
        classes = list(dict.fromkeys(risk for value in declarations for risk in value["risk_classes"]))
        required.append({"path": relative, "tables": tables, "risk_classes": classes, "large_volume_rehearsal": True})
    return required


def check_registry_models(apps, registry, mapping, inventory="oss"):
    # EE-only apps are absent from the OSS inventory; the EE pass checks their rows.
    optional = ("if_present", "unsupported_ee") if inventory == "oss" else ("if_present",)
    for row in registry["tables"]:
        if row["database"] != "postgres" or "model" not in row:
            continue
        try:
            model = apps.get_model(row["app_label"], row["model"])
        except LookupError as exc:
            # Absent optional EE apps are not in the active inventory.
            if row["app_label"] not in {a.label for a in apps.get_app_configs()} and any(
                    app["label"] == row["app_label"] and app["condition"] in optional for app in mapping["apps"]):
                continue
            raise GateError(f"{row['source']}: registered model {row['model']} no longer exists; "
                            "update deploy/update/high-volume-tables.json, retaining historical table coverage") from exc
        require(model._meta.db_table == row["table"],
                f"{row['source']}: {row['app_label']}.{row['model']} table differs from registry",
                "deploy/update/high-volume-tables.json, retaining historical table coverage")


# Production OSS settings for loader children (tfc.settings.test deliberately enables EE).
# License, telemetry, cloud-gateway and gateway URLs point at a closed loopback
# port, so none of them can be reached from a child.
GATE_ENV = {"DJANGO_SETTINGS_MODULE": "tfc.settings.settings", "EE_LICENSE_KEY": "", "ENV_TYPE": "local",
            "LITELLM_MODE": "PRODUCTION", "NO_STARTUP_DB_MUTATIONS": "true", "FI_SKIP_TRAJECTDB_MIGRATION": "1",
            "FUTURE_AGI_TELEMETRY_DISABLED": "true", "FUTURE_AGI_LICENSE_URL": "http://127.0.0.1:9",
            "FUTURE_AGI_TELEMETRY_URL": "http://127.0.0.1:9", "FUTUREAGI_CLOUD_GATEWAY_URL": "http://127.0.0.1:9",
            "AGENTCC_GATEWAY_INTERNAL_URL": "http://127.0.0.1:9", "AGENTCC_INTERNAL_URL": "http://127.0.0.1:9",
            "AGENTCC_GATEWAY_URL": "http://127.0.0.1:9"}
# A fixed literal that only switches EE apps on (ee_loader.ee_feature_enabled). It is
# never read from the environment or a secret, and validates as no license.
EE_GATE_LICENSE = "update-safety-gate-not-a-license"
# Parent license, cloud, activation and gateway (AGENTCC_*) settings, URLs and
# keys alike, never reach a child, in either inventory.
LICENSE_OR_CLOUD = re.compile(r"LICEN[CS]E|CLOUD|ACTIVATION|AGENTCC_", re.I)
CHILD_KEYS = {"real_django_loader", "installed", "linted", "migrations", "requirements", "deferred_ee"}
EE_CALIBRATION_BUDGET = 180  # seconds, all tags together: the EE report must fit the 15-minute job.


def gate_env(inventory):
    require(inventory in ("oss", "ee"), f"unknown loader inventory {inventory!r}", "scripts/check_update_safety.py")
    env = {key: value for key, value in os.environ.items() if not LICENSE_OR_CLOUD.search(key)}
    env.update(GATE_ENV)
    if inventory == "ee":
        env["EE_LICENSE_KEY"] = EE_GATE_LICENSE
    return env


# argv: script source_root inputs inventory mode. "strict" (the PR gate) refuses on
# the first GateError; "report" (calibration) records per-path findings instead.
LOADER_CHILD = '''import contextlib, importlib.util, inspect, json, sys
from pathlib import Path
script, source_root, inputs_path = map(Path, sys.argv[1:4])
inventory, mode = sys.argv[4:6]
spec = importlib.util.spec_from_file_location("gate", script)
gate = importlib.util.module_from_spec(spec); spec.loader.exec_module(gate)
data = gate.document(inputs_path)
try:
    with contextlib.redirect_stdout(sys.stderr):
        sys.path.insert(0, str(source_root / "futureagi"))
        import django; django.setup()
        from django.apps import apps
        from django.conf import settings
        from django.db.migrations.loader import MigrationLoader
        loader = MigrationLoader(None, ignore_no_migrations=True, replace_migrations=False)
        gate.check_migration_layout(apps, loader, settings, data["mapping"], inventory=inventory)
        if mode == "strict":
            # Today's registry matches today's models only, never a historical tag's.
            gate.check_registry_models(apps, data["registry"], data["mapping"], inventory=inventory)
        findings, requirements, deferred = [], [], []
        replay_cache = {}  # One replay memo for every path, not one per lint_migrations call.
        for path in data["paths"]:
            skipped = []
            try:
                required = gate.lint_migrations(loader, [path], source_root, data["registry"], data["mapping"],
                                                inventory=inventory, deferred=skipped, replay_cache=replay_cache)
            except gate.GateError as exc:
                if mode == "strict":
                    raise
                findings.append({"path": path, "status": "flagged", "message": str(exc)})
                continue
            deferred += skipped
            requirements += required
            findings.append({"path": path, "status": "deferred_ee" if skipped else "declared" if required else "passed",
                             "requirements": required})
        loaded = {Path(inspect.getfile(type(m))).resolve() for m in loader.disk_migrations.values()}
        linted = [path for path in data["paths"] if (source_root / path).resolve() in loaded]
except gate.GateError as exc:
    if mode != "strict":
        raise
    print(json.dumps({"error": str(exc)}))
    sys.exit(1)
print(json.dumps({"real_django_loader": True, "installed": sorted(a.label for a in apps.get_app_configs()),
                  "linted": linted, "migrations": findings, "requirements": requirements, "deferred_ee": deferred}))
'''


def loader_child(source_root, inventory, paths, mapping, registry, *, strict, timeout=180):
    """One inventory's real loader in a fresh interpreter, so EE settings never enter the OSS process.

    strict: a crash, nonzero exit, timeout or unreadable result is a GateError.
    Otherwise it is returned as a not-loaded result and nothing is raised.
    """
    timed_out = False
    try:
        with tempfile.TemporaryDirectory(prefix="update-safety-gate-loader-") as temporary:
            inputs = Path(temporary) / "inputs.json"
            inputs.write_text(json.dumps({"mapping": mapping, "registry": registry, "paths": list(paths)}))
            process = subprocess.run([sys.executable, "-I", "-B", "-c", LOADER_CHILD, str(Path(__file__).resolve()),
                                      str(source_root), str(inputs), inventory, "strict" if strict else "report"],
                                     env=gate_env(inventory), text=True, capture_output=True, timeout=timeout)
        result = json.loads(process.stdout or "null")
        if (not process.returncode and isinstance(result, dict) and result.get("real_django_loader") is True and
                CHILD_KEYS <= set(result)):
            return result
        error = result.get("error") if isinstance(result, dict) else None
        message = error or (process.stderr or "")[-4000:] or f"exit {process.returncode} without a result"
    except subprocess.TimeoutExpired:
        # Not str(exc): that repeats the whole child source.
        timed_out = True
        message = f"timed out after {timeout} s"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        message = f"{type(exc).__name__}: {exc}"[-4000:]
    message = f"{inventory.upper()} loader child: {message}"
    if strict:
        raise GateError(f"{message}; update the affected migration/settings (deploy/update/UPDATE_SAFETY.md)")
    failure = {"real_django_loader": False, "loader_error": message}
    if timed_out:
        failure["timed_out"] = True
    return failure


def django_gate(root, paths, mapping, registry):
    sys.path.insert(0, str(root / "futureagi"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django
    django.setup()
    from django.apps import apps
    from django.conf import settings
    from django.db.migrations.loader import MigrationLoader
    loader = MigrationLoader(None, ignore_no_migrations=True, replace_migrations=False)
    check_migration_layout(apps, loader, settings, mapping)
    check_registry_models(apps, registry, mapping)
    deferred = []
    result = lint_migrations(loader, paths, root, registry, mapping, deferred=deferred)
    if deferred:
        # EE-only apps (falcon_ai) load only in EE mode, which must not mix into this process.
        ee = loader_child(root, "ee", deferred, mapping, registry, strict=True, timeout=180)
        require(sorted(ee["linted"]) == sorted(deferred),
                f"EE loader pass linted {sorted(ee['linted'])}, not the deferred {sorted(deferred)}", "scripts/check_update_safety.py")
        result += ee["requirements"]
    return result


def calibrate_releases(root):
    """Actual historical loaders, fresh process per tag, current locked env.

    This is a developer calibration report, never product qualification. Source
    is isolated in a new empty directory; no checkout/reset/worktree mutation.
    No historical code is used as the driver or installed into the interpreter.
    EE-only paths are recorded as deferred_ee; their EE loader result is report-only.
    """
    mapping = document(root / DATA / "migration-apps.json")
    registry = document(root / DATA / "high-volume-tables.json")
    sources = source_registry(document(root / SQL_SOURCES))
    reports, previous, ee_spent = [], "v1.47.1", 0.0
    for minor in range(48, 56):
        tag = f"v1.{minor}.0"
        paths = [p for status, p in changed_paths(root, previous, tag) if status == "A" and migration_path(p)]
        with tempfile.TemporaryDirectory(prefix="update-safety-gate-calibration-") as temporary:
            directory = Path(temporary)
            source = directory / "source"
            source.mkdir()
            archive = directory / "backend.tar"
            subprocess.run(["git", "-C", str(root), "archive", "--format=tar", "--output", str(archive), tag, "futureagi"], check=True, timeout=60)
            with tarfile.open(archive) as stream:
                for member in stream:
                    path = Path(member.name)
                    require(not path.is_absolute() and ".." not in path.parts and path.parts[0] == "futureagi" and
                            (member.isdir() or member.isfile()), f"{tag}: unsupported historical archive member", "the tag's backend source layout")
                    target = source / path
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with target.open("xb") as output, stream.extractfile(member) as content:
                            shutil.copyfileobj(content, output, length=1024 * 1024)
            oss_timeout = 180
            oss_started = time.perf_counter()
            oss = loader_child(source, "oss", paths, mapping, registry, strict=False, timeout=oss_timeout)
            oss_elapsed = round(max(0.0, time.perf_counter() - oss_started), 3)
            deferred = oss.get("deferred_ee", [])
            ee = None
            if deferred:
                # Report-only: no old tag was qualified in EE mode, so this never sets status.
                remaining = EE_CALIBRATION_BUDGET - ee_spent
                if remaining <= 0:
                    ee = {"skipped": "budget"}
                else:
                    started = time.monotonic()
                    ee = loader_child(source, "ee", deferred, mapping, registry, strict=False, timeout=min(90, remaining))
                    ee_spent += time.monotonic() - started
            literal_requirements = []
            for relative in paths:
                tree = ast.parse((source / relative).read_text())
                calls = sorted({node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call) and
                                isinstance(node.func, ast.Attribute) and node.func.attr in ("RunPython", "RunSQL")})
                if calls:
                    app_rows = [row for row in mapping["apps"] if Path(relative).parent ==
                                Path("futureagi") / row["source_root"] / "migrations"]
                    literal_requirements.append({"path": relative, "operation_spellings": calls,
                                                 "app_conditions": [row["condition"] for row in app_rows],
                                                 "classification": "source_inventory_only_not_loader_evidence"})
            candidates = raw_sql_review_candidates(root, changed_paths(root, previous, tag), previous, sources, head=tag)
            report = {"release": tag, "base": previous, "added_migrations": len(paths),
                      "raw_sql_source_changes_requiring_review": [row["path"] for row in candidates],
                      "raw_sql_statement_reviews": candidates,
                      "data_operation_source_inventory": literal_requirements}
            report["calibration_seconds"] = oss_elapsed
            report["calibration_timeout_seconds"] = oss_timeout
            report["calibration_margin_seconds"] = round(max(0.0, oss_timeout - oss_elapsed), 3)
            report.update({key: oss[key] for key in ("real_django_loader", "loader_error", "timed_out", "migrations", "deferred_ee") if key in oss})
            if ee is not None:
                report["ee"] = ee
            findings = report.get("migrations", [])
            declarations = [row["path"] for row in findings if row["status"] == "declared" or
                            (row["status"] == "flagged" and "reviewed declaration required" in row.get("message", ""))]
            complete = report["real_django_loader"] and all(row["status"] != "flagged" or
                        "reviewed declaration required" in row.get("message", "") for row in findings)
            report["developer_cost"] = {
                "migration_declarations": len(declarations) if complete else None,
                "migration_paths_requiring_declaration": declarations if complete else None,
                "raw_sql_reviews": len(candidates),
                "exact_migration_cost_verified": complete,
                "note": "One declaration per migration file, one review per keyword-bearing changed production file; "
                        "source inventory alone is not a schema-risk count."}
            reports.append(report)
        previous = tag
    if any(r.get("timed_out") for r in reports):
        status = "timeout"
    elif all(r["real_django_loader"] and r["developer_cost"]["exact_migration_cost_verified"] for r in reports):
        status = "calibrated"
    else:
        status = "blocked"
    return {"status": status, "qualification": False, "releases": reports}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--base", help="PR base commit/ref (required; diff is merge-base to working tree)")
    parser.add_argument("--static", action="store_true", help="Compose, env and changed raw SQL checks")
    parser.add_argument("--django", action="store_true", help="real OSS app registry/loader and new migration risk checks")
    parser.add_argument("--calibrate", action="store_true", help="audit added migrations in v1.48.0..v1.55.0 with fresh real historical loaders")
    parser.add_argument("--compose-model", type=Path, help="pre-rendered all-profile default Compose JSON")
    parser.add_argument("--json", action="store_true", help="machine-readable rehearsal requirements")
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve()
        if args.calibrate:
            require(not args.static and not args.django, "--calibrate is a separate historical audit", "your CLI invocation")
            calibration = calibrate_releases(root)
            print(json.dumps(calibration, sort_keys=True))
            return 0 if calibration["status"] == "calibrated" else 1
        require(args.base, "PR comparison needs an explicit --base commit/ref", ".github/workflows/backend-ci.yml or your CLI invocation")
        registry = document(root / DATA / "high-volume-tables.json")
        changes = changed_paths(root, args.base)
        baseline = base_commit(root, args.base)
        if baseline:
            print(f"update-safety: comparing against base {baseline}", file=sys.stderr)
        migrations = []
        for status, path in changes:
            if not migration_path(path):
                continue
            restored = shipped_release_restore(root, path) if status == "M" else None
            if restored:
                # Release-tag restoration: the latest release's exact text, nothing new to declare.
                print(f"update-safety: {path} is a release-tag restoration of {restored[0]} (blob {restored[1]}); "
                      "the deploy baseline is verified separately", file=sys.stderr)
                continue
            require(status == "A" or status == "M" and declaration_only_addition(root, baseline, path),
                    "existing migration changed/deleted: deployed histories are immutable", "add a new migration instead of editing the existing migration")
            migrations.append(path)
        rehearsals = []
        if args.static or not args.django:
            # Validate declared metadata for both new and declaration-only files.
            # Actual operation/table risks require the real --django loader.
            for path in migrations:
                validate_declaration(declaration((root / path).read_text(), path), [], registry, path)
            check_layout(document(args.compose_model) if args.compose_model else compose_model(root), document(root / DATA / "automatic-layout.json"))
            generators = check_generators(root, document(root / DATA / "env-generators.json"))
            check_env((root / "docker-compose.yml").read_text(), (root / "deploy/env-reference.toml").read_text(), generators)
            sources = document(root / SQL_SOURCES)
            check_source_coverage(root, sources)
            rehearsals += check_raw_sql_changes(root, changes, baseline, sources,
                                                  document(root / SQL_REVIEWS), registry,
                                                  history=release_span_history(root, args.base, baseline, registry))
        if args.django:
            # AppConfig.ready() diagnostics must not corrupt the JSON API.
            with contextlib.redirect_stdout(sys.stderr):
                rehearsals += django_gate(root, migrations, document(root / DATA / "migration-apps.json"), registry)
        result = {"status": "passed", "new_migrations": len(migrations), "large_volume_rehearsal_required": rehearsals}
        print(json.dumps(result, sort_keys=True) if args.json else "Update-safety checks passed. Required large-volume rehearsals: " + str(len(rehearsals)))
        return 0
    except GateError as exc:
        print(f"update-safety: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Import/loader/graph failures are refusals, not an implicit clean plan.
        print(f"update-safety: {type(exc).__name__}: {exc}; update the affected migration/settings/contract "
              "(deploy/update/UPDATE_SAFETY.md); run --django in the locked backend environment", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
