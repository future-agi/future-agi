"""The E2E stack's saved database dump: its key, its record and the scratch control."""

import ast
import contextlib
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import e2e_db  # noqa: E402
import test_db_dump as samples  # noqa: E402
from test_e2e_db_control import install_timeout_shim  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
CONTROL = ROOT / "futureagi/.ci/e2e-db-control.sh"
RESTORE = ROOT / "futureagi/.ci/e2e-db-restore.sh"
BOUNDARY = ROOT / "futureagi/.ci/e2e_db_migrate.py"
KEY = "e2e-migrated-db-v1-distributed-" + "1" * 40

# Stands in for python3 in the plan's fetch step: the key, named, fetch, verify
# and plan commands. A fetch that is cut off takes the step's shell with it.
FAKE_FETCH_TOOLS = r"""#!/bin/sh
shift
tool=$(basename "$1") folder=$(basename "$2")
case "$tool $2" in
  "e2e_db.py key") echo "key-$3" ;;
  "e2e_db.py named") shift; exec "$REAL_PYTHON" -I "$REAL_TOOL" "$@" ;;
  "e2e_db.py plan")
    [ "$3" = --help ] && exit 0
    # As the real command reads its line; its answer is not what is tested.
    [ "$3 $5" = "--restore-script --" ] || { echo "unexpected: $*" >&2; exit 2; }
    echo "$8" | jq -c 'map_values(. + {planned: true})' > "$9" ;;
  "e2e_db.py verify") case " $FAKE_REFUSED " in *" $(basename "$3") "*) exit 1 ;; esac ;;
  "e2e_db.py ancestor-keys")
    [ -z "$FAKE_OLD_POLICY" ] || exit 2
    [ "$3" = --help ] && exit 0
    echo "ancestor-keys $3 $4 $5" >> "$FAKE_LOG"
    if [ -n "$FAKE_ANCESTORS" ]; then printf '%s\n' $FAKE_ANCESTORS; else echo "dump-fallback: $3: no ancestor; migrating from zero"; exit 1; fi ;;
  fetch_migrated_db.py*)
    if [ "$FAKE_CUT_OFF" = "$folder" ]; then kill -9 "$PPID"; exit 1; fi
    # The exact key misses for FAKE_NONE's stacks, an ancestor's for FAKE_MISSING.
    case "$6" in key-*) case " $FAKE_NONE " in *" $folder "*) exit 1 ;; esac ;; esac
    case " $FAKE_MISSING " in *" $6 "*) exit 1 ;; esac
    mkdir "$2" ;;
  *) echo "unexpected: $*" >&2; exit 2 ;;
esac
"""


def image_layer_sources(dockerfile):
    """Every file or folder of the repository a Dockerfile's COPY or ADD takes."""
    sources = set()
    for line in dockerfile.replace("\\\n", " ").splitlines():
        words = line.split()
        if not words or words[0].upper() not in ("COPY", "ADD"):
            continue
        flags = [word for word in words[1:] if word.startswith("--")]
        # Another image's file, not the repository's.
        if any(flag.startswith("--from=") for flag in flags):
            continue
        names = [word for word in words[1:] if not word.startswith("--")]
        # The last one is where it goes. A form this does not read is an error.
        if len(names) < 2 or names[0].startswith(("[", "<<")):
            raise ValueError(f"cannot read: {line}")
        sources.update(names[:-1])
    return sources


# Stands in for `bin/e2e`: each database is one file that holds its dump.
# `migrate` fills an empty database with the next prepared dump.
FAKE_E2E = r"""#!/usr/bin/env python3
import os, pathlib, sys
state = pathlib.Path(os.environ["FAKE_PG"])
args = sys.argv[1:]
with (state / "calls").open("a") as log:
    # The wrapper's text is one argument of many lines: noted by name.
    log.write(" ".join("<wrapper>" if "\n" in a else a for a in args) + "\n")
def db(name):
    return state / f"db-{name}"
if args == ["compose", "up", "-d", "--wait", "temporal"]:
    sys.exit(1 if os.environ.get("FAKE_TEMPORAL_UP_FAILS") else 0)
if args[:6] == ["compose", "exec", "-T", "temporal", "temporal", "operator"]:
    # Distributed's replay of tracer 0093: Temporal's own CLI.
    verb, rest = args[7], args[8:]
    assert args[6] == "search-attribute", args
    assert rest[:4] == ["--address", "temporal:7233", "--namespace", "default"], args
    known = state / "search-attributes"
    names = known.read_text().split() if known.exists() else []
    if verb == "list":
        tries = state / "list-tries"
        count = int(tries.read_text()) + 1 if tries.exists() else 1
        tries.write_text(str(count))
        if count <= int(os.environ.get("FAKE_REGISTER_FAILS", "0")):
            print(f"try {count}: Error: unable to list search attributes:", file=sys.stderr)
            print("Namespace default is not found (100% sure).", file=sys.stderr)
            sys.exit(1)
        print("  Name  Type")
        for name in names:
            print(f"  {name}  Keyword")
        sys.exit(0)
    assert verb == "create", args
    pairs = rest[4:]
    created = pairs[1::4]
    assert pairs[0::4] == ["--name"] * len(created) and pairs[2::4] == ["--type"] * len(created), pairs
    assert pairs[3::4] == ["Keyword"] * len(created), pairs
    assert not set(created) & set(names), "created a name that exists"
    known.write_text(" ".join(names + created))
    sys.exit(0)
if args[:2] == ["compose", "run"]:
    name = next(a for a in args if a.startswith("PG_DB=")).split("=", 1)[1]
    # The stack's migrate, stopped before post_migrate: the wrapper's text.
    code = pathlib.Path(os.environ["FAKE_MIGRATE_CODE"]).read_text().rstrip("\n")
    assert args[-2:] == ["-c", code], args[:-1]
    # A migrate forward, on a restored database, gives forward.sql.
    forward = db(name).read_text() != ""
    assert not forward or (state / "forward.sql").exists(), "migrate into a database that is not empty"
    count = len(list(state.glob("migrated-*"))) + 1
    (state / f"migrated-{count}").write_text(name)
    if os.environ.get("FAKE_MIGRATE_FAILS"):
        sys.exit(1)
    source = state / ("forward.sql" if forward else f"migrate-{count}.sql")
    if not source.exists():
        source = state / "migrate-1.sql"
    db(name).write_text(source.read_text())
    sys.exit(0)
if args == ["compose", "up", "-d", "--wait", "postgres"]:
    if os.environ.get("FAKE_UP_FAILS"):
        sys.exit(1)
    # A new volume: Postgres creates the stack's database, empty.
    if not db("futureagi").exists():
        db("futureagi").write_text("")
    sys.exit(0)
if args == ["compose", "down", "-v"]:
    tries = state / "down-tries"
    count = int(tries.read_text()) + 1 if tries.exists() else 1
    tries.write_text(str(count))
    # It fails, or it ends well and leaves a volume that is still in use.
    if count <= int(os.environ.get("FAKE_DOWN_FAILS", "0")):
        sys.exit(1)
    if count > int(os.environ.get("FAKE_DOWN_KEEPS", "0")):
        for path in state.glob("db-*"):
            path.unlink()
    sys.exit(0)
if args == ["compose", "config", "--format", "json"]:
    print('{"name": "e2e-project", "volumes": {"postgres-data": {}}}')
    sys.exit(0)
if args == ["compose", "ps", "--status", "running", "--services"]:
    running = os.environ.get("FAKE_RUNNING_SERVICES", "")
    if running:
        print(running)
    sys.exit(0)
if args[:2] == ["compose", "stop"]:
    sys.exit(1 if os.environ.get("FAKE_STOP_FAILS") else 0)
if args[:5] == ["compose", "exec", "-T", "app", "sh"]:
    sys.exit(1 if os.environ.get("FAKE_STOP_FAILS") else 0)
assert args[:4] == ["compose", "exec", "-T", "postgres"], args
program, rest = args[4], args[5:]
if program == "createdb":
    assert not db(rest[-1]).exists()
    db(rest[-1]).write_text("")
elif program == "dropdb":
    db(rest[-1]).unlink(missing_ok=True)
elif program == "pg_dump":
    if os.environ.get("FAKE_ROWS_FAIL"):
        sys.exit(1)
    sys.stdout.write(db(rest[-1]).read_text())
elif program == "pg_isready":
    # Not ready over TCP for the first FAKE_SETUP_ASKS questions: the server of
    # the image's own set-up is still up, and goes away again.
    assert rest[rest.index("-h") + 1] == "127.0.0.1", rest
    asked = state / "asked"
    count = int(asked.read_text()) + 1 if asked.exists() else 1
    asked.write_text(str(count))
    sys.exit(2 if count <= int(os.environ.get("FAKE_SETUP_ASKS", "0")) else 0)
elif program == "psql":
    asked = state / "asked"
    if asked.exists() and int(asked.read_text()) <= int(os.environ.get("FAKE_SETUP_ASKS", "0")):
        sys.exit("psql: error: connection to server on socket failed")
    name = rest[rest.index("-d") + 1]
    query = rest[rest.index("-c") + 1] if "-c" in rest else ""
    if "server_version_num" in query:
        print(os.environ.get("FAKE_PG_VERSION", "160004"))
    elif "count(*)" in query:
        print(0 if db(name).read_text() == "" else 7)
    elif "django_migrations" in query:
        lines = db(name).read_text().split("\n")
        start = lines.index("COPY public.django_migrations (id, app, name, applied) FROM stdin;")
        for row in lines[start + 1 : lines.index("\\.", start)]:
            print("\t".join(row.split("\t")[1:3]))
    else:
        db(name).write_text(sys.stdin.read())
        if os.environ.get("FAKE_LOAD_FAILS"):
            sys.exit(3)
else:
    sys.exit(f"unexpected program {program}")
"""


# Stands in for `docker volume ls`: the volume is there while a database is.
FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_PG/calls"
[[ $* == "volume ls -q --filter label=com.docker.compose.project=e2e-project" ]] || exit 9
[[ -z ${FAKE_LIST_FAILS:-} ]] || exit 1
if compgen -G "$FAKE_PG/db-*" > /dev/null; then echo e2e-project_postgres-data; fi
"""


def run_tool(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = e2e_db.main(list(argv))
    return code, out.getvalue()


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)

    def gz(self, name, text):
        path = self.dir / name
        with gzip.open(path, "wt", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path


# A commit starts git's automatic maintenance in the background (detached),
# and it can still be writing under .git when the test's temporary directory
# is removed, which fails cleanup with "Directory not empty". These throwaway
# repositories never need maintenance, so turn it off for every git call here.
NO_BACKGROUND_GIT = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")


class RepoWorkspace(Workspace):
    def repo(self):
        root = self.dir / "repo"
        for path, text in {
            "futureagi/accounts/migrations/0001_initial.py": "one",
            "futureagi/tfc/settings/settings.py": "settings",
            "futureagi/uv.lock": "lock",
            "futureagi/Dockerfile.oss": "image",
            "futureagi/ee/falcon_ai/builtin_skills/a.yaml": "skill",
            "futureagi/.ci/e2e_db.py": "tool",
            "futureagi/.ci/e2e-db-control.sh": "control",
            "futureagi/.ci/e2e_db_migrate.py": "migrate",
            "futureagi/.ci/db_dump.py": "dump tool",
            "futureagi/conftest.py": "pytest only",
            "futureagi/accounts/views.py": "view",
            "docker-compose.distributed.yml": "postgres:16",
            "e2e/stack/docker-compose.e2e.yml": "overlay",
            "e2e/stack/e2e.env": "env",
            "docker-compose.yml": "standalone",
            "e2e/stack/docker-compose.standalone-e2e.yml": "standalone overlay",
            "e2e/stack/standalone-e2e.env": "standalone env",
            "deploy/standalone/Dockerfile": "standalone dockerfile",
            "deploy/standalone/bin/bootstrap.py": "bootstrap",
            "e2e/stack/backend/Dockerfile": "fixture layer",
            "e2e/stack/backend/settings_e2e.py": "e2e settings",
            "e2e/stack/backend/e2e_skills_transport.py": "skills fixture app",
            "e2e/stack/docker-bake.hcl": "image variant",
            "frontend/package.json": "{}",
        }.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.git(root, "init", "-q")
        self.commit(root)
        return root

    def git(self, cwd, *args):
        subprocess.run(
            [
                "git",
                "-C",
                str(cwd),
                *NO_BACKGROUND_GIT,
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                *args,
            ],
            check=True,
            capture_output=True,
        )

    def commit(self, root):
        self.git(root, "add", "-A")
        self.git(root, "commit", "-q", "-m", "change", "--no-gpg-sign")

    def keys_after(self, root, path, text):
        (root / path).write_text(text)
        self.commit(root)
        return {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS}


class KeyTest(RepoWorkspace):
    SHARED = (
        "futureagi/accounts/migrations/0001_initial.py",
        "futureagi/tfc/settings/settings.py",
        "futureagi/uv.lock",
        "futureagi/Dockerfile.oss",
        # What a migration opens: the same list the backend's key has.
        "futureagi/ee/falcon_ai/builtin_skills/a.yaml",
        "futureagi/.ci/e2e_db.py",
        # What runs the migrate: a change there can change the dump.
        "futureagi/.ci/e2e-db-control.sh",
        "futureagi/.ci/e2e_db_migrate.py",
        "futureagi/.ci/db_dump.py",
        # What builds both stacks' images: the backend variant and the E2E
        # backend layer.
        "e2e/stack/docker-bake.hcl",
        "e2e/stack/backend/Dockerfile",
    )
    # The files that name a stack's Postgres image, build its image and hold
    # its settings.
    OWN = {
        "distributed": (
            "docker-compose.distributed.yml",
            "e2e/stack/docker-compose.e2e.yml",
            "e2e/stack/e2e.env",
        ),
        "standalone": (
            "e2e/stack/backend/settings_e2e.py",
            "e2e/stack/backend/e2e_skills_transport.py",
            "docker-compose.yml",
            "e2e/stack/docker-compose.standalone-e2e.yml",
            "e2e/stack/standalone-e2e.env",
            "deploy/standalone/Dockerfile",
            "deploy/standalone/bin/bootstrap.py",
        ),
    }

    def test_each_stack_has_its_own_name(self):
        root = self.repo()
        keys = {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS}
        self.assertEqual(sorted(keys), ["distributed", "standalone"])
        for stack, key in keys.items():
            self.assertRegex(key, rf"^e2e-migrated-db-v1-{stack}-[0-9a-f]{{40}}$")
        # Not one hash under two names: the stack is part of what is hashed.
        self.assertNotEqual(keys["distributed"][-40:], keys["standalone"][-40:])
        with self.assertRaisesRegex(e2e_db.db_dump.DumpError, "no E2E stack"):
            e2e_db.inputs_key(root, "error-feed")
        code, out = run_tool("key", "error-feed", "--root", str(root))
        self.assertEqual(code, 1)
        self.assertIn("::error title=E2E database dump::", out)

    def test_what_every_stacks_migrate_reads_changes_every_key(self):
        root = self.repo()
        keys = {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS}
        for path in self.SHARED:
            with self.subTest(path):
                changed = self.keys_after(root, path, f"changed {path}")
                for stack in keys:
                    self.assertNotEqual(changed[stack], keys[stack], stack)
                keys = changed

    def test_a_stacks_own_files_change_only_its_key(self):
        root = self.repo()
        keys = {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS}
        for stack, paths in self.OWN.items():
            (other,) = set(keys) - {stack}
            for path in paths:
                with self.subTest(path):
                    changed = self.keys_after(root, path, f"changed {path}")
                    self.assertNotEqual(changed[stack], keys[stack])
                    self.assertEqual(changed[other], keys[other])
                    keys = changed

    def test_what_it_does_not_read_keeps_the_key(self):
        root = self.repo()
        keys = {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS}
        for path in (
            "futureagi/accounts/views.py",
            # pytest's files are the backend key's business, not this one's.
            "futureagi/conftest.py",
            "frontend/package.json",
        ):
            with self.subTest(path):
                self.assertEqual(self.keys_after(root, path, "changed"), keys)
        (root / "futureagi/uv.lock").write_text("not committed")
        self.assertEqual(e2e_db.inputs_key(root, "distributed"), keys["distributed"])

    def test_the_part_shared_with_the_backend_key_comes_from_its_list(self):
        shared = e2e_db.db_dump.KEY_FILES - e2e_db.PYTEST_ONLY
        self.assertIn("ee/falcon_ai/builtin_skills_loader.py", shared)
        self.assertIn("uv.lock", shared)
        self.assertNotIn("conftest.py", shared)
        for stack in e2e_db.STACKS:
            for name in shared:
                self.assertTrue(e2e_db.key_input("futureagi/" + name, stack), name)
            for folder in e2e_db.db_dump.KEY_DIRS:
                self.assertTrue(e2e_db.key_input(f"futureagi/{folder}x", stack), folder)

    def test_every_file_a_stacks_settings_module_comes_from_is_in_its_key(self):
        # Read from the committed files, so a move or a new module is seen.
        compose = ROOT / "e2e/stack/docker-compose.standalone-e2e.yml"
        text = compose.read_text()
        self.assertIn("DJANGO_SETTINGS_MODULE: tfc.settings.e2e\n", text)
        mounts = dict(re.findall(r"- \./(\S+):(/app/backend/\S+\.py):ro", text))
        self.assertIn("e2e/stack/backend/settings_e2e.py", mounts)
        layer = (ROOT / "e2e/stack/backend/Dockerfile").read_text()
        copied = image_layer_sources(layer)
        self.assertIn("e2e/stack/backend/settings_e2e.py", copied)
        # Distributed's postgres-schema-bootstrap migrates under
        # tfc.settings.settings and never imports settings_e2e.py.
        dist_base = (ROOT / "docker-compose.distributed.yml").read_text()
        dist_e2e_proj = e2e_db._project_compose(
            (ROOT / "e2e/stack/docker-compose.e2e.yml").read_bytes(),
            e2e_db.COMPOSE_PROJECTIONS["distributed"][
                "e2e/stack/docker-compose.e2e.yml"
            ],
        )
        self.assertIsNotNone(dist_e2e_proj)
        self.assertIn("DJANGO_SETTINGS_MODULE: tfc.settings.settings\n", dist_base)
        self.assertNotIn(b"tfc.settings.e2e", dist_e2e_proj)
        # Every mounted settings module or module referenced by settings_e2e's
        # schema slice (e.g., INSTALLED_APPS) must be in standalone's key;
        # URLconf and view-only E2E fixtures are not read by migrate.
        settings_mod = e2e_db.schema_settings()
        settings_part, _, _ = settings_mod.settings_slice(
            (ROOT / "e2e/stack/backend/settings_e2e.py").read_bytes(),
            settings_mod.SCHEMA_SETTINGS,
        )
        slice_text = "\n".join(settings_part)
        checked = set()
        for src, dst in mounts.items():
            module = (
                dst.removeprefix("/app/backend/").removesuffix(".py").replace("/", ".")
            )
            if "/tfc/settings/" in dst or module in slice_text:
                checked.add(src)
                self.assertTrue(
                    e2e_db.key_input(src, "standalone"), f"standalone: {src}"
                )
        self.assertIn("e2e/stack/backend/settings_e2e.py", checked)
        self.assertIn("e2e/stack/backend/e2e_skills_transport.py", checked)
        for stack in e2e_db.STACKS:
            self.assertTrue(
                e2e_db.key_input("e2e/stack/backend/Dockerfile", stack), stack
            )

    def test_non_e2e_settings_and_unlisted_image_layer_files_keep_the_key(self):
        root = self.repo()
        keys = {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS}
        for path in (
            "futureagi/tfc/settings/test.py",
            "futureagi/tfc/settings/xdist_isolation.py",
            "futureagi/tfc/settings/openapi.py",
            "e2e/stack/backend/extra_helper.py",
            "deploy/standalone/supervisord.conf",
        ):
            with self.subTest(path):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("unrelated\n")
                self.commit(root)
                self.assertEqual(
                    {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS},
                    keys,
                )

    def test_compose_and_bake_projections_isolate_migrate_inputs_and_fail_closed(self):
        # Every real committed compose and bake file projects cleanly (no raw fallback).
        for stack, files in e2e_db.COMPOSE_PROJECTIONS.items():
            for rel, service_keys in files.items():
                with self.subTest(stack=stack, file=rel):
                    self.assertIsNotNone(
                        e2e_db._project_compose((ROOT / rel).read_bytes(), service_keys)
                    )
        self.assertIsNotNone(
            e2e_db._project_bake_hcl((ROOT / e2e_db.BAKE_FILE).read_bytes())
        )

        # Valid compose: unrelated services, runtime Postgres flags, comments,
        # and unreferenced extensions keep the key; migrate/Postgres schema
        # inputs and referenced anchors bust it.
        base_dist = textwrap.dedent(
            """\
            x-backend-env: &backend-env
              DJANGO_SETTINGS_MODULE: tfc.settings.settings
            x-other-env: &other-env
              UI_ONLY: "1"

            services:
              postgres:
                image: postgres:16-alpine
                command: ["postgres", "-c", "max_connections=200"]
                ports: ["5432:5432"]
                environment:
                  POSTGRES_DB: futureagi
              postgres-schema-bootstrap:
                image: futureagi/future-agi:e2e-ci
                environment:
                  <<: *backend-env
                  SERVICE_TYPE: bootstrap
              frontend:
                image: futureagi/frontend:e2e-ci
                environment:
                  VITE_INSIGHTS_HUB: "on"
            """
        )
        base_e2e = textwrap.dedent(
            """\
            services:
              frontend:
                environment:
                  VITE_SKILL_TRACES: "off"
              postgres-schema-bootstrap:
                environment:
                  FUTURE_AGI_TELEMETRY_DISABLED: "true"
            """
        )
        base_bake = textwrap.dedent(
            """\
            variable "CACHE_REPO" {
              default = "ghcr.io/future-agi/future-agi/e2e-cache"
            }
            variable "VITE_SKILL_TRACES" {
              default = "off"
            }
            target "backend" {
              context    = "futureagi"
              dockerfile = "Dockerfile.oss"
              cache-from = ["type=registry,ref=${CACHE_REPO}:backend"]
            }
            target "frontend" {
              context = "frontend"
              args = {
                VITE_SKILL_TRACES = VITE_SKILL_TRACES
              }
            }
            """
        )
        root = self.repo()
        (root / "docker-compose.distributed.yml").write_text(base_dist)
        (root / "e2e/stack/docker-compose.e2e.yml").write_text(base_e2e)
        (root / "e2e/stack/docker-bake.hcl").write_text(base_bake)
        self.commit(root)
        keys = {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS}

        # Unrelated compose + bake changes keep both keys.
        same_dist = (
            base_dist.replace('UI_ONLY: "1"', 'UI_ONLY: "2"')
            .replace("max_connections=200", "fsync=off")
            .replace('VITE_INSIGHTS_HUB: "on"', 'VITE_INSIGHTS_HUB: "off"')
        )
        same_e2e = (
            base_e2e.replace('VITE_SKILL_TRACES: "off"', 'VITE_SKILL_TRACES: "on"')
            + "  postgres:\n    command: [postgres, -c, fsync=off]\n"
        )
        same_bake = base_bake.replace('default = "off"', 'default = "on"').replace(
            'context = "frontend"', 'context = "frontend-v2"'
        )
        (root / "docker-compose.distributed.yml").write_text(same_dist)
        (root / "e2e/stack/docker-compose.e2e.yml").write_text(same_e2e)
        (root / "e2e/stack/docker-bake.hcl").write_text(same_bake)
        self.commit(root)
        self.assertEqual(
            {stack: e2e_db.inputs_key(root, stack) for stack in e2e_db.STACKS}, keys
        )

        # Schema-relevant compose edits bust ONLY distributed.
        for label, mutated in (
            ("postgres image", same_dist.replace("postgres:16-alpine", "postgres:17")),
            (
                "postgres env",
                same_dist.replace("POSTGRES_DB: futureagi", "POSTGRES_DB: other"),
            ),
            (
                "postgres volumes",
                same_dist.replace(
                    'ports: ["5432:5432"]',
                    'ports: ["5432:5432"]\n    volumes:\n      - ./init.sql:/docker-entrypoint-initdb.d/init.sql:ro',
                ),
            ),
            (
                "postgres entrypoint",
                same_dist.replace(
                    'ports: ["5432:5432"]',
                    'ports: ["5432:5432"]\n    entrypoint: ["/custom-entrypoint.sh"]',
                ),
            ),
            (
                "referenced anchor",
                same_dist.replace("tfc.settings.settings", "tfc.settings.alt"),
            ),
            (
                "bootstrap env",
                same_dist.replace("SERVICE_TYPE: bootstrap", "SERVICE_TYPE: other"),
            ),
        ):
            with self.subTest(label):
                changed = self.keys_after(
                    root, "docker-compose.distributed.yml", mutated
                )
                self.assertNotEqual(changed["distributed"], keys["distributed"])
                self.assertEqual(changed["standalone"], keys["standalone"])
                (root / "docker-compose.distributed.yml").write_text(same_dist)
                self.commit(root)

        # Backend target or referenced bake variable busts BOTH stacks.
        for label, mutated in (
            ("backend target", same_bake.replace("Dockerfile.oss", "Dockerfile.alt")),
            ("referenced var", same_bake.replace("e2e-cache", "e2e-cache-v2")),
        ):
            with self.subTest(label):
                changed = self.keys_after(root, "e2e/stack/docker-bake.hcl", mutated)
                self.assertNotEqual(changed["distributed"], keys["distributed"])
                self.assertNotEqual(changed["standalone"], keys["standalone"])
                (root / "e2e/stack/docker-bake.hcl").write_text(same_bake)
                self.commit(root)

        # Fail-closed checks for compose and bake projections.
        svc_keys = e2e_db.COMPOSE_PROJECTIONS["distributed"][
            "docker-compose.distributed.yml"
        ]
        for label, raw in (
            ("tab indent", b"services:\n\tpostgres:\n\t\timage: postgres:16\n"),
            ("extends", b"services:\n  postgres:\n    extends:\n      service: base\n"),
            (
                "unresolved alias",
                b"services:\n  postgres:\n    environment:\n      <<: *missing\n",
            ),
            (
                "top-level include",
                b"include:\n  - other.yml\nservices:\n  postgres:\n    image: postgres:16\n",
            ),
            (
                "services merge key",
                b"services:\n  <<: *base\n  postgres:\n    image: postgres:16\n",
            ),
            ("not compose", b"plain text without services\n"),
        ):
            with self.subTest(compose_fail_closed=label):
                self.assertIsNone(e2e_db._project_compose(raw, svc_keys))
        for label, raw in (
            ("inherits", b'target "backend" {\n  inherits = ["base"]\n}\n'),
            (
                "block comment",
                b'/* comment */\ntarget "backend" {\n  context = "a"\n}\n',
            ),
            ("heredoc", b'target "backend" {\n  x = <<EOF\nhi\nEOF\n}\n'),
            ("unclosed brace", b'target "backend" {\n  context = "a"\n'),
        ):
            with self.subTest(bake_fail_closed=label):
                self.assertIsNone(e2e_db._project_bake_hcl(raw))

    def test_no_form_of_copy_hides_a_file_from_that_test(self):
        for line, sources in {
            "COPY a/b.py /app/b.py": {"a/b.py"},
            "COPY --chown=u:g other/c.py /app/c.py": {"other/c.py"},
            "COPY a.py other/b.py /app/": {"a.py", "other/b.py"},
            "copy a.py \\\n  other/b.py /app/": {"a.py", "other/b.py"},
            "ADD other/d.py ./": {"other/d.py"},
            "COPY --from=build /x /app/x": set(),
            "RUN cp a b": set(),
        }.items():
            with self.subTest(line):
                self.assertEqual(image_layer_sources(line), sources)
        for line in ('COPY ["a.py", "/app/"]', "COPY <<EOF /app/a.py", "COPY a.py"):
            with self.subTest(line), self.assertRaises(ValueError):
                image_layer_sources(line)

    def test_the_recipe_adds_the_server_that_made_the_dump(self):
        self.assertEqual(e2e_db.recipe(KEY, "160004"), KEY + "-pg160004")
        for odd in ("", "16.4", "16 (Debian)", "160004\n160004"):
            with self.subTest(odd), self.assertRaises(e2e_db.db_dump.DumpError):
                e2e_db.recipe(KEY, odd)


class AncestorTest(RepoWorkspace):
    """On a miss: the keys of ancestors HEAD only adds migrations to."""

    MIGRATIONS = "futureagi/accounts/migrations/"

    def rev(self, root):
        return subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def add(self, root, path, text="migration"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        self.commit(root)
        return self.rev(root)

    def test_added_migrations_give_each_ancestors_key_newest_first(self):
        root = self.repo()
        first = self.rev(root)
        second = self.add(root, self.MIGRATIONS + "0002_a.py")
        self.add(root, self.MIGRATIONS + "0003_b.py")
        for stack in e2e_db.STACKS:
            with self.subTest(stack):
                keys = e2e_db.ancestor_keys(root, stack, second)
                self.assertEqual(
                    keys,
                    [e2e_db.inputs_key(root, stack, rev) for rev in (second, first)],
                )
                self.assertNotIn(e2e_db.inputs_key(root, stack), keys)
        # A commit that changes no migrate input adds no key of its own.
        self.add(root, "futureagi/accounts/views.py", "other view")
        self.assertEqual(len(e2e_db.ancestor_keys(root, "distributed", second)), 2)

    def test_any_other_change_to_the_inputs_stops_the_search(self):
        changes = {
            "is changed or deleted": (
                "futureagi/accounts/migrations/0001_initial.py",
                "two",
            ),
            "is added outside a migrations folder": (
                "futureagi/tfc/settings/other.py",
                "x",
            ),
            "sets run_before": (
                self.MIGRATIONS + "0002_a.py",
                "run_before = [('tracer', '0001')]",
            ),
        }
        for why, (path, text) in changes.items():
            with self.subTest(why):
                shutil.rmtree(self.dir / "repo", ignore_errors=True)
                root = self.repo()
                start = self.rev(root)
                self.add(root, path, text)
                with self.assertRaisesRegex(e2e_db.db_dump.DumpError, why):
                    e2e_db.ancestor_keys(root, "distributed", start)
        # A folder named migrations outside futureagi/ is never treated as a
        # Django migration by forward_only, and unlisted files under
        # e2e/stack/backend/ do not enter the key at all.
        settings = e2e_db.schema_settings()
        self.assertIn(
            "outside a migrations folder",
            settings.forward_only(
                root,
                {},
                {
                    "e2e/stack/backend/migrations/0002_a.py": b"100644 blob a\te2e/stack/backend/migrations/0002_a.py"
                },
                e2e_db.MIGRATE_SETTINGS,
            ),
        )
        shutil.rmtree(self.dir / "repo")
        root = self.repo()
        start = self.rev(root)
        before = e2e_db.inputs_key(root, "distributed")
        self.add(root, "e2e/stack/backend/migrations/0002_a.py")
        self.assertEqual(e2e_db.inputs_key(root, "distributed"), before)

    def test_no_more_keys_than_the_fetch_tries(self):
        root = self.repo()
        for number in range(2, 7):
            start = self.add(root, f"{self.MIGRATIONS}000{number}_a.py")
        self.add(root, self.MIGRATIONS + "0009_a.py")
        self.assertEqual(
            len(e2e_db.ancestor_keys(root, "distributed", start)), e2e_db.ANCESTOR_KEYS
        )

    SETTINGS = textwrap.dedent(
        """\
        import os

        from tfc.settings.helpers import TIMEOUT, unrelated

        DEBUG = False
        _apps = ["accounts"]
        INSTALLED_APPS = [*_apps]
        if os.getenv("EE"):
            INSTALLED_APPS.append("ee.usage")


        def _db(host):
            return {"HOST": host, "OPTIONS": {"connect_timeout": TIMEOUT}}


        DATABASES = {"default": _db(os.getenv("PG_HOST", "pg"))}
        CACHE_TIMEOUT = 30


        def _extra():
            INSTALLED_APPS.append("y")


        def _setup():
            _extra()


        _setup()
        _d = DATABASES["default"]
        _d["NAME"] = "tfc"
        """
    )
    HELPERS = "TIMEOUT = 10\nunrelated = 1\n"

    def settings_repo(self):
        root = self.repo()
        (root / "futureagi/tfc/settings/settings.py").write_text(self.SETTINGS)
        (root / "futureagi/tfc/settings/helpers.py").write_text(self.HELPERS)
        (root / "futureagi/tfc/settings/test.py").write_text(
            "from .settings import *\n"
        )
        (root / "futureagi/tfc/settings/__init__.py").write_text("# Settings\n")
        self.commit(root)
        return root, self.rev(root)

    def test_a_settings_change_the_migrate_does_not_read_restores(self):
        changes = {
            "another setting": (
                "settings.py",
                "CACHE_TIMEOUT = 30",
                "CACHE_TIMEOUT = 60",
            ),
            "a new setting": ("settings.py", "DEBUG = False", "DEBUG = False\nNEW = 1"),
            "a comment in what builds the apps": (
                "settings.py",
                '_apps = ["accounts"]',
                '# the core apps\n_apps = ["accounts"]',
            ),
            "a name the settings import but no schema setting reads": (
                "helpers.py",
                "unrelated = 1",
                "unrelated = 2",
            ),
            "a module no E2E migrate imports": (
                "test.py",
                "from .settings import *\n",
                "from .settings import *\nDATABASES = {}\n",
            ),
        }
        for what, (name, old, new) in changes.items():
            with self.subTest(what):
                shutil.rmtree(self.dir / "repo", ignore_errors=True)
                root, start = self.settings_repo()
                path = root / "futureagi/tfc/settings" / name
                self.add(root, path, path.read_text().replace(old, new, 1))
                # With a migration too: the boot's migrate applies it.
                self.add(root, self.MIGRATIONS + "0002_a.py")
                for stack in e2e_db.STACKS:
                    self.assertEqual(
                        e2e_db.ancestor_keys(root, stack, start),
                        [e2e_db.inputs_key(root, stack, start)],
                    )

    def test_a_settings_change_the_migrate_reads_stops_the_search(self):
        why = "settings.py changes what builds the settings migrate reads"
        changes = {
            "an installed app": ('_apps = ["accounts"]', '_apps = ["accounts", "x"]'),
            "an app added under a condition": (
                'INSTALLED_APPS.append("ee.usage")',
                'INSTALLED_APPS.append("ee.licensing")',
            ),
            "a helper the database is built from": (
                '{"HOST": host,',
                '{"HOST": host, "NAME": "other",',
            ),
            "a def that changes the apps when called": (
                "CACHE_TIMEOUT = 30",
                "def _more():\n    INSTALLED_APPS.append('x')\n\n\n_more()",
            ),
            "a helper returning an alias of the apps mutated at top level": (
                "CACHE_TIMEOUT = 30",
                "def _get_apps():\n    return INSTALLED_APPS\n\n\ndef _wrap():\n    return _get_apps()\n\n\n_alias = _wrap()\n_alias.append('b')",
            ),
            "a write that can bind any name": (
                "CACHE_TIMEOUT = 30",
                "globals().update({'CACHE_TIMEOUT': 30})",
            ),
            "a schema setting of its own": (
                "CACHE_TIMEOUT = 30",
                "MIGRATION_MODULES = {'accounts': None}",
            ),
            "a call handed the apps": ("CACHE_TIMEOUT = 30", "_check(INSTALLED_APPS)"),
            "a keyword argument": ("CACHE_TIMEOUT = 30", "_check(apps=INSTALLED_APPS)"),
            "a def reached through another def": (
                'INSTALLED_APPS.append("y")',
                'INSTALLED_APPS.append("z")',
            ),
            "an alias of the database": ('_d["NAME"] = "tfc"', '_d["NAME"] = "x"'),
            "an alias of what the apps are built from": (
                "CACHE_TIMEOUT = 30",
                "_x = _apps\n_x.append('evil')",
            ),
            "a lambda that changes the apps when called": (
                "CACHE_TIMEOUT = 30",
                "_add = lambda: INSTALLED_APPS.append('x')\n_add()",
            ),
            "a def's local alias of the apps": (
                "CACHE_TIMEOUT = 30",
                "def _f():\n    x = INSTALLED_APPS\n    x.append('a')\n\n\n_f()",
            ),
            "a class body": (
                "CACHE_TIMEOUT = 30",
                "class _X:\n    INSTALLED_APPS.append('a')",
            ),
            "an import the apps are built from": (
                "import os",
                "import os\nfrom tfc.settings.helpers import *",
            ),
        }
        for what, (old, new) in changes.items():
            with self.subTest(what):
                shutil.rmtree(self.dir / "repo", ignore_errors=True)
                root, start = self.settings_repo()
                path = root / "futureagi/tfc/settings/settings.py"
                self.assertIn(old, self.SETTINGS)
                self.add(root, path, self.SETTINGS.replace(old, new, 1))
                with self.assertRaisesRegex(e2e_db.db_dump.DumpError, why):
                    e2e_db.ancestor_keys(root, "distributed", start)
        # What a schema setting reads, in a module the settings import.
        root, start = self.settings_repo()
        helpers = root / "futureagi/tfc/settings/helpers.py"
        self.add(root, helpers, "TIMEOUT = 20\nunrelated = 1\n")
        with self.assertRaisesRegex(
            e2e_db.db_dump.DumpError, "helpers.py changes what builds"
        ):
            e2e_db.ancestor_keys(root, "standalone", start)
        # The same, imported relative to tfc; and a module named at run time.
        shutil.rmtree(self.dir / "repo")
        root, _start = self.settings_repo()
        settings = root / "futureagi/tfc/settings/settings.py"
        start = self.add(
            root,
            settings,
            self.SETTINGS.replace(
                "from tfc.settings.helpers", "from ..settings.helpers"
            ),
        )
        self.add(root, helpers, "TIMEOUT = 20\nunrelated = 1\n")
        with self.assertRaisesRegex(
            e2e_db.db_dump.DumpError, "helpers.py changes what builds"
        ):
            e2e_db.ancestor_keys(root, "distributed", start)
        shutil.rmtree(self.dir / "repo")
        root, start = self.settings_repo()
        self.add(
            root,
            settings,
            self.SETTINGS
            + "INSTALLED_APPS += importlib.import_module('tfc.settings.x').APPS\n",
        )
        with self.assertRaisesRegex(
            e2e_db.db_dump.DumpError, "imports a module named at run time"
        ):
            e2e_db.ancestor_keys(root, "distributed", start)
        # The package's __init__.py runs before any settings module: all of it.
        shutil.rmtree(self.dir / "repo")
        root, start = self.settings_repo()
        self.add(root, root / "futureagi/tfc/settings/__init__.py", "X = 1\n")
        with self.assertRaisesRegex(
            e2e_db.db_dump.DumpError, "__init__.py changes what builds"
        ):
            e2e_db.ancestor_keys(root, "distributed", start)
        # A file that does not parse, and a module the settings import that
        # is gone, are never read as unchanged.
        shutil.rmtree(self.dir / "repo")
        root, start = self.settings_repo()
        self.add(root, root / "futureagi/tfc/settings/settings.py", "DEBUG = (")
        with self.assertRaisesRegex(e2e_db.db_dump.DumpError, "does not parse"):
            e2e_db.ancestor_keys(root, "distributed", start)
        shutil.rmtree(self.dir / "repo")
        root, start = self.settings_repo()
        helpers = root / "futureagi/tfc/settings/helpers.py"
        helpers.unlink()
        self.commit(root)
        with self.assertRaisesRegex(
            e2e_db.db_dump.DumpError, "helpers.py is changed or deleted"
        ):
            e2e_db.ancestor_keys(root, "distributed", start)
        # A settings change does not excuse a changed migration.
        shutil.rmtree(self.dir / "repo")
        root, start = self.settings_repo()
        path = root / "futureagi/tfc/settings/settings.py"
        (root / self.MIGRATIONS / "0001_initial.py").write_text("two")
        self.add(root, path, self.SETTINGS.replace("= 30", "= 60"))
        with self.assertRaisesRegex(
            e2e_db.db_dump.DumpError, "0001_initial.py is changed or deleted"
        ):
            e2e_db.ancestor_keys(root, "distributed", start)

    def test_the_real_settings_keep_most_changes_out_of_the_schema_part(self):
        # A star import or a write by name in settings.py would put all of it
        # in the part the migrate reads, and every settings change would
        # migrate from zero again. Read from the committed files.
        source = (ROOT / "futureagi/tfc/settings/settings.py").read_bytes()
        settings = e2e_db.schema_settings()
        part, imports, _reads = settings.settings_slice(
            source, settings.SCHEMA_SETTINGS
        )
        dumps = "\n".join(part)
        for name in ("INSTALLED_APPS", "DATABASES", "AUTH_USER_MODEL"):
            self.assertIn(f"id='{name}'", dumps)
        self.assertLess(len(part), len(ast.parse(source).body) / 5)
        self.assertNotIn(settings.ALL, imports.values())
        # Same for futureagi/tfc/ee_loader.py: only functions imported by the
        # migrate settings slice (has_ee, is_cloud_env, ee_feature_enabled and
        # their helpers) enter the slice, keeping unrelated helpers out.
        ee_source = (ROOT / "futureagi/tfc/ee_loader.py").read_bytes()
        wanted = imports[settings.EE_LOADER_MODULE]
        self.assertTrue({"has_ee", "is_cloud_env"}.issubset(wanted))
        ee_part, _, _ = settings.settings_slice(ee_source, wanted)
        ee_dumps = "\n".join(ee_part)
        for name in ("has_ee", "is_cloud_env", "_is_oss_mode", "CLOUD_DEPLOYMENTS"):
            self.assertIn(name, ee_dumps)
        for name in (
            "api_schema_public",
            "USAGE_TEMPORAL_MODULES",
            "usage_event_consumer_available",
        ):
            self.assertNotIn(name, ee_dumps)

    def test_ee_loader_changes_outside_migrate_slice_keep_ancestor(self):
        ee_loader = textwrap.dedent(
            """\
            import os

            CLOUD_DEPLOYMENTS = frozenset({"us", "eu"})
            USAGE_TEMPORAL_MODULES = ("ee.usage",)


            def _is_oss_mode():
                return os.getenv("OSS") == "true"


            def has_ee():
                return not _is_oss_mode()


            def is_cloud_env():
                return os.getenv("CLOUD_DEPLOYMENT") in CLOUD_DEPLOYMENTS


            def api_schema_public():
                return not is_cloud_env()
            """
        )
        settings_src = (
            "from tfc.ee_loader import has_ee, is_cloud_env\n"
            + self.SETTINGS.replace(
                'if os.getenv("EE"):',
                "if has_ee() and not is_cloud_env():",
            )
        )
        shutil.rmtree(self.dir / "repo", ignore_errors=True)
        root = self.repo()
        (root / "futureagi/tfc/settings/settings.py").write_text(settings_src)
        (root / "futureagi/tfc/settings/helpers.py").write_text(self.HELPERS)
        (root / "futureagi/tfc/ee_loader.py").write_text(ee_loader)
        self.commit(root)
        start = self.rev(root)
        # Unrelated constant + uncalled helper edit keeps ancestor across both stacks.
        self.add(
            root,
            "futureagi/tfc/ee_loader.py",
            ee_loader.replace('("ee.usage",)', '("ee.usage", "ee.billing")').replace(
                "return not is_cloud_env()", "return False"
            ),
        )
        self.add(root, self.MIGRATIONS + "0002_a.py")
        for stack in e2e_db.STACKS:
            self.assertEqual(
                e2e_db.ancestor_keys(root, stack, start),
                [e2e_db.inputs_key(root, stack, start)],
            )
        # Schema-relevant edits, syntax errors, and deletion stop fail-closed.
        for label, mutated in (
            ("helper called by has_ee", ee_loader.replace('"true"', '"1"')),
            ("CLOUD_DEPLOYMENTS", ee_loader.replace('"eu"', '"ap"')),
            ("syntax error", "def broken(\n"),
        ):
            with self.subTest(label):
                shutil.rmtree(self.dir / "repo", ignore_errors=True)
                root = self.repo()
                (root / "futureagi/tfc/settings/settings.py").write_text(settings_src)
                (root / "futureagi/tfc/settings/helpers.py").write_text(self.HELPERS)
                (root / "futureagi/tfc/ee_loader.py").write_text(ee_loader)
                self.commit(root)
                start = self.rev(root)
                self.add(root, "futureagi/tfc/ee_loader.py", mutated)
                with self.assertRaisesRegex(e2e_db.db_dump.DumpError, "ee_loader.py"):
                    e2e_db.ancestor_keys(root, "distributed", start)
        shutil.rmtree(self.dir / "repo", ignore_errors=True)
        root = self.repo()
        (root / "futureagi/tfc/settings/settings.py").write_text(settings_src)
        (root / "futureagi/tfc/settings/helpers.py").write_text(self.HELPERS)
        (root / "futureagi/tfc/ee_loader.py").write_text(ee_loader)
        self.commit(root)
        start = self.rev(root)
        (root / "futureagi/tfc/ee_loader.py").unlink()
        self.commit(root)
        with self.assertRaisesRegex(
            e2e_db.db_dump.DumpError, "ee_loader.py is changed or deleted"
        ):
            e2e_db.ancestor_keys(root, "distributed", start)

    def test_the_command_line_prints_the_keys_or_says_why_it_migrates_from_zero(self):
        root = self.repo()
        start = self.rev(root)
        self.add(root, self.MIGRATIONS + "0002_a.py")
        code, printed = run_tool(
            "ancestor-keys", "distributed", start, "--root", str(root)
        )
        self.assertEqual(
            (code, printed), (0, e2e_db.inputs_key(root, "distributed", start) + "\n")
        )
        self.add(root, "futureagi/uv.lock", "other lock")
        code, printed = run_tool(
            "ancestor-keys", "distributed", start, "--root", str(root)
        )
        self.assertEqual(code, 1)
        self.assertRegex(
            printed,
            r"^dump-fallback: distributed: no ancestor to migrate forward from: "
            r"against commit [0-9a-f]{12}, futureagi/uv\.lock is changed or deleted; "
            r"migrating from zero\n$",
        )
        # History it cannot read is a miss too, never an error.
        code, printed = run_tool(
            "ancestor-keys", "distributed", "f" * 40, "--root", str(root)
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            printed,
            "dump-fallback: distributed: could not read the history "
            "(CalledProcessError); migrating from zero\n",
        )


class RecordTest(Workspace):
    def saved(self, recipe=KEY + "-pg160004"):
        out = self.dir / "record"
        out.mkdir()
        dump = self.gz("fresh.sql.gz", samples.sql())
        e2e_db.write_record(out, dump, "a" * 64, recipe)
        return out

    def test_a_written_record_verifies_and_gives_its_recipe(self):
        out = self.saved()
        self.assertEqual(
            sorted(p.name for p in out.iterdir()),
            ["checksums", "dump.sql.gz", "preseed", "recipe"],
        )
        self.assertEqual(e2e_db.verify(out, KEY), KEY + "-pg160004")
        # The same four files and the same checksum lines as the backend's record.
        sums = "".join(
            f"{hashlib.sha256((out / name).read_bytes()).hexdigest()}  {name}\n"
            for name in ("dump.sql.gz", "preseed", "recipe")
        )
        self.assertEqual((out / "checksums").read_text(), sums)

    def test_a_record_that_is_changed_odd_or_for_another_key_is_refused(self):
        def tamper(name, text):
            return lambda out: (out / name).write_text(text)

        cases = {
            "changed dump": tamper("dump.sql.gz", "other"),
            "changed digest": tamper("preseed", "b" * 64 + "\n"),
            "extra file": tamper("extra", "x"),
            "missing file": lambda out: (out / "preseed").unlink(),
            "a link": lambda out: (
                (out / "preseed").unlink(),
                (out / "preseed").symlink_to(out / "recipe"),
            ),
        }
        for name, change in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.dir / "record", ignore_errors=True)
                out = self.saved()
                change(out)
                with self.assertRaises(e2e_db.db_dump.DumpError):
                    e2e_db.verify(out, KEY)
        shutil.rmtree(self.dir / "record")
        out = self.saved()
        with self.assertRaises(e2e_db.db_dump.DumpError):
            e2e_db.verify(out, "e2e-migrated-db-v1-" + "2" * 40)
        shutil.rmtree(out)
        with self.assertRaises(e2e_db.db_dump.DumpError):
            e2e_db.verify(self.saved(recipe=KEY + "-other"), KEY)

    def test_the_command_line_reports_a_bad_record_without_a_traceback(self):
        out = self.saved()
        (out / "dump.sql.gz").write_text("other")
        code, text = run_tool("verify", str(out), KEY)
        self.assertEqual(code, 1)
        self.assertIn("::error title=E2E database dump::", text)


class DifferingTest(Workspace):
    def test_it_names_the_tables_and_never_a_value(self):
        first = self.gz("a.sql.gz", samples.sql())
        again = self.gz(
            "b.sql.gz", samples.sql(token="tokenB", seeds=samples.SEEDS_AGAIN)
        )
        self.assertEqual(e2e_db.differing(first, again), [])
        secret = "s3cret-value"
        other = self.gz(
            "c.sql.gz",
            samples.sql(seeds=(samples.SEEDS[0], samples.SEEDS[1] + secret)),
        )
        self.assertEqual(e2e_db.differing(first, other), ["public.some_seed"])
        code, text = run_tool("differing", str(first), str(other))
        self.assertEqual((code, text), (0, "public.some_seed\n"))
        self.assertNotIn(secret, text)

    def test_a_schema_difference_and_the_ledger_are_named_too(self):
        first = self.gz("a.sql.gz", samples.sql())
        schema = self.gz("b.sql.gz", samples.sql(body="  PERFORM 1;"))
        ledger = self.gz(
            "c.sql.gz",
            samples.sql(rows=samples.ROWS + ("3\ttracer\t0003\t2026-11-21",)),
        )
        self.assertEqual(e2e_db.differing(first, schema), ["(schema)"])
        self.assertIn("public.django_migrations", e2e_db.differing(first, ledger))


class WhatADumpDoesNotCarryTest(Workspace):
    def test_roles_grants_and_database_settings_are_found(self):
        folder = self.dir / "futureagi/app/migrations"
        folder.mkdir(parents=True)
        (folder / "__init__.py").write_text("")
        # Samples for the search, put together from words. The update-safety
        # gate reads source files for statements like these and asks for a
        # reviewed declaration; none of these ever runs.
        table, who = "some_table", "reader"
        statements = tuple(
            " ".join(words)
            for words in (
                ("GRANT", "SELECT", "ON", table, "TO", who),
                ("revoke", "all", "on", table, "from", who),
                ("CREATE", "ROLE", who),
                ("CREATE", "USER", who),
                ("ALTER", "ROLE", who, "SET search_path = x"),
                ("ALTER", "DATABASE", "futureagi", "SET timezone TO 'UTC'"),
                ("ALTER", "SYSTEM", "SET work_mem = '1MB'"),
                ("ALTER", "TABLE", table, "OWNER", "TO", who),
            )
        )
        for number, statement in enumerate(statements):
            (folder / f"000{number}_x.py").write_text(
                f'operations = [migrations.RunSQL("{statement}")]\n'
            )
        (folder / "0100_fine.py").write_text(
            '# granted_by, owner, a user role field, "grant access on request"\n'
            "# and the like are not SQL\n"
            'operations = [migrations.AddField("grant", "granted_to_user", None)]\n'
        )
        found = e2e_db.not_carried(self.dir / "futureagi")
        self.assertEqual(
            sorted(path.name for path, _ in found),
            [f"000{number}_x.py" for number in range(len(statements))],
        )

    def test_no_migration_of_this_checkout_writes_what_a_dump_leaves_out(self):
        # The dump is taken without owners and privileges, of one database. A
        # grant, a role or a setting stored on the database would be missing
        # on every leg that restores it, with no error. If this fails, the
        # restoring legs need that statement applied another way before the
        # migration can land.
        found = e2e_db.not_carried(ROOT / "futureagi")
        self.assertEqual(
            [(str(path.relative_to(ROOT)), what) for path, what in found],
            [],
            "A migration writes something a restored dump does not carry "
            "(see NOT_CARRIED in futureagi/.ci/e2e_db.py). A leg that restores "
            "the saved dump would lack it, with no error.",
        )


class ReceiverTest(Workspace):
    """The dump stops before post_migrate: every receiver runs on the boot."""

    # The project's post_migrate receivers. A leg that restores the dump gets
    # their rows only from its stack's own migrate, which applies nothing.
    KNOWN = [
        ("agent_playground/apps.py", "_seed_after_migrate"),
        ("ee/falcon_ai/apps.py", "_sync_after_migrate"),
        ("ee/usage/apps.py", "self.create_usage_entries_after_migrate"),
        ("model_hub/apps.py", "_seed_prompt_labels_after_migrate"),
        ("omega_hub/apps.py", "ensure_checker_presence_after_migrate"),
        ("omega_hub/apps.py", "provision_after_migrate"),
        ("omega_rollout/apps.py", "_seed_selfhost_defaults_post_migrate"),
        (
            "tfc/management/commands/bootstrap_install.py",
            "_seed_prompt_labels_after_migrate",
        ),
        ("tracer/apps.py", "_encrypt_monitor_webhooks_after_migrate"),
    ]

    def test_the_projects_post_migrate_receivers_are_these(self):
        self.assertEqual(
            e2e_db.post_migrate_receivers(ROOT / "futureagi"),
            self.KNOWN,
            "A post_migrate receiver was added, moved or removed. The saved E2E "
            "dump stops before post_migrate, so on a leg that restores it the "
            "receiver runs only from the boot's own migrate, which applies no "
            "migration. The receiver must do its work then too: never only when "
            "its own migrations were just applied, never by reading the plan. "
            "Check that, then update KNOWN in futureagi/.ci/test_e2e_db.py.",
        )

    def test_the_search_finds_each_way_of_connecting_one(self):
        folder = self.dir / "app"
        (folder / "tests").mkdir(parents=True)
        (folder / "apps.py").write_text(
            "post_migrate.connect(\n    seed_one,\n    sender=self,\n)\n"
            "signals.post_migrate.connect(self.seed_two)\n"
        )
        (folder / "signals.py").write_text(
            "@receiver(post_migrate, sender=X)\ndef seed_three(sender, **kwargs):\n    pass\n"
        )
        (folder / "tests/test_apps.py").write_text("post_migrate.connect(fake)\n")
        (folder / "test_more.py").write_text("post_migrate.connect(fake)\n")
        self.assertEqual(
            e2e_db.post_migrate_receivers(self.dir),
            [
                ("app/apps.py", "seed_one"),
                ("app/apps.py", "self.seed_two"),
                ("app/signals.py", "seed_three"),
            ],
        )


class OutsideTest(unittest.TestCase):
    """Migrations that write outside Postgres: the dump holds them as applied."""

    # A leg that restores the dump never runs these: its boot's migrate finds
    # them applied. Each one's effect has to reach the stack another way.
    KNOWN = {
        # Both stacks set FI_SKIP_TRAJECTDB_MIGRATION=1; their bootstraps apply
        # the TrajectDB schema on every start.
        "tracer/migrations/0078_ch25_apply_schema.py": "skipped",
        # Bridged by CI until the start-up registers them: on Distributed,
        # e2e-db-restore.sh adds them with Temporal's CLI (the stack refuses
        # the migration's own command outside migrate). Standalone's Temporal
        # starts with them. The product change that registers them at start-up
        # deletes the bridge (e2e_db.BRIDGES).
        "tracer/migrations/0093_register_eval_task_search_attributes.py": (
            "bridged by CI until the start-up registers them"
        ),
        # Reads TrajectDB only for queue items, and a new database has none.
        "model_hub/migrations/0117_backfill_queueitem_project.py": "nothing",
        # Clears cached Redis keys, and a new stack's Redis is empty.
        "ee/usage/migrations/0023_unlock_features_free_tier.py": "nothing",
        "ee/usage/migrations/0044_grandfather_existing_org_security_and_retention.py": (
            "nothing"
        ),
        "ee/usage/migrations/0045_epoch_monthly_spend_to_usd_credits.py": "nothing",
    }
    OUTSIDE = re.compile(
        r"^\s*(?:from|import)\s+[\w.]*\b(?:temporalio|temporal|trajectdb|redis|"
        r"celery|requests|httpx|boto3|botocore|minio|kafka)\b"
        r"|\bget_redis\(|\.apply_async\(|\.delay\(",
        re.M,
    )

    def outside(self, root):
        found = []
        for path in sorted(root.glob("**/migrations/*.py")):
            text = path.read_text()
            if "node_modules" not in path.parts and "RunPython" in text:
                if self.OUTSIDE.search(text):
                    found.append(path.relative_to(root).as_posix())
        return found

    def test_the_migrations_that_write_outside_postgres_are_these(self):
        self.assertEqual(
            self.outside(ROOT / "futureagi"),
            sorted(self.KNOWN),
            "A migration that reaches Temporal, TrajectDB, Redis or another "
            "store outside Postgres was added or removed. The saved E2E dump "
            "holds it only as applied, so a leg that restores the dump never "
            "runs it. First choice: make each stack's start-up do the same "
            "work on every start. Only if that cannot be done, replay it in "
            "futureagi/.ci/e2e-db-restore.sh. Or show it does nothing on a new "
            "stack. Then update KNOWN in futureagi/.ci/test_e2e_db.py.",
        )

    def test_the_search_finds_each_way_of_reaching_out(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = pathlib.Path(tmp.name) / "app/migrations"
        folder.mkdir(parents=True)
        body = "from django.db import migrations\nops = [migrations.RunPython(f)]\n"
        samples_ = {
            "0001_a.py": "    from tfc.temporal.x import y\n",
            "0002_b.py": "from tracer.services.trajectdb import get_trajectdb_client\n",
            "0003_c.py": "    r = get_redis()\n",
            "0004_d.py": "    task.delay(1)\n",
            "0005_e.py": "    import requests\n",
            # A model named after a store is not reaching it.
            "0006_f.py": "    model_name='trajectdbannotation'\n",
        }
        for name, line in samples_.items():
            (folder / name).write_text(body + line)
        (folder / "0007_g.py").write_text(
            "from tfc.temporal import x\n"
        )  # no RunPython
        self.assertEqual(
            self.outside(pathlib.Path(tmp.name)),
            [f"app/migrations/{n}" for n in sorted(samples_)[:5]],
        )

    def test_each_stack_makes_the_effects_the_dump_cannot_hold(self):
        compose = (ROOT / "docker-compose.distributed.yml").read_text()
        self.assertIn('  FI_SKIP_TRAJECTDB_MIGRATION: "1"\n', compose)
        bootstrap = (ROOT / "deploy/standalone/bin/bootstrap.py").read_text()
        self.assertIn(
            'os.environ.setdefault("FI_SKIP_TRAJECTDB_MIGRATION", "1")', bootstrap
        )
        self.assertIn("steps.register_search_attributes(log)", bootstrap)
        script = RESTORE.read_text()
        self.assertIn(e2e_db.BRIDGES["distributed"], script)
        self.assertIn('"$here/../tfc/temporal/eval_tasks/search_attributes.py"', script)

    def test_the_bridge_can_create_every_attribute_the_product_defines(self):
        # Fails when the product's file holds anything the bridge cannot make.
        found = e2e_db.search_attributes(ROOT / "futureagi" / e2e_db.SEARCH_ATTRIBUTES)
        self.assertEqual(
            found,
            [
                ("EvalTaskOrgId", "Keyword"),
                ("EvalTaskProjectId", "Keyword"),
                ("EvalTaskRunType", "Keyword"),
                ("EvalTaskStatus", "Keyword"),
            ],
        )

    def test_the_reader_refuses_what_the_bridge_cannot_create(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = pathlib.Path(tmp.name) / "search_attributes.py"
        head = "from temporalio.common import SearchAttributeKey\n"
        for body in (
            'X = SearchAttributeKey.for_int("EvalTaskCount")\n',
            "NAME = 'EvalTaskOrgId'\nX = SearchAttributeKey.for_keyword(NAME)\n",
            'X = SearchAttributeKey.for_keyword("bad name")\n',
            "",
        ):
            with self.subTest(body=body):
                path.write_text(head + body)
                with self.assertRaises(ValueError):
                    e2e_db.search_attributes(path)
        path.write_text(head + 'A = SearchAttributeKey.for_keyword("EvalTaskOrgId")\n')
        self.assertEqual(e2e_db.search_attributes(path), [("EvalTaskOrgId", "Keyword")])
        self.assertEqual(
            run_tool("search-attributes", str(path)), (0, "EvalTaskOrgId\n")
        )

    def test_the_bridges_address_and_namespace_are_the_stacks_own(self):
        compose = (ROOT / "docker-compose.distributed.yml").read_text()
        self.assertIn("  TEMPORAL_HOST: temporal:7233\n", compose)
        self.assertIn("  TEMPORAL_NAMESPACE: ${TEMPORAL_NAMESPACE:-default}\n", compose)
        # Nothing in the E2E stack moves the namespace off its default.
        for path in ("e2e/stack/e2e.env", "e2e/stack/docker-compose.e2e.yml"):
            self.assertNotIn("TEMPORAL_NAMESPACE", (ROOT / path).read_text(), path)
        at = "--address temporal:7233 --namespace default"
        self.assertIn("at=(" + at + ")", RESTORE.read_text())
        workflow = (ROOT / ".github/workflows/e2e-ci.yml").read_text()
        self.assertIn("search-attribute list " + at + ' 2> "$errors"); then', workflow)

    def test_the_bridge_only_lists_and_creates(self):
        verbs = re.findall(r'"\$\{cli\[@\]\}" (\S+)', RESTORE.read_text())
        self.assertEqual(sorted(set(verbs)), ["create", "list"])
        self.assertNotRegex(
            RESTORE.read_text(), r"search-attribute (remove|update|delete)"
        )


class PinPlaceTest(unittest.TestCase):
    """The pins above run on every pull request (including a migration or a
    receiver alone): Backend CI's policy-self-test job runs every
    futureagi/.ci/test_*.py and gates Backend Tests Pass."""

    def test_backend_ci_runs_these_tests_on_every_code_change(self):
        text = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        on = text.split("\non:\n", 1)[1].split("\njobs:\n", 1)[0]
        pr = on.split("  pull_request:\n", 1)[1].split("\n  push:\n", 1)[0]
        # No path filter: every pull request starts the workflow.
        self.assertNotIn("paths", pr)
        jobs = text.split("\njobs:\n", 1)[1]
        policy = jobs[
            jobs.index("\n  policy-self-test:\n") : jobs.index("\n  changes:\n")
        ]
        # Unconditional on every non-cancelled run (in parallel with plan so
        # it does not block the 45 test shards), and required by backend-tests.
        self.assertIn("    if: ${{ !cancelled() }}\n", policy)
        step = policy.split(
            "      - name: Test CI asset verification and failure paths\n", 1
        )[1].split("\n      - ", 1)[0]
        self.assertNotIn("if:", step)
        self.assertIn(
            "run: python3 -I -m unittest discover -s futureagi/.ci -p 'test_*.py' -v",
            step,
        )
        gate = jobs[jobs.index("\n  backend-tests:\n") :]
        self.assertIn('.["policy-self-test"].result == "success"', gate)

    def test_a_migration_or_a_receiver_alone_runs_the_backend_suite(self):
        scope = runpy.run_path(str(ROOT / ".github/scripts/ci_scope.py"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = pathlib.Path(tmp.name)

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(work), *NO_BACKGROUND_GIT, *args], text=True
            ).strip()

        git("init", "-q", "-b", "dev")
        git("config", "user.name", "fixture")
        git("config", "user.email", "fixture@example.invalid")
        (work / "README.md").write_text("x\n")
        git("add", "-A")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(work)
        for path, text in (
            (
                "futureagi/tracer/migrations/0200_reach_out.py",
                "from tfc.temporal import x\n",
            ),
            ("futureagi/model_hub/apps.py", "post_migrate.connect(seed)\n"),
        ):
            with self.subTest(path=path):
                git("checkout", "-q", "-B", "candidate", base)
                (work / path).parent.mkdir(parents=True, exist_ok=True)
                (work / path).write_text(text)
                git("add", "-A")
                git("commit", "-qm", "candidate")
                head = git("rev-parse", "HEAD")
                # A queue entry under the narrowing mode: the narrowest case.
                result = scope["plan"]("merge_group", head, base, head, "qualified")
                self.assertTrue(result["flags"]["backend"], result)


class SwitchTest(Workspace):
    """E2E_DB_REUSE: which stacks restore, and what the plan job prints."""

    TOTALS = {"distributed": 8, "standalone": 6}
    BOTH_FOUND = {
        "distributed": {"key": "kd", "found": True},
        "standalone": {"key": "ks", "found": True},
    }

    def decide(
        self, switch, totals=None, db=None, bridged=tuple(e2e_db.BRIDGES), forward=True
    ):
        """The plan's lines, and each stack's answer (ConsumerTest: the consumers')."""
        lines, result = e2e_db.plan(
            switch,
            totals or self.TOTALS,
            self.BOTH_FOUND if db is None else db,
            bridged,
            forward,
        )
        return lines, {
            stack: entry["restore"]
            for stack, entry in result.items()
            if stack not in e2e_db.CONSUMERS
        }

    def test_unset_empty_or_blank_is_off_for_every_stack(self):
        for value in (None, "", " ", ",", " , "):
            with self.subTest(value=value):
                lines, restores = self.decide(value)
                self.assertEqual(restores, {"distributed": False, "standalone": False})
                self.assertIn("E2E_DB_REUSE is not set", lines[0])

    def test_only_the_named_stacks_restore(self):
        _lines, restores = self.decide("distributed")
        self.assertEqual(restores, {"distributed": True, "standalone": False})
        _lines, restores = self.decide(" standalone , distributed ")
        self.assertEqual(restores, {"distributed": True, "standalone": True})
        # Names are exact: a stack is named only by its own name.
        _lines, restores = self.decide("Distributed,distributed-x")
        self.assertEqual(restores, {"distributed": False, "standalone": False})

    def test_an_unknown_name_warns_quoting_it_and_the_known_names_still_apply(self):
        lines, restores = self.decide("distributed,standalon")
        self.assertEqual(restores, {"distributed": True, "standalone": False})
        warnings = [line for line in lines if line.startswith("::warning")]
        self.assertEqual(len(warnings), 1, lines)
        self.assertIn("'standalon'", warnings[0])
        self.assertIn("It is ignored", warnings[0])

    def test_the_value_read_and_each_stacks_decision_are_printed(self):
        lines, _ = self.decide("distributed")
        self.assertEqual(lines[0], "E2E_DB_REUSE is 'distributed'.")
        self.assertTrue(lines[1].startswith("distributed: restores the saved dump"))
        self.assertIn(
            "standalone: migrates from zero: E2E_DB_REUSE does not name it", lines[2]
        )

    def test_a_value_that_could_hold_a_workflow_command_is_never_printed(self):
        lines, restores = self.decide("distributed,::error::x\n::warning::y")
        self.assertEqual(restores["distributed"], True)
        joined = "\n".join(lines)
        self.assertNotIn("::error", joined)
        self.assertNotIn("::warning::y", joined)
        self.assertIn("a name with other characters", joined)

    def test_no_saved_dump_means_no_restore(self):
        db = {**self.BOTH_FOUND, "distributed": {"key": "kd", "found": False}}
        lines, restores = self.decide("distributed,standalone", db=db)
        self.assertEqual(restores, {"distributed": False, "standalone": True})
        self.assertIn(
            "distributed: migrates from zero: no saved dump", "\n".join(lines)
        )
        # A stack the fetch never answered for has nothing to restore either.
        _lines, restores = self.decide("distributed", db={})
        self.assertEqual(restores, {"distributed": False, "standalone": False})

    def test_a_stack_without_a_zero_leg_and_a_control_leg_never_restores(self):
        for total, expected in ((1, False), (2, False), (3, True)):
            with self.subTest(total=total):
                _lines, restores = self.decide(
                    "distributed", totals={"distributed": total}
                )
                self.assertEqual(restores, {"distributed": expected})

    def test_distributed_never_restores_without_its_bridge_whatever_the_switch(self):
        lines, restores = self.decide("distributed,standalone", bridged=())
        self.assertEqual(restores, {"distributed": False, "standalone": True})
        self.assertIn(
            "distributed: migrates from zero: this commit's restore step cannot add "
            "Temporal's eval-task search attributes (migration tracer 0093).",
            lines,
        )
        # The command line reads the bridges from the restore step it is given.
        out = self.dir / "db.json"
        script = self.dir / "restore.sh"
        script.write_text("#!/usr/bin/env bash\nsay restored\n")
        both = json.dumps(self.BOTH_FOUND)
        for given, expected in ((script, False), (RESTORE, True), (None, False)):
            with self.subTest(script=given):
                extra = ["--restore-script", str(given)] if given else []
                code, printed = run_tool(
                    "plan",
                    "distributed",
                    json.dumps(self.TOTALS),
                    both,
                    str(out),
                    *extra,
                )
                self.assertEqual(code, 0, printed)
                self.assertIs(
                    json.loads(out.read_text())["distributed"]["restore"], expected
                )

    def test_the_command_line_writes_the_result_and_names_only_known_stacks(self):
        out = self.dir / "db.json"
        code, printed = run_tool(
            "plan",
            "distributed,nope",
            '{"distributed": 8}',
            '{"distributed": {"key": "kd", "found": true}}',
            str(out),
            "--restore-script",
            str(RESTORE),
        )
        self.assertEqual(code, 0, printed)
        self.assertEqual(
            json.loads(out.read_text()),
            {
                "distributed": {"key": "kd", "found": True, "restore": True},
                "error-feed": {"key": "kd", "found": True, "restore": False},
            },
        )
        # Compact: the workflow finds '"restore":true' in it as text.
        self.assertIn('"restore":true', out.read_text())
        self.assertIn("::warning", printed)
        self.assertEqual(
            run_tool("named", "standalone,nope, distributed"),
            (0, "standalone distributed\n"),
        )
        code, printed = run_tool("plan", "distributed", "not json", "{}", str(out))
        self.assertEqual(code, 1)
        self.assertIn("::error", printed)

    ANCESTOR = {"key": "kd", "found": True, "dump": "ka"}

    def test_an_ancestors_dump_restores_only_where_the_restore_step_can(self):
        db = {"distributed": self.ANCESTOR}
        lines, result = e2e_db.plan(
            "distributed", {"distributed": 8}, db, e2e_db.BRIDGES, True
        )
        self.assertEqual(
            result["distributed"],
            {"key": "kd", "found": True, "restore": True, "dump": "ka"},
        )
        self.assertIn(
            "distributed: restores an ancestor's saved dump", "\n".join(lines)
        )
        # A commit whose legs cannot restore another key's dump: from zero.
        lines, restores = self.decide("distributed", db=db, forward=False)
        self.assertEqual(restores["distributed"], False)
        self.assertIn("cannot restore a dump saved under another key", "\n".join(lines))
        # The command line reads that from the restore step, as the bridges.
        out = self.dir / "db.json"
        script = self.dir / "restore.sh"
        script.write_text(e2e_db.BRIDGES["distributed"])
        for given, expected in ((RESTORE, True), (script, False)):
            with self.subTest(script=given):
                code, printed = run_tool(
                    "plan",
                    "distributed",
                    '{"distributed": 8}',
                    json.dumps(db),
                    str(out),
                    "--restore-script",
                    str(given),
                )
                self.assertEqual(code, 0, printed)
                self.assertIs(
                    json.loads(out.read_text())["distributed"]["restore"], expected
                )

    def test_an_exact_dump_keeps_the_plans_old_shape(self):
        # The legs read `dump` only when it is there: an exact dump has none.
        _lines, result = e2e_db.plan(
            "distributed", {"distributed": 8}, self.BOTH_FOUND, e2e_db.BRIDGES, True
        )
        self.assertEqual(
            result["distributed"], {"key": "kd", "found": True, "restore": True}
        )


class ConsumerTest(unittest.TestCase):
    """Error Feed restores the Distributed dump, when the switch names it."""

    def answer(
        self, switch="error-feed", db=None, bridged=tuple(e2e_db.BRIDGES), forward=True
    ):
        db = {"distributed": {"key": "kd", "found": True}} if db is None else db
        lines, result = e2e_db.plan(switch, {"distributed": 8}, db, bridged, forward)
        return "\n".join(lines), result["error-feed"]

    def test_error_feed_restores_distributeds_dump_on_its_own_name(self):
        lines, entry = self.answer()
        self.assertEqual(entry, {"key": "kd", "found": True, "restore": True})
        self.assertIn(
            "error-feed: restores the saved distributed dump on every leg", lines
        )
        # Naming Distributed alone does not restore Error Feed's legs.
        _lines, entry = self.answer("distributed")
        self.assertIs(entry["restore"], False)
        # An ancestor's Distributed dump is Error Feed's too.
        _lines, entry = self.answer(
            db={"distributed": {"key": "kd", "found": True, "dump": "ka"}}
        )
        self.assertEqual(entry["dump"], "ka")
        self.assertIs(entry["restore"], True)

    def test_error_feed_migrates_from_zero_without_what_its_restore_needs(self):
        cases = {
            "no dump": {"db": {"distributed": {"key": "kd", "found": False}}},
            "no Distributed in this run": {"db": {}},
            "an old restore step": {"forward": False},
            "no bridge": {"bridged": ()},
        }
        for name, given in cases.items():
            with self.subTest(name):
                lines, entry = self.answer(**given)
                self.assertIs(entry["restore"], False)
                self.assertIn("error-feed: migrates from zero", lines)

    def test_the_switch_knows_error_feed_and_fetches_distributeds_dump_for_it(self):
        _lines, entry = self.answer("error-feed")
        self.assertNotIn("::warning", _lines)
        self.assertEqual(run_tool("named", "error-feed"), (0, "distributed\n"))
        self.assertEqual(
            run_tool("named", "error-feed,distributed,standalone"),
            (0, "distributed standalone\n"),
        )


class SummaryTest(Workspace):
    """The run summary counts what each leg of a restoring run did."""

    def leg(self, shard, result, attempt=1, stack="distributed", suite=None):
        folder = self.dir / f"db-reuse-{stack}-{shard}-attempt-{attempt}"
        folder.mkdir()
        tail = f"suite: {suite}\n" if suite else ""
        (folder / "e2e-db-result").write_text(result + "\n" + tail)

    def test_each_failed_leg_is_named_with_its_role(self):
        self.leg(1, "restored", suite="success")
        self.leg(2, "zero", suite="failure")
        self.leg(3, "restored", suite="failure")
        self.leg(4, "fell back: the restore failed", suite="failure")
        self.leg(5, "restored", suite="failure")
        table = e2e_db.summary(self.dir, "distributed", 6)
        failed = table.split("Failed legs:\n", 1)[1].split("\n\n")[0]
        self.assertEqual(
            failed.splitlines(),
            [
                "- shard 2: migrated from zero, by design",
                "- shard 3: restored the saved dump, and compared it with a fresh migrate",
                "- shard 4: migrated from zero after its restore fell back",
                "- shard 5: restored the saved dump",
            ],
        )
        self.assertTrue(table.endswith("\n\n" + e2e_db.RESTORED_FAILED))
        # Said plainly: a cause that is possible, and how to tell.
        self.assertEqual(
            e2e_db.RESTORED_FAILED,
            "A leg that restored the saved dump failed. A restored database that "
            "lacks something the stack needs is possible: the dump holds only "
            "Postgres, and the boot's migrate applies nothing on it. To tell: take "
            "this stack out of the E2E_DB_REUSE repository variable (or clear it), "
            "then re-run all jobs of this run. Every leg then migrates from zero. "
            "If the same tests pass, the saved database is the cause; if they fail "
            "the same way, it is not.",
        )
        self.assertNotIn("likely", table)

    def test_a_failure_only_on_legs_from_zero_says_nothing_of_the_dump(self):
        self.leg(1, "restored", suite="success")
        self.leg(2, "zero", suite="failure")
        table = e2e_db.summary(self.dir, "distributed", 3)
        self.assertIn("- shard 2: migrated from zero, by design", table)
        self.assertNotIn(e2e_db.RESTORED_FAILED, table)

    def test_a_run_with_no_failed_leg_lists_none(self):
        self.leg(1, "restored", suite="success")
        self.leg(2, "zero")
        self.assertNotIn("Failed legs", e2e_db.summary(self.dir, "distributed", 3))

    def test_the_last_attempt_decides_whether_a_leg_failed(self):
        self.leg(3, "restored", suite="failure")
        self.leg(3, "restored", attempt=2, suite="success")
        self.assertNotIn("Failed legs", e2e_db.summary(self.dir, "distributed", 3))

    def test_each_kind_is_counted_with_its_shards_and_reasons(self):
        self.leg(1, "restored")
        self.leg(2, "zero")
        self.leg(3, "restored")
        self.leg(4, "fell back: the restore failed")
        self.leg(5, "miss: Postgres version")
        self.leg(1, "restored", stack="standalone")
        table = e2e_db.summary(self.dir, "distributed", 6)
        self.assertIn("| restored | 2 | 1, 3 |", table)
        self.assertIn("| zero | 1 | 2 |", table)
        self.assertIn("| fell back | 1 | 4 |", table)
        self.assertIn("| miss | 1 | 5 |", table)
        # Only a run that has one shows a leg that could not be undone.
        self.assertNotIn("could not be undone", table)
        # A leg that left no result (it failed before the step, or was
        # cancelled) is shown, never counted as restored.
        self.assertIn("| no result | 1 | 6 |", table)
        self.assertIn("- shard 4: fell back: the restore failed", table)
        self.assertIn("- shard 5: miss: Postgres version", table)

    def test_a_leg_that_could_not_be_undone_is_counted_apart(self):
        self.leg(1, "restored", suite="success")
        self.leg(2, "fell back: the restore failed", suite="success")
        self.leg(3, "could not be undone: the restore failed", suite="failure")
        table = e2e_db.summary(self.dir, "distributed", 3)
        self.assertIn("| restored | 1 | 1 |", table)
        self.assertIn("| fell back | 1 | 2 |", table)
        self.assertIn("| could not be undone | 1 | 3 |", table)
        self.assertIn("- shard 3: could not be undone: the restore failed", table)
        self.assertIn(
            "- shard 3: stopped before its boot: its restore could not be undone",
            table,
        )
        self.assertNotIn("no result", table)
        self.assertNotIn(e2e_db.RESTORED_FAILED, table)

    def test_the_last_attempt_of_a_shard_counts(self):
        self.leg(1, "fell back: Postgres did not start", attempt=1)
        self.leg(1, "restored", attempt=2)
        table = e2e_db.summary(self.dir, "distributed", 1)
        self.assertIn("| restored | 1 | 1 |", table)
        self.assertIn("| fell back | 0 | - |", table)
        self.assertNotIn("no result", table)

    def test_no_results_at_all_is_every_leg_without_one(self):
        self.assertIn(
            "| no result | 3 | 1, 2, 3 |",
            e2e_db.summary(self.dir / "none", "distributed", 3),
        )


# Stands in for Django and the stack's manage.py: it notes the command line
# Django sees, and whether post_migrate was sent.
FAKE_MIGRATE_MODULE = """
import pathlib
def emit_post_migrate_signal(*args, **kwargs):
    pathlib.Path("sent").write_text("post_migrate")
"""
FAKE_MANAGE = """
import pathlib, sys
from django.core.management.commands import migrate
pathlib.Path("argv").write_text(repr(sys.argv))
if pathlib.Path("applied").exists():
    migrate.emit_post_migrate_signal(1, False, "default")
"""


# A manage.py that leaves through the process-exit helper after a normal
# return, as the real one does: os._exit, so nothing after run_path runs.
FAKE_PROCESS_EXIT = """
import os, sys
def exit_without_finalization(code=0):
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
"""
FAKE_MANAGE_WITH_EXIT_HELPER = (
    FAKE_MANAGE
    + """
from tfc.process_exit import exit_without_finalization
exit_without_finalization(0)
"""
)


class BoundaryTest(Workspace):
    """The scratch migrate stops where post_migrate would be sent."""

    def use_exit_helper(self):
        (self.dir / "tfc").mkdir()
        (self.dir / "tfc/__init__.py").write_text("")
        (self.dir / "tfc/process_exit.py").write_text(FAKE_PROCESS_EXIT)
        (self.dir / "manage.py").write_text(FAKE_MANAGE_WITH_EXIT_HELPER)

    def test_with_the_exit_helper_a_migrate_that_reaches_post_migrate_exits_0(self):
        self.use_exit_helper()
        (self.dir / "applied").write_text("")
        result = self.run_boundary()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.dir / "sent").exists())

    def test_with_the_exit_helper_a_migrate_that_never_reaches_post_migrate_fails(
        self,
    ):
        # Without the check before the helper's exit, this would leave 0.
        self.use_exit_helper()
        result = self.run_boundary()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("without reaching post_migrate", result.stderr)

    def setUp(self):
        super().setUp()
        commands = self.dir / "django/core/management/commands"
        commands.mkdir(parents=True)
        for folder in (commands, *commands.parents):
            if folder == self.dir:
                break
            (folder / "__init__.py").write_text("")
        (commands / "migrate.py").write_text(FAKE_MIGRATE_MODULE)
        (self.dir / "manage.py").write_text(FAKE_MANAGE)

    def run_boundary(self):
        # As the control runs it: the file's text, from manage.py's folder.
        return subprocess.run(
            ["python3", "-c", BOUNDARY.read_text().rstrip("\n")],
            cwd=self.dir,
            env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
            capture_output=True,
            text=True,
        )

    def test_migrate_runs_with_its_own_command_line_and_sends_no_post_migrate(self):
        (self.dir / "applied").write_text("")
        result = self.run_boundary()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.dir / "argv").read_text(), repr(["manage.py", "migrate", "--noinput"])
        )
        # The receivers seed from code no migration names: they run on the
        # leg that restores, never into the dump.
        self.assertFalse((self.dir / "sent").exists())

    def test_a_migrate_that_never_reaches_post_migrate_fails(self):
        result = self.run_boundary()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("without reaching post_migrate", result.stderr)

    def test_the_control_hands_the_stack_this_wrapper_and_not_plain_migrate(self):
        control = CONTROL.read_text()
        self.assertIn('boundary=$(< "$here/e2e_db_migrate.py")\n', control)
        self.assertIn('"${run_migrate[@]}" \\\n    -c "$boundary"', control)
        # Outside comments, nothing runs a plain migrate.
        self.assertNotRegex(control, r"(?m)^[^#]*manage\.py migrate")
        for stack in e2e_db.STACKS:
            self.assertTrue(e2e_db.key_input("futureagi/.ci/e2e_db_migrate.py", stack))


class RestoreTest(Workspace):
    """futureagi/.ci/e2e-db-restore.sh against the stand-in for `bin/e2e`."""

    def setUp(self):
        super().setUp()
        self.work = self.dir / "checkout"
        (self.work / "bin").mkdir(parents=True)
        fake = self.work / "bin/e2e"
        fake.write_text(FAKE_E2E)
        fake.chmod(0o755)
        self.state = self.dir / "pg"
        self.state.mkdir()
        self.record = self.dir / "record"
        self.result = self.dir / "result"
        self.dump = samples.sql()
        self.env = dict(
            os.environ,
            FAKE_PG=str(self.state),
            KEY=KEY,
            STACK="distributed",
            RESTORE="true",
            ROLE="restore",
            RECORD=str(self.record),
            RESULT=str(self.result),
        )

    def save(self, recipe=KEY + "-pg160004", rows=None):
        self.record.mkdir()
        dump = self.gz("saved.sql.gz", self.dump)
        digest = rows or e2e_db.db_dump.fingerprint_rows(self.dump.encode())
        e2e_db.write_record(self.record, dump, digest, recipe)

    def restore(self, *args, code=0, script=RESTORE, **env):
        # `sleep` between tries: noted, not waited for.
        stubs = self.dir / "stubs"
        stubs.mkdir(exist_ok=True)
        (stubs / "sleep").write_text(
            '#!/usr/bin/env bash\necho "sleep $*" >> "$FAKE_PG/calls"\n'
        )
        (stubs / "sleep").chmod(0o755)
        (stubs / "docker").write_text(FAKE_DOCKER)
        (stubs / "docker").chmod(0o755)
        path = f"{stubs}:{os.environ['PATH']}"
        run = subprocess.run(
            ["bash", str(script), *args],
            cwd=self.work,
            env={**self.env, "PATH": path, **env},
            capture_output=True,
            text=True,
        )
        # Whatever happens, the leg goes on, unless the undo did not work.
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        return self.result.read_text().strip(), run.stdout

    def calls(self):
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def database(self):
        path = self.state / "db-futureagi"
        return path.read_text() if path.exists() else None

    def test_a_good_dump_is_restored_into_the_stacks_own_database(self):
        self.save()
        result, out = self.restore()
        self.assertEqual(result, "restored")
        self.assertIn("Database for this leg: restored", out)
        self.assertEqual(self.database(), self.dump)
        self.assertIn("compose up -d --wait postgres", self.calls())
        self.assertNotIn("compose down -v", self.calls())
        # Only the stack's database; no scratch database on a restoring leg.
        self.assertEqual(
            sorted(p.name for p in self.state.glob("db-*")), ["db-futureagi"]
        )

    def test_a_run_that_restores_nothing_and_the_zero_leg_touch_nothing(self):
        self.save()
        self.assertEqual(self.restore(RESTORE="false")[0], "off")
        self.assertEqual(self.restore(ROLE="zero")[0], "zero")
        self.assertEqual(self.calls(), [])

    def test_a_dump_from_another_postgres_is_a_miss_and_writes_nothing(self):
        self.save()
        result, _out = self.restore(FAKE_PG_VERSION="160020")
        self.assertEqual(result, "miss: Postgres version")
        self.assertEqual(self.database(), "")
        self.assertNotIn("compose down -v", self.calls())

    def test_the_restore_waits_for_the_server_that_stays(self):
        self.save()
        result, _out = self.restore(FAKE_SETUP_ASKS="3")
        self.assertEqual(result, "restored")
        self.assertEqual(self.database(), self.dump)
        calls = self.calls()
        first = next(i for i, call in enumerate(calls) if " psql " in call)
        self.assertEqual(sum("pg_isready" in call for call in calls[:first]), 4)

    def test_a_server_that_never_stays_falls_back(self):
        self.save()
        result, _out = self.restore(FAKE_SETUP_ASKS="1000")
        self.assertEqual(result, "fell back: could not read the Postgres version")
        self.assertIn("compose down -v", self.calls())
        self.assertIsNone(self.database())

    def test_every_failure_falls_back_to_a_clean_stack_and_says_why(self):
        cases = {
            "the downloaded dump does not verify": (
                {},
                lambda: (self.record / "recipe").write_text("odd\n"),
            ),
            "Postgres did not start": ({"FAKE_UP_FAILS": "1"}, None),
            "the restore failed": ({"FAKE_LOAD_FAILS": "1"}, None),
        }
        for reason, (env, spoil) in cases.items():
            with self.subTest(reason):
                shutil.rmtree(self.record, ignore_errors=True)
                for path in self.state.iterdir():
                    path.unlink()
                self.save()
                if spoil:
                    spoil()
                result, out = self.restore(**env)
                self.assertEqual(result, f"fell back: {reason}")
                self.assertIn("::warning title=E2E database reuse::", out)
                # Never a half-restored database: no volume is left.
                self.assertIn("compose down -v", self.calls())
                self.assertIsNone(self.database())

    UP = "compose up -d --wait temporal"
    LIST = "compose exec -T temporal temporal operator search-attribute list --address temporal:7233 --namespace default"
    # The product's own list: what every eval-task workflow upserts.
    NAMES = re.findall(
        r'for_keyword\("(\w+)"\)',
        (ROOT / "futureagi/tfc/temporal/eval_tasks/search_attributes.py").read_text(),
    )

    def registered(self):
        path = self.state / "search-attributes"
        return path.read_text().split() if path.exists() else []

    def test_distributed_adds_the_products_search_attributes_after_the_restore(self):
        self.save()
        result, out = self.restore()
        self.assertEqual(result, "restored")
        self.assertEqual(len(self.NAMES), 4)
        self.assertEqual(self.registered(), self.NAMES)
        calls = self.calls()
        # Temporal starts only after the rows are checked.
        up = calls.index(self.UP)
        self.assertGreater(up, max(i for i, c in enumerate(calls) if "psql" in c))
        create = [c for c in calls if " create " in c]
        self.assertEqual(len(create), 1)
        self.assertTrue(
            create[0].endswith(
                "".join(f" --name {n} --type Keyword" for n in self.NAMES)
            )
        )
        self.assertEqual(calls.count(self.LIST), 2)  # before, and to confirm
        self.assertRegex(
            out,
            r"Registered the Temporal search attributes \(EvalTaskOrgId [^)]*\) "
            r"in \d+ s \(try 2 of 12\)\.",
        )

    ANCESTOR = "e2e-migrated-db-v1-distributed-" + "2" * 40

    def test_an_ancestors_dump_is_restored_under_its_own_key(self):
        self.save(recipe=self.ANCESTOR + "-pg160004")
        result, _out = self.restore(DUMP_KEY=self.ANCESTOR)
        self.assertEqual(result, "restored")
        self.assertEqual(self.database(), self.dump)
        # Under the leg's own key alone it is for other inputs: from zero.
        shutil.rmtree(self.record)
        self.state.joinpath("db-futureagi").unlink()
        self.save(recipe=self.ANCESTOR + "-pg160004")
        result, out = self.restore(DUMP_KEY="")
        self.assertEqual(result, "fell back: the downloaded dump does not verify")
        self.assertIn(
            "dump-fallback: the downloaded dump does not verify; migrating from zero",
            out,
        )
        self.assertIsNone(self.database())

    def test_error_feed_restores_with_distributeds_bridge(self):
        self.save()
        result, _out = self.restore(STACK="error-feed")
        self.assertEqual(result, "restored")
        self.assertEqual(self.registered(), self.NAMES)

    def test_a_try_after_a_partial_one_adds_only_what_is_missing(self):
        self.save()
        self.state.mkdir(exist_ok=True)
        (self.state / "search-attributes").write_text(" ".join(self.NAMES[:2]))
        self.assertEqual(self.restore()[0], "restored")
        self.assertEqual(sorted(self.registered()), sorted(self.NAMES))
        create = [c for c in self.calls() if " create " in c]
        self.assertEqual(len(create), 1)
        self.assertNotIn(self.NAMES[0], create[0])

    def test_standalone_adds_nothing_its_temporal_starts_with_them(self):
        self.save()
        self.assertEqual(self.restore(STACK="standalone")[0], "restored")
        self.assertFalse([c for c in self.calls() if "temporal" in c])

    def test_temporal_gets_time_to_add_its_namespace(self):
        self.save()
        result, out = self.restore(FAKE_REGISTER_FAILS="3")
        self.assertEqual(result, "restored")
        self.assertRegex(out, r"in \d+ s \(try 5 of 12\)\.")
        calls = self.calls()
        self.assertEqual(calls.count(self.LIST), 5)
        self.assertEqual(calls.count("sleep 10"), 3)

    def test_temporal_that_does_not_start_falls_back(self):
        self.save()
        result, _out = self.restore(FAKE_TEMPORAL_UP_FAILS="1")
        self.assertEqual(result, "fell back: Temporal did not start")
        self.assertIsNone(self.database())

    def test_search_attributes_never_registered_fall_back_to_a_clean_stack(self):
        self.save()
        result, out = self.restore(FAKE_REGISTER_FAILS="99")
        self.assertEqual(
            result, "fell back: the Temporal search attributes were not registered"
        )
        calls = self.calls()
        self.assertEqual(calls.count(self.LIST), 12)
        # No wait after the last try.
        self.assertEqual(calls.count("sleep 10"), 11)
        self.assertEqual(calls[-3:], self.UNDO)
        self.assertIsNone(self.database())
        # The last try's output, in the log and in the one-line warning.
        self.assertIn("try 12: Error: unable to list search attributes:\n", out)
        warning = next(x for x in out.splitlines() if x.startswith("::warning"))
        self.assertIn(
            " Its last try printed:%0Atry 12: Error: unable to list search "
            "attributes:%0ANamespace default is not found (100%25 sure).%0A",
            warning,
        )
        self.assertNotIn("try 11:", out)

    # One take-down, and the list that says whether it left a volume.
    UNDO = [
        "compose down -v",
        "compose config --format json",
        "docker volume ls -q --filter label=com.docker.compose.project=e2e-project",
    ]

    def test_a_take_down_that_leaves_a_volume_fails_the_leg(self):
        # The list of volumes decides, not the take-down's exit code.
        reason = "the restored rows are not the ones the dump was made from"
        for env in (
            {"FAKE_DOWN_FAILS": "9"},
            {"FAKE_DOWN_KEEPS": "9"},
            # Cleared or not: a list that cannot be read is not an empty one.
            {"FAKE_LIST_FAILS": "1"},
        ):
            with self.subTest(env):
                shutil.rmtree(self.record, ignore_errors=True)
                for path in self.state.iterdir():
                    path.unlink()
                self.save(rows="0" * 64)
                result, out = self.restore(code=5, **env)
                self.assertEqual(result, f"could not be undone: {reason}")
                self.assertIn("::error title=E2E database reuse::", out)
                self.assertNotIn("::warning", out)
                self.assertNotIn("migrates from zero", out)
                # The log names what was left, for the one who reads it.
                if "FAKE_LIST_FAILS" not in env:
                    self.assertIn(
                        "Volumes left after two take-downs: e2e-project_postgres-data",
                        out,
                    )
                # Twice, and no more.
                self.assertEqual(self.calls()[-6:], self.UNDO * 2)
                self.assertEqual(self.calls().count("compose down -v"), 2)

    def test_a_second_take_down_that_clears_the_volume_falls_back(self):
        for env in ({"FAKE_DOWN_FAILS": "1"}, {"FAKE_DOWN_KEEPS": "1"}):
            with self.subTest(env):
                shutil.rmtree(self.record, ignore_errors=True)
                for path in self.state.iterdir():
                    path.unlink()
                self.save(rows="0" * 64)
                result, out = self.restore(**env)
                self.assertEqual(
                    result,
                    "fell back: the restored rows are not the ones the dump was made from",
                )
                self.assertIn("::warning title=E2E database reuse::", out)
                self.assertNotIn("::error", out)
                self.assertIsNone(self.database())
                self.assertEqual(self.calls()[-6:], self.UNDO * 2)

    def test_an_ordinary_fall_back_takes_the_stack_down_once(self):
        self.save(rows="0" * 64)
        self.restore()
        self.assertEqual(self.calls()[-3:], self.UNDO)
        self.assertEqual(self.calls().count("compose down -v"), 1)

    def test_a_stopped_restore_is_undone_with_the_same_check(self):
        for env, code, result in (
            ({}, 0, "fell back: the restore step stopped"),
            (
                {"FAKE_DOWN_FAILS": "9"},
                5,
                "could not be undone: the restore step stopped",
            ),
            (
                {"FAKE_DOWN_KEEPS": "9"},
                5,
                "could not be undone: the restore step stopped",
            ),
            ({"FAKE_DOWN_KEEPS": "1"}, 0, "fell back: the restore step stopped"),
        ):
            with self.subTest(env):
                for path in self.state.iterdir():
                    path.unlink()
                (self.state / "db-futureagi").write_text("half a restore")
                got, _out = self.restore(
                    "undo", "the restore step stopped", code=code, **env
                )
                self.assertEqual(got, result)
                # Nothing is started or restored on the way.
                self.assertEqual(set(self.calls()), set(self.UNDO))

    def test_rows_that_cannot_be_read_back_fall_back(self):
        self.save()
        result, _out = self.restore(FAKE_ROWS_FAIL="1")
        self.assertEqual(result, "fell back: could not read the restored rows")
        self.assertIsNone(self.database())

    def product(self, text):
        """The restore script in a tree whose search attributes are `text`."""
        ci = self.dir / "tree/futureagi/.ci"
        ci.mkdir(parents=True, exist_ok=True)
        for name in ("e2e-db-restore.sh", "e2e_db.py", "db_dump.py"):
            shutil.copy(RESTORE.with_name(name), ci / name)
        attributes = ci.parent / e2e_db.SEARCH_ATTRIBUTES
        attributes.parent.mkdir(parents=True, exist_ok=True)
        attributes.write_text(text)
        return ci / "e2e-db-restore.sh"

    def test_the_names_the_bridge_adds_are_the_products_own(self):
        self.save()
        script = self.product('A = SearchAttributeKey.for_keyword("AnotherName")\n')
        self.assertEqual(self.restore(script=script)[0], "restored")
        self.assertEqual(self.registered(), ["AnotherName"])

    def test_attributes_the_bridge_cannot_read_fall_back(self):
        self.save()
        script = self.product('A = SearchAttributeKey.for_datetime("When")\n')
        result, _out = self.restore(script=script)
        self.assertEqual(
            result, "fell back: could not read the eval-task search attributes"
        )
        self.assertIsNone(self.database())
        self.assertNotIn(self.UP, self.calls())

    def test_a_leg_with_no_stack_falls_back(self):
        self.save()
        self.assertEqual(self.restore(STACK="")[0], "fell back: no stack was named")
        self.assertIsNone(self.database())

    def test_rows_other_than_the_dumps_own_fall_back(self):
        self.save(rows="0" * 64)
        result, _out = self.restore()
        self.assertEqual(
            result,
            "fell back: the restored rows are not the ones the dump was made from",
        )
        self.assertIsNone(self.database())

    def test_a_leg_with_no_key_falls_back(self):
        self.save()
        self.assertEqual(
            self.restore(KEY="")[0], "fell back: no key was handed to this leg"
        )


class ControlTest(Workspace):
    def setUp(self):
        super().setUp()
        self.work = self.dir / "checkout"
        (self.work / "bin").mkdir(parents=True)
        fake = self.work / "bin/e2e"
        fake.write_text(FAKE_E2E)
        fake.chmod(0o755)
        self.state = self.dir / "pg"
        self.state.mkdir()
        (self.state / "migrate-1.sql").write_text(samples.sql())
        self.record = self.dir / "record"
        self.out = self.dir / "out"
        self.env = dict(
            os.environ,
            FAKE_PG=str(self.state),
            RUNNER_TEMP=str(self.dir / "tmp"),
            KEY=KEY,
            FOUND="false",
            PRODUCE="true",
            RECORD=str(self.record),
            OUT=str(self.out),
            FAKE_MIGRATE_CODE=str(BOUNDARY),
        )
        (self.dir / "tmp").mkdir()
        # The control bounds each stage with GNU timeout, absent on macOS.
        if shutil.which("timeout") is None:
            shims = self.dir / "shims"
            shims.mkdir()
            install_timeout_shim(shims)
            self.env["PATH"] = f"{shims}{os.pathsep}{self.env['PATH']}"

    def control(self, **env):
        return subprocess.run(
            ["bash", str(CONTROL)],
            cwd=self.work,
            env={**self.env, **env},
            capture_output=True,
            text=True,
        )

    def save(self, text, recipe=KEY + "-pg160004"):
        self.record.mkdir()
        dump = self.gz("saved.sql.gz", text)
        digest = e2e_db.db_dump.fingerprint_rows(text.encode())
        e2e_db.write_record(self.record, dump, digest, recipe)

    def migrates(self):
        return len(list(self.state.glob("migrated-*")))

    def saved_files(self):
        return sorted(p.name for p in self.out.iterdir()) if self.out.exists() else []

    def test_a_dev_push_with_no_saved_dump_migrates_twice_and_saves_one(self):
        # The second migrate writes other ids and times: still the same dump.
        (self.state / "migrate-2.sql").write_text(
            samples.sql(token="tokenB", seeds=samples.SEEDS_AGAIN)
        )
        result = self.control()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.migrates(), 2)
        self.assertEqual(e2e_db.verify(self.out, KEY), KEY + "-pg160004")
        with gzip.open(self.out / "dump.sql.gz", "rt") as handle:
            self.assertEqual(handle.read(), samples.sql())
        # Scratch databases only: the stack's own database is never touched.
        calls = (self.state / "calls").read_text()
        named = re.findall(
            r"(?:-d |PG_DB=)(\S+)|(?:createdb|dropdb|pg_dump) .* (\S+)$", calls, re.M
        )
        databases = {first or last for first, last in named}
        self.assertEqual(
            databases,
            {
                "postgres",
                "e2e_scratch_fresh",
                "e2e_scratch_replay",
                "e2e_scratch_second",
            },
        )
        self.assertIn(
            "compose run --rm --no-deps -T -e PG_DB=e2e_scratch_fresh "
            "--entrypoint python postgres-schema-bootstrap -c <wrapper>",
            calls,
        )

    def test_a_migrate_that_differs_from_run_to_run_saves_nothing(self):
        (self.state / "migrate-2.sql").write_text(
            samples.sql(seeds=(samples.SEEDS[0], samples.SEEDS[1] + "-salted"))
        )
        result = self.control()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.saved_files(), [])
        self.assertRegex(
            result.stdout,
            r"::warning title=E2E database dump::Two migrates of this commit differ"
            r" in: public\.some_seed\. No dump is saved",
        )
        self.assertNotIn("salted", result.stdout + result.stderr)

    def test_a_saved_dump_equal_to_a_fresh_migrate_passes_and_saves_nothing(self):
        self.save(samples.sql(token="tokenB", seeds=samples.SEEDS_AGAIN))
        result = self.control(FOUND="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.migrates(), 1)
        self.assertEqual(self.saved_files(), [])
        self.assertIn("equals a fresh migrate", result.stdout)

    def test_a_saved_dump_that_differs_exits_3_and_names_the_tables(self):
        self.save(samples.sql(seeds=(samples.SEEDS[0], samples.SEEDS[1] + "-old")))
        result = self.control(FOUND="true")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertRegex(
            result.stdout,
            r"::error title=Saved E2E database dump differs from a fresh migrate::"
            r"Differs in: public\.some_seed\.",
        )
        self.assertIn("futureagi/.ci/e2e_db.py", result.stdout)
        # What to do now: the switch off, then the whole run again.
        self.assertIn(
            "take this stack out of the E2E_DB_REUSE repository variable", result.stdout
        )
        self.assertIn("then re-run all jobs of this run", result.stdout)
        self.assertNotIn("-old", result.stdout + result.stderr)
        self.assertEqual(self.saved_files(), [])

    def test_a_control_that_cannot_run_fails_but_never_with_3(self):
        broken = {
            "the migrate fails": {"FAKE_MIGRATE_FAILS": "1"},
            "a restore fails": {"FAKE_LOAD_FAILS": "1"},
            "the server version is odd": {"FAKE_PG_VERSION": "16.4 (Debian)"},
        }
        for name, env in broken.items():
            with self.subTest(name):
                shutil.rmtree(self.state)
                self.state.mkdir()
                (self.state / "migrate-1.sql").write_text(samples.sql())
                result = self.control(**env)
                self.assertNotIn(result.returncode, (0, 3), result.stdout)
                self.assertEqual(self.saved_files(), [])
                self.assertIn("::error title=", result.stdout)

    def test_a_tampered_record_fails_before_anything_is_compared(self):
        self.save(samples.sql())
        (self.record / "dump.sql.gz").write_bytes(b"other")
        result = self.control(FOUND="true")
        self.assertNotIn(result.returncode, (0, 3), result.stdout)
        self.assertNotIn("equals a fresh migrate", result.stdout)
        self.assertIn(
            "::error title=E2E database dump::the saved dump does not match its checksums",
            result.stdout,
        )

    def test_a_saved_dump_from_another_postgres_is_never_compared(self):
        # A new minor release of the image may print a dump differently. The
        # saved dump here differs from what migrate gives, and must not count.
        self.save(samples.sql(token="tokenOLD"), recipe=KEY + "-pg160003")
        # A run that does not save: nothing to do, not even a migrate.
        result = self.control(FOUND="true", PRODUCE="false")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("another Postgres version", result.stdout)
        self.assertNotIn("equals a fresh migrate", result.stdout)
        self.assertEqual(self.migrates(), 0)
        self.assertEqual(self.saved_files(), [])
        # A dev push saves a fresh one for this server, as if nothing was saved.
        result = self.control(FOUND="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.migrates(), 2)
        self.assertEqual(e2e_db.verify(self.out, KEY), KEY + "-pg160004")

    def test_each_stack_runs_its_own_migrate_with_what_its_boot_sets(self):
        runs = {
            "distributed": "compose run --rm --no-deps -T -e PG_DB=e2e_scratch_fresh"
            " --entrypoint python postgres-schema-bootstrap -c <wrapper>",
            # deploy/standalone/bin/bootstrap.py sets both before it migrates.
            "standalone": "compose run --rm --no-deps -T -e PG_DB=e2e_scratch_fresh"
            " -e NO_STARTUP_DB_MUTATIONS=false -e SERVICE_TYPE=bootstrap"
            " -w /app/backend app python -c <wrapper>",
        }
        for stack, run in runs.items():
            with self.subTest(stack):
                shutil.rmtree(self.state)
                self.state.mkdir()
                (self.state / "migrate-1.sql").write_text(samples.sql())
                shutil.rmtree(self.out, ignore_errors=True)
                result = self.control(E2E_STACK=stack)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                calls = (self.state / "calls").read_text().splitlines()
                self.assertIn(run, calls)
        bootstrap = (ROOT / "deploy/standalone/bin/bootstrap.py").read_text()
        self.assertIn('os.environ["NO_STARTUP_DB_MUTATIONS"] = "false"', bootstrap)
        self.assertIn('os.environ["SERVICE_TYPE"] = "bootstrap"', bootstrap)
        # The standalone run above left its record in OUT: refused, and said.
        result = self.control(E2E_STACK="distributed")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("The folder for a new record is not empty", result.stdout)
        shutil.rmtree(self.out)
        result = self.control(E2E_STACK="nope")
        self.assertNotIn(result.returncode, (0, 3), result.stdout)
        self.assertIn("No scratch migrate is defined", result.stdout)

    # An ancestor's dump: one migration and one seed row fewer than HEAD's.
    ANCESTOR = "e2e-migrated-db-v1-distributed-" + "2" * 40
    BASE = samples.sql(rows=samples.ROWS[:1], seeds=samples.SEEDS[:1])
    # What a forward migrate on it gives: the rest applied after it, so other
    # ledger ids and order, other generated ids and times.
    FORWARD = samples.sql(
        rows=("2\taccounts\t0001\t2026-12-01", "1\ttracer\t0002\t2026-12-02"),
        seeds=samples.SEEDS_AGAIN,
    )

    def forward(self, saved, gives, **env):
        self.save(saved, recipe=self.ANCESTOR + "-pg160004")
        (self.state / "forward.sql").write_text(gives)
        env = {"FOUND": "true", "PRODUCE": "false", "DUMP_KEY": self.ANCESTOR, **env}
        return self.control(**env)

    def test_an_ancestors_dump_migrated_forward_like_a_fresh_migrate_passes(self):
        result = self.forward(self.BASE, self.FORWARD)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "migrated forward by distributed, equals a fresh migrate", result.stdout
        )
        # A fresh migrate, then the stack's migrate on the restored dump.
        migrated = [(self.state / f"migrated-{n}").read_text() for n in (1, 2)]
        self.assertEqual(migrated, ["e2e_scratch_fresh", "e2e_scratch_replay"])
        self.assertEqual(self.saved_files(), [])

    def test_a_forward_migrate_that_misses_a_seeded_row_exits_3(self):
        # A seed migration that did not run forward: the schema is the same,
        # one row of the seeded table is missing.
        result = self.forward(self.BASE, samples.sql(seeds=samples.SEEDS[:1]))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertRegex(
            result.stdout,
            r"::error title=Saved E2E database dump, migrated forward, differs "
            r"from a fresh migrate::Differs in: public\.some_seed\.",
        )
        self.assertIn(f"saved as {self.ANCESTOR}", result.stdout)
        self.assertIn("then re-run all jobs of this run", result.stdout)
        # So is a ledger that lacks a migration a fresh migrate applies.
        shutil.rmtree(self.record)
        result = self.forward(self.BASE, samples.sql(rows=samples.ROWS[:1]))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("public.django_migrations", result.stdout)

    def test_a_dump_for_the_ancestor_is_refused_under_the_legs_own_key(self):
        # Without DUMP_KEY the record is for other migrate inputs.
        self.save(self.BASE, recipe=self.ANCESTOR + "-pg160004")
        result = self.control(FOUND="true", PRODUCE="false")
        self.assertNotIn(result.returncode, (0, 3), result.stdout)
        self.assertIn("the saved dump is for other migrate inputs", result.stdout)

    def test_error_feed_migrates_distributeds_dump_forward_with_its_own_service(self):
        # Error Feed's key is Distributed's: its control always migrates
        # forward, with the bootstrap service its own compose project defines.
        self.save(self.BASE)
        (self.state / "forward.sql").write_text(self.FORWARD)
        result = self.control(FOUND="true", PRODUCE="false", E2E_STACK="error-feed")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("migrated forward by error-feed", result.stdout)
        calls = (self.state / "calls").read_text().splitlines()
        self.assertIn(
            "compose run --rm --no-deps -T -e PG_DB=e2e_scratch_replay"
            " --entrypoint python postgres-schema-bootstrap -c <wrapper>",
            calls,
        )

    def test_a_forward_control_never_saves_a_record(self):
        result = self.forward(self.BASE, self.FORWARD, PRODUCE="true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.saved_files(), [])

    def test_a_run_that_neither_compares_nor_saves_does_nothing(self):
        result = self.control(PRODUCE="false")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.migrates(), 0)

    def test_quiesce_stack_stops_non_infra_services_before_fresh_migrate_on_distributed(
        self,
    ):
        running = "\n".join(
            [
                "postgres",
                "redis",
                "trajectdb",
                "temporal",
                "backend",
                "worker",
                "trajectdb-pg-mirror",
                "frontend",
                "mock-llm",
            ]
        )
        self.save(samples.sql())
        result = self.control(
            FOUND="true", PRODUCE="false", FAKE_RUNNING_SERVICES=running
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = (self.state / "calls").read_text().splitlines()
        stop_call = (
            "compose stop -t 5 backend worker trajectdb-pg-mirror frontend mock-llm"
        )
        migrate_call = (
            "compose run --rm --no-deps -T -e PG_DB=e2e_scratch_fresh"
            " --entrypoint python postgres-schema-bootstrap -c <wrapper>"
        )
        self.assertIn(stop_call, calls)
        self.assertLess(calls.index(stop_call), calls.index(migrate_call))
        for kept in ("postgres", "redis", "trajectdb", "temporal"):
            self.assertNotIn(kept, stop_call.split())
        self.assertFalse(any("compose down" in c or "compose rm" in c for c in calls))

        # Opting out via QUIESCE_STACK=false skips compose stop altogether.
        (self.state / "calls").unlink()
        result_off = self.control(
            FOUND="true",
            PRODUCE="false",
            FAKE_RUNNING_SERVICES=running,
            QUIESCE_STACK="false",
        )
        self.assertEqual(
            result_off.returncode, 0, result_off.stdout + result_off.stderr
        )
        off_calls = (self.state / "calls").read_text().splitlines()
        self.assertFalse(any(c.startswith("compose stop") for c in off_calls))

    def test_quiesce_stack_stops_app_servers_and_helpers_on_standalone(self):
        running = "\n".join(
            ["postgres", "trajectdb", "app", "code-executor", "mock-llm"]
        )
        self.save(samples.sql())
        result = self.control(
            E2E_STACK="standalone",
            FOUND="true",
            PRODUCE="false",
            FAKE_RUNNING_SERVICES=running,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = (self.state / "calls").read_text().splitlines()
        sup_call = (
            "compose exec -T app sh -c"
            " if [ -f /run/futureagi/supervisord.conf ]; then"
            " exec supervisorctl -c /run/futureagi/supervisord.conf"
            " stop api worker collector gateway sandbox web objects;"
            " else exec supervisorctl -c /etc/futureagi/supervisord.conf"
            " stop api collector gateway sandbox web objects; fi"
        )
        stop_call = "compose stop -t 5 code-executor mock-llm"
        migrate_call = (
            "compose run --rm --no-deps -T -e PG_DB=e2e_scratch_fresh"
            " -e NO_STARTUP_DB_MUTATIONS=false -e SERVICE_TYPE=bootstrap"
            " -w /app/backend app python -c <wrapper>"
        )
        self.assertIn(sup_call, calls)
        self.assertIn(stop_call, calls)
        self.assertLess(calls.index(sup_call), calls.index(migrate_call))
        self.assertLess(calls.index(stop_call), calls.index(migrate_call))
        for kept in ("postgres", "trajectdb", "app"):
            self.assertNotIn(kept, stop_call.split())

    def test_quiesce_stack_is_noop_on_error_feed_and_nonfatal_when_stop_fails(self):
        self.save(self.BASE)
        (self.state / "forward.sql").write_text(self.FORWARD)
        result = self.control(
            E2E_STACK="error-feed",
            FOUND="true",
            PRODUCE="false",
            FAKE_RUNNING_SERVICES="postgres\nredis\ntrajectdb\ntemporal",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = (self.state / "calls").read_text().splitlines()
        self.assertFalse(any(c.startswith("compose stop") for c in calls))

        # A failing stop never aborts the dump comparison.
        shutil.rmtree(self.record)
        self.save(samples.sql())
        result_fail = self.control(
            FOUND="true",
            PRODUCE="false",
            FAKE_RUNNING_SERVICES="postgres\nbackend\nworker",
            FAKE_STOP_FAILS="1",
        )
        self.assertEqual(
            result_fail.returncode, 0, result_fail.stdout + result_fail.stderr
        )
        self.assertIn("equals a fresh migrate", result_fail.stdout)


class WorkflowTest(unittest.TestCase):
    DEV_PUSH = "github.event_name == 'push' && github.ref == 'refs/heads/dev'"
    DEV_MERGE_GROUP = (
        "github.event_name == 'merge_group'"
        " && github.event.merge_group.base_ref == 'refs/heads/dev'"
    )
    QUEUE_SAVE = (
        f"({DEV_MERGE_GROUP} && needs.queue-forks.outputs.forks == 'false'"
        " && fromJSON(needs.changes.outputs.db || '{}')[matrix.stack].found != true)"
    )

    def setUp(self):
        self.text = (ROOT / ".github/workflows/e2e-ci.yml").read_text()

    def job(self, name):
        start = self.text.index(f"\n  {name}:\n")
        end = re.compile(r"\n  [a-z0-9-]+:\n").search(self.text, start + 1)
        return self.text[start : end.start() if end else len(self.text)]

    def step(self, job, name):
        start = job.index(f"      - name: {name}\n")
        end = job.find("\n      - ", start + 1)
        return job[start : end + 1 if end != -1 else len(job)]

    def test_the_plan_copies_every_module_the_tools_load(self):
        # The plan runs the policy commit's tools from a copy of each file:
        # a module one of them loads that is not copied fails the import,
        # and every leg migrates from zero without a word.
        listed = re.search(r"for tool in ([\w. ]+); do", self.text)[1].split()
        for tool in ("e2e_db.py", "fetch_migrated_db.py"):
            source = (ROOT / "futureagi/.ci" / tool).read_text()
            loaded = re.findall(r'with_name\(\s*f?"(\w+)\.py"', source)
            loaded += re.findall(r'_load\("(\w+)"\)', source)
            with self.subTest(tool):
                self.assertTrue(loaded)
                for module in loaded:
                    self.assertIn(f"{module}.py", listed)

    MINE = "fromJSON(needs.changes.outputs.db || '{}')[matrix.stack]"
    # The restore step ran: it failed on a leg that could not be undone.
    RAN = "(steps.db-restore.outcome == 'success' || steps.db-restore.outcome == 'failure')"

    def run_block(self, step):
        """The shell of a step's `run: |`, as the runner gets it."""
        body = step.split("        run: |\n", 1)[1]
        return textwrap.dedent(
            "".join(
                line
                for line in body.splitlines(True)
                if line.startswith("          ") or not line.strip()
            )
        )

    def run_step(self, step, scripts, env):
        """Runs a step's shell in a checkout whose scripts are stubs."""
        work = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        # `timeout` as on the runner: the command, run to its end here.
        stubs = {
            "bin/e2e": 'echo "$*" >> "$CALLS"\n',
            "stubs/timeout": 'shift\nexec "$@"\n',
            "stubs/sleep": 'echo "sleep $*" >> "$CALLS"\n',
        }
        for path, text in {**stubs, **scripts}.items():
            target = work / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("#!/usr/bin/env bash\n" + text)
            target.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{work / 'stubs'}:{os.environ['PATH']}",
            "CALLS": str(work / "calls"),
            "RUNNER_TEMP": str(work),
            **env,
        }
        run = subprocess.run(
            ["bash", "-e", "-c", self.run_block(step)],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
        )
        calls = (work / "calls").read_text() if (work / "calls").exists() else ""
        return run, calls

    def test_the_plan_finds_dumps_on_every_event_and_cannot_fail_the_plan(self):
        changes = self.job("changes")
        step = self.step(
            changes, "Find each stack's saved database dump for this commit"
        )
        self.assertNotIn("\n        if:", step)
        self.assertIn("continue-on-error: true\n", step)
        self.assertIn("timeout-minutes: 2\n", step)
        hand = self.step(
            changes, "Hand the saved database dumps to the legs that use them"
        )
        self.assertIn("continue-on-error: true\n", hand)
        self.assertIn("if: steps.db.outputs.artifact != ''\n", hand)
        # A re-run of failed jobs downloads the copy again, days later.
        self.assertIn("retention-days: 14\n", hand)
        # After the plan: its outputs exist whatever happens here.
        self.assertLess(changes.index("      - id: shards\n"), changes.index(step))
        # The scripts come out of Git at the policy commit: the pushed commit,
        # a queue entry's base, or the base tip a pull request's test merge
        # was built on. Never a candidate file, with this job's token.
        self.assertIn("BASE_SHA: ${{ github.event.merge_group.base_sha }}\n", step)
        self.assertIn("policy=${BASE_SHA:-$GITHUB_SHA}\n", step)
        self.assertIn("policy=$(git rev-parse --verify 'HEAD^1^{commit}')\n", step)
        self.assertIn('git show "$policy:futureagi/.ci/$tool"', step)
        # A base from before the tools ends the step quietly, before any fetch.
        guard = step.index("The policy commit cannot plan a restore yet")
        self.assertLess(guard, step.index('fetch_migrated_db.py" "$records'))
        self.assertIn(
            'python3 -I "$tools/e2e_db.py" plan --help > /dev/null 2>&1; then', step
        )
        self.assertNotIn("$GITHUB_SHA:", step)
        self.assertEqual(
            re.findall(r"python3 .*", step),
            [
                'python3 -I "$tools/e2e_db.py" plan --help > /dev/null 2>&1; then',
                'python3 -I "$tools/e2e_db.py" named -- "$E2E_DB_REUSE") "',
                'python3 -I "$tools/e2e_db.py" key "$stack" --root "$GITHUB_WORKSPACE")',
                'python3 -I "$tools/e2e_db.py" ancestor-keys --help > /dev/null 2>&1; then',
                'python3 -I "$tools/fetch_migrated_db.py" "$records/$stack"'
                ' --workflow .github/workflows/e2e-ci.yml --name "$key" &&',
                'python3 -I "$tools/e2e_db.py" verify "$records/$stack" "$key"; then',
                'python3 -I "$tools/e2e_db.py" ancestor-keys "$stack" "$start"'
                ' --root "$GITHUB_WORKSPACE"); then',
                'python3 -I "$tools/fetch_migrated_db.py" "$records/$stack"'
                ' --workflow .github/workflows/e2e-ci.yml --name "$ancestor" &&',
                'python3 -I "$tools/e2e_db.py" verify "$records/$stack" "$ancestor"; then',
                'python3 -I "$tools/e2e_db.py" plan --restore-script "$restore" \\',
            ],
        )
        # Ancestors only off a dev push, which saves the dumps, and only from
        # the landed branch: a queue entry's base is often an entry ahead.
        self.assertIn(
            "if [[ $DEV_PUSH != true && $GITHUB_RUN_ATTEMPT == 1 && ${E2E_DB_FORWARD:-} == on ]] && python3",
            step,
        )
        self.assertIn("BASE_REF: ${{ github.event.merge_group.base_ref }}\n", step)
        self.assertIn(
            'merge_group) start=$(git merge-base HEAD "refs/remotes/origin/${BASE_REF#refs/heads/}")',
            step,
        )
        # Ancestors only in the first minute of a two-minute step: a cut-off
        # before the plan would take every stack's exact dump with it.
        self.assertIn("if ((SECONDS >= 60)); then\n", step)
        self.assertIn("((SECONDS < 60)) || break\n", step)
        self.assertLess(
            step.index("if ((SECONDS >= 60)); then\n"),
            step.index('ancestor-keys "$stack"'),
        )
        # The bridges are read from the restore step the legs run. This job's
        # checkout holds .github/scripts alone (run 46149053953 found no file
        # in the workspace), so the step comes out of Git at the tested
        # commit, as text, and a commit without one has no bridge.
        checkout = changes[
            : changes.index("      - name: One latest migration per app\n")
        ]
        self.assertIn(
            "          sparse-checkout: |\n            .github/scripts\n", checkout
        )
        self.assertNotIn("$GITHUB_WORKSPACE/futureagi", step)
        read = (
            'git show "HEAD:futureagi/.ci/e2e-db-restore.sh" > "$restore" 2> /dev/null'
            ' || : > "$restore"\n'
        )
        self.assertIn('restore="$RUNNER_TEMP/e2e-db-restore.sh"\n', step)
        self.assertIn(read, step)
        self.assertLess(
            step.index(read), step.index('--restore-script "$restore" \\\n')
        )
        # After `--`: a value that starts with a dash is a value, not an option.
        self.assertIn(
            '-- "$E2E_DB_REUSE" "$TOTALS" "$db" "$RUNNER_TEMP/e2e-db-plan.json"\n',
            step,
        )
        self.assertNotIn('bash "$restore"', step)
        self.assertNotIn('source "$restore"', step)
        # A dev push or dev merge group fetches for every stack; any other run
        # only for a named one.
        self.assertIn(
            '[[ $DEV_PUSH == true || ${DEV_MERGE_GROUP:-false} == true || $named == *" $stack "* ]] || continue\n',
            step,
        )
        self.assertIn(f"DEV_PUSH: ${{{{ {self.DEV_PUSH} }}}}\n", step)
        self.assertIn(f"DEV_MERGE_GROUP: ${{{{ {self.DEV_MERGE_GROUP} }}}}\n", step)
        self.assertIn("E2E_DB_REUSE: ${{ vars.E2E_DB_REUSE }}\n", step)
        self.assertIn("TOTALS: ${{ steps.shards.outputs.totals }}\n", step)
        self.assertIn("STACKS: ${{ steps.stacks.outputs.stacks }}\n", step)
        self.assertEqual(
            step.count("for stack in $(jq -r '.[]' <<< \"$STACKS\"); do\n"), 2
        )
        # The plan's answer is the last `db` written: the one the legs read.
        self.assertTrue(
            step.rstrip().endswith(
                'echo "db=$(cat "$RUNNER_TEMP/e2e-db-plan.json")" >> "$GITHUB_OUTPUT"'
            )
        )

    def fetch_step(self, **fake):
        """What the fetch step writes to its outputs when it is run for real."""
        step = self.step(
            self.job("changes"),
            "Find each stack's saved database dump for this commit",
        )
        block = textwrap.dedent(step.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as folder:
            home = pathlib.Path(folder)
            log = home / "log"
            log.touch()
            for name, script in {
                "git": '#!/bin/sh\necho "git $*" >> "$FAKE_LOG"\necho tool\n',
                "python3": FAKE_FETCH_TOOLS,
            }.items():
                (home / "bin").mkdir(exist_ok=True)
                (home / "bin" / name).write_text(script)
                (home / "bin" / name).chmod(0o755)
            output = home / "output"
            output.touch()
            env = {
                "PATH": f"{home / 'bin'}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(home),
                "GITHUB_OUTPUT": str(output),
                "GITHUB_WORKSPACE": str(ROOT),
                "GITHUB_SHA": "sha",
                "GITHUB_RUN_ID": "7",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_EVENT_NAME": "push",
                "BASE_SHA": "",
                "DEV_PUSH": "true",
                "E2E_DB_REUSE": "",
                "TOTALS": "{}",
                "STACKS": '["distributed", "standalone"]',
                "REAL_PYTHON": sys.executable,
                "REAL_TOOL": str(ROOT / "futureagi/.ci/e2e_db.py"),
                "FAKE_LOG": str(log),
                **fake,
            }
            ran = subprocess.run(
                ["bash", "-e", "-c", block], env=env, capture_output=True, timeout=60
            )
            pairs = [line.split("=", 1) for line in output.read_text().splitlines()]
            # What would be handed to the legs.
            self.kept = {folder.name for folder in (home / "e2e-db-record").iterdir()}
            self.log = log.read_text()
        # GitHub keeps the last value an output was given.
        written = dict(pairs)
        return ran, json.loads(written.get("db", "{}")), written.get("artifact")

    def test_a_fetch_that_is_cut_off_leaves_every_stack_its_key(self):
        # The timeout kills the step in the middle of a fetch. A leg without a
        # key cannot run its control and goes red; one with a key and nothing
        # found saves a fresh dump. The plan has not answered, so none restores.
        cases = {
            "distributed": ({"distributed": False, "standalone": False}, None),
            "standalone": ({"distributed": True, "standalone": False}, "e2e-db-7-1"),
        }
        for stack, (found, artifact) in cases.items():
            with self.subTest(cut_off=stack):
                ran, db, handed = self.fetch_step(FAKE_CUT_OFF=stack)
                self.assertEqual(ran.returncode, -9, ran.stderr)
                self.assertEqual(
                    db,
                    {s: {"key": f"key-{s}", "found": f} for s, f in found.items()},
                )
                self.assertEqual(handed, artifact)

    def test_the_fetch_says_which_stacks_dumps_it_found(self):
        stacks = ("distributed", "standalone")
        cases = (
            ({}, set(stacks)),
            ({"FAKE_NONE": "distributed"}, {"standalone"}),
            ({"FAKE_NONE": "standalone"}, {"distributed"}),
            ({"FAKE_NONE": "distributed standalone"}, set()),
            # Fetched and refused by the check is not found.
            ({"FAKE_REFUSED": "distributed"}, {"standalone"}),
        )
        for fake, found in cases:
            with self.subTest(fake):
                ran, db, handed = self.fetch_step(**fake)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual(
                    db,
                    {
                        s: {"key": f"key-{s}", "found": s in found, "planned": True}
                        for s in stacks
                    },
                )
                self.assertEqual(handed, "e2e-db-7-1" if found else None)
                # A dump the check refused is not handed on with the others.
                self.assertEqual(self.kept, found)

    def test_a_run_that_is_no_dev_push_fetches_for_the_named_stacks_alone(self):
        pull = {"DEV_PUSH": "false"}
        both = {"distributed", "standalone"}
        for named, found in (
            ("", set()),
            ("standalone", {"standalone"}),
            ("distributed,standalone", both),
            (" standalone , distributed", both),
            ("distributed,other", {"distributed"}),
        ):
            with self.subTest(named=named):
                ran, db, _ = self.fetch_step(E2E_DB_REUSE=named, **pull)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual({s for s in db if db[s]["found"]}, found)
        # Cut off on the named stack: a key for both, no answer for either.
        ran, db, handed = self.fetch_step(
            E2E_DB_REUSE="standalone", FAKE_CUT_OFF="standalone", **pull
        )
        self.assertEqual(ran.returncode, -9, ran.stderr)
        self.assertEqual(
            db,
            {
                s: {"key": f"key-{s}", "found": False}
                for s in ("distributed", "standalone")
            },
        )
        self.assertIsNone(handed)

    PULL = {
        "DEV_PUSH": "false",
        "GITHUB_EVENT_NAME": "pull_request",
        "E2E_DB_REUSE": "distributed",
        "E2E_DB_FORWARD": "on",
    }

    def test_the_ancestor_path_is_off_unless_the_variable_turns_it_on(self):
        for value in ("", "off", "true"):
            with self.subTest(value=value):
                ran, db, _ = self.fetch_step(
                    FAKE_NONE="distributed",
                    FAKE_ANCESTORS="anc-1",
                    **{**self.PULL, "E2E_DB_FORWARD": value},
                )
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertNotIn("dump", db["distributed"])
                self.assertNotIn("ancestor-keys", self.log)
        self.assertIn(
            "E2E_DB_FORWARD: ${{ vars.E2E_DB_FORWARD }}\n",
            self.step(
                self.job("changes"),
                "Find each stack's saved database dump for this commit",
            ),
        )

    def test_a_miss_hands_on_the_newest_ancestors_dump_with_its_key(self):
        ran, db, handed = self.fetch_step(
            FAKE_NONE="distributed",
            FAKE_ANCESTORS="anc-1 anc-2 anc-3",
            FAKE_MISSING="anc-1",
            **self.PULL,
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(
            db["distributed"],
            {"key": "key-distributed", "found": True, "dump": "anc-2", "planned": True},
        )
        self.assertEqual(handed, "e2e-db-7-1")
        self.assertEqual(self.kept, {"distributed"})
        # From the test merge's base tip; standalone was not named.
        self.assertIn("ancestor-keys distributed tool --root", self.log)
        self.assertNotIn("ancestor-keys standalone", self.log)
        # An exact dump is found first and has no `dump`.
        ran, db, _ = self.fetch_step(FAKE_ANCESTORS="anc-1", **self.PULL)
        self.assertEqual(db["distributed"]["found"], True)
        self.assertNotIn("dump", db["distributed"])
        self.assertNotIn("ancestor-keys distributed", self.log)

    def test_a_later_attempt_never_migrates_forward(self):
        # "Re-run all jobs" after shard 3 or the Error Feed control found a
        # forward migrate wrong must boot from zero, not fail the same way.
        ran, db, _ = self.fetch_step(
            FAKE_NONE="distributed",
            FAKE_ANCESTORS="anc-1",
            **{**self.PULL, "GITHUB_RUN_ATTEMPT": "2"},
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertNotIn("dump", db["distributed"])
        self.assertNotIn("ancestor-keys", self.log)
        step = self.step(
            self.job("changes"), "Find each stack's saved database dump for this commit"
        )
        self.assertIn("$DEV_PUSH != true && $GITHUB_RUN_ATTEMPT == 1", step)
        self.assertIn(
            "if [[ $GITHUB_RUN_ATTEMPT != 1 ]] && jq -e 'has(\"error-feed\")'", step
        )
        self.assertIn("jq -c 'del(.[\"error-feed\"])'", step)

    def test_a_queue_entry_reads_the_ancestors_of_the_landed_branch(self):
        ran, db, _ = self.fetch_step(
            FAKE_NONE="distributed",
            FAKE_ANCESTORS="anc-1",
            **{
                **self.PULL,
                "GITHUB_EVENT_NAME": "merge_group",
                "BASE_REF": "refs/heads/dev",
            },
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn("git merge-base HEAD refs/remotes/origin/dev", self.log)
        self.assertEqual(db["distributed"]["dump"], "anc-1")

    def test_no_ancestor_means_from_zero_and_says_why(self):
        cases = {
            "every ancestor's dump is missing": {
                "FAKE_ANCESTORS": "anc-1 anc-2",
                "FAKE_MISSING": "anc-1 anc-2",
            },
            "no ancestor qualifies": {"FAKE_ANCESTORS": ""},
            "a policy tool from before ancestors": {
                "FAKE_OLD_POLICY": "1",
                "FAKE_ANCESTORS": "anc-1",
            },
            "a dev push saves instead": {
                "FAKE_ANCESTORS": "anc-1",
                "DEV_PUSH": "true",
                "GITHUB_EVENT_NAME": "push",
            },
        }
        for name, fake in cases.items():
            with self.subTest(name):
                ran, db, handed = self.fetch_step(
                    FAKE_NONE="distributed standalone", **{**self.PULL, **fake}
                )
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual(db["distributed"]["found"], False)
                self.assertNotIn("dump", db["distributed"])
                self.assertIsNone(handed)
                self.assertEqual(self.kept, set())
        _ran, _db, _ = self.fetch_step(
            FAKE_NONE="distributed", FAKE_ANCESTORS="", **self.PULL
        )
        self.assertIn(b"dump-fallback: distributed: no ancestor", _ran.stdout)
        _ran, _db, _ = self.fetch_step(
            FAKE_NONE="distributed",
            FAKE_ANCESTORS="anc-1",
            FAKE_MISSING="anc-1",
            **self.PULL,
        )
        self.assertIn(
            b"dump-fallback: distributed: no saved dump of an ancestor among 1 keys",
            _ran.stdout,
        )

    def test_a_switch_that_starts_with_a_dash_is_read_as_a_value(self):
        for value in ("-distributed", "--help", "-h", "--"):
            with self.subTest(value):
                for push in ("true", "false"):
                    ran, db, _ = self.fetch_step(E2E_DB_REUSE=value, DEV_PUSH=push)
                    self.assertEqual(ran.returncode, 0, ran.stderr)
                    self.assertEqual(
                        {s: db[s]["key"] for s in db},
                        {s: f"key-{s}" for s in ("distributed", "standalone")},
                    )
                # The real command, as the step calls it.
                with tempfile.TemporaryDirectory() as folder:
                    out = pathlib.Path(folder) / "plan.json"
                    code, _text = run_tool(
                        "plan", "--", value, '{"distributed": 8}', "{}", str(out)
                    )
                    self.assertEqual(code, 0)
                    self.assertIs(
                        json.loads(out.read_text())["distributed"]["restore"], False
                    )

    def test_a_leg_restores_before_its_boot_and_shard_2_never_does(self):
        e2e = self.job("e2e")
        order = [
            "Await the vendor image prefetch",
            "Download the saved database dump",
            "Restore the saved database dump",
            "Boot the e2e stack",
        ]
        at = [e2e.index(f"      - name: {name}\n") for name in order]
        self.assertEqual(at, sorted(at))
        download = self.step(e2e, order[1])
        self.assertIn(
            f"if: ${{{{ {self.MINE}.found == true"
            " && steps.db-prefetched.outputs.staged != 'true' }}\n",
            download,
        )
        self.assertIn("continue-on-error: true\n", download)
        stage = self.step(e2e, "Stage prefetched database dump")
        self.assertLess(
            e2e.index("      - name: Download the images built once for this run\n"),
            e2e.index(stage),
        )
        self.assertLess(
            e2e.index(stage),
            e2e.index("      - name: Build the stack images from PR code\n"),
        )
        self.assertIn(
            "if: ${{ steps.download-images.outcome == 'success' && "
            f"{self.MINE}.found == true && "
            "needs.changes.outputs.db_artifact != '' }}\n",
            stage,
        )
        self.assertNotRegex(stage, r"secrets\.|github\.token|TOKEN")
        # Staging moves the prefetched DB dump into $RUNNER_TEMP/e2e-db-record
        # and reports staged=true; if absent, it leaves staged unset so the
        # fallback download step still fetches the dump.
        for present in (True, False):
            with self.subTest(prefetched=present):
                work = pathlib.Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, work, ignore_errors=True)
                out = work / "github_output"
                out.write_text("")
                if present:
                    src = work / "e2e-images" / "e2e-db-42-1" / "distributed"
                    src.mkdir(parents=True)
                    (src / "dump.sql").write_text("-- ok\n")
                run = subprocess.run(
                    ["bash", "-e", "-c", self.run_block(stage)],
                    env={
                        **os.environ,
                        "RUNNER_TEMP": str(work),
                        "DB_ARTIFACT": "e2e-db-42-1",
                        "GITHUB_OUTPUT": str(out),
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                if present:
                    self.assertEqual(out.read_text(), "staged=true\n")
                    staged_dump = work / "e2e-db-record" / "distributed" / "dump.sql"
                    self.assertEqual(staged_dump.read_text(), "-- ok\n")
                    self.assertFalse((work / "e2e-images" / "e2e-db-42-1").exists())
                else:
                    self.assertEqual(out.read_text(), "")
                    self.assertFalse((work / "e2e-db-record").exists())
        restore = self.step(e2e, order[2])
        self.assertIn(f"if: ${{{{ {self.MINE}.restore == true }}}}\n", restore)
        self.assertIn(
            "ROLE: ${{ matrix.shard == 2 && 'zero' || 'restore' }}\n", restore
        )
        self.assertIn(f"KEY: ${{{{ {self.MINE}.key }}}}\n", restore)
        self.assertIn("STACK: ${{ matrix.stack }}\n", restore)
        self.assertIn("timeout 600 bash futureagi/.ci/e2e-db-restore.sh ||", restore)
        self.assertNotIn("continue-on-error", restore)
        self.assertNotRegex(restore + download, r"secrets\.|github\.token|TOKEN")
        # Shards 2 and 3 get fewer tests only when the plan says the stack restores.
        self.assertIn(
            f"      E2E_DB_RESTORES: ${{{{ {self.MINE}.restore == true }}}}\n", e2e
        )

    def test_every_distributed_leg_of_a_restoring_run_checks_temporals_attributes(self):
        e2e = self.job("e2e")
        check = self.step(e2e, "Check Temporal's eval-task search attributes")
        # After the suite, whatever its outcome; the leg from zero checks too.
        self.assertLess(
            e2e.index("      - name: Upload Redis diagnostics\n"), e2e.index(check)
        )
        self.assertIn(
            "if: ${{ !cancelled() && steps.boot.outcome == 'success' && "
            f"matrix.stack == 'distributed' && {self.MINE}.restore == true }}}}\n",
            check,
        )
        self.assertNotIn("matrix.shard", check)
        self.assertNotIn("continue-on-error", check)
        names = [
            n
            for n, _ in e2e_db.search_attributes(
                ROOT / "futureagi" / e2e_db.SEARCH_ATTRIBUTES
            )
        ]
        for listed, fails in (
            ("  Name  Type\n" + "".join(f"  {n}  Keyword\n" for n in names), False),
            ("  Name  Type\n" + "".join(f"  {n}  Keyword\n" for n in names[1:]), True),
            ("  Name  Type\n" + "".join(f"  {n}  Int\n" for n in names), True),
        ):
            with self.subTest(listed=listed):
                work = pathlib.Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, work, ignore_errors=True)
                (work / "futureagi").mkdir()
                (work / "futureagi/.ci").symlink_to(ROOT / "futureagi/.ci")
                (work / "futureagi/tfc").symlink_to(ROOT / "futureagi/tfc")
                (work / "bin").mkdir()
                (work / "listed").write_text(listed)
                (work / "bin/e2e").write_text(
                    '#!/usr/bin/env bash\necho "$*" >> calls\ncat listed\n'
                )
                (work / "bin/e2e").chmod(0o755)
                run = subprocess.run(
                    ["bash", "-e", "-c", self.run_block(check)],
                    cwd=work,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(run.returncode != 0, fails, run.stdout + run.stderr)
                self.assertEqual(
                    (work / "calls").read_text(),
                    "compose exec -T temporal temporal operator search-attribute list"
                    " --address temporal:7233 --namespace default\n",
                )
                if fails:
                    self.assertIn("::error title=E2E database reuse::", run.stdout)
                else:
                    self.assertEqual(
                        run.stdout.splitlines(),
                        [
                            f"Temporal search attribute on this leg: {n} Keyword"
                            for n in names
                        ],
                    )

    def attribute_check(self, listing, result=None, product=None):
        """The check's own shell; `listing` is the body of `bin/e2e`."""
        check = self.step(
            self.job("e2e"), "Check Temporal's eval-task search attributes"
        )
        work = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        path = work / "result"
        if result:
            path.write_text(result + "\nsuite: success\n")
        ci = ROOT / "futureagi/.ci"
        scripts = {"bin/e2e": 'echo "$*" >> "$CALLS"\n' + listing}
        tool = f'exec "{sys.executable}" -I "{ci}/e2e_db.py"'
        source = ROOT / "futureagi" / e2e_db.SEARCH_ATTRIBUTES
        if product:
            source = work / "product.py"
            source.write_text(product)
        scripts["stubs/python3"] = f'{tool} search-attributes "{source}"\n'
        return self.run_step(check, scripts, {"RESULT": str(path)})

    def test_the_attribute_check_tries_to_list_three_times(self):
        names = [
            n
            for n, _ in e2e_db.search_attributes(
                ROOT / "futureagi" / e2e_db.SEARCH_ATTRIBUTES
            )
        ]
        listed = "".join(f"echo '  {n}  Keyword'\n" for n in names)
        for failures, fails in ((0, False), (1, False), (2, False), (3, True)):
            with self.subTest(failures=failures):
                run, calls = self.attribute_check(
                    f'if (( $(grep -c "attribute list" "$CALLS") <= {failures} )); then\n'
                    "  echo 'Namespace default is not found' >&2; exit 1\nfi\n" + listed
                )
                self.assertEqual(run.returncode != 0, fails, run.stdout + run.stderr)
                self.assertEqual(
                    calls.count("search-attribute list"), min(failures + 1, 3)
                )
                # It waits between tries, and not after the last one.
                self.assertEqual(calls.count("sleep 5"), min(failures, 2))
                if fails:
                    self.assertIn("::error title=E2E database reuse::", run.stdout)
                    self.assertIn("Namespace default is not found", run.stdout)

    def test_the_attribute_check_says_why_it_cannot_read_the_products_file(self):
        refused = 'A = SearchAttributeKey.for_datetime("When")\n'
        for result, fails in (
            ("fell back: could not read the eval-task search attributes", False),
            ("zero", False),
            (None, False),
            # A leg that restored has nothing but the bridge: it is not trusted.
            ("restored", True),
        ):
            with self.subTest(result):
                run, calls = self.attribute_check("exit 9\n", result, refused)
                self.assertEqual(run.returncode != 0, fails, run.stdout + run.stderr)
                self.assertIn("SearchAttributeKey.for_datetime(...)", run.stdout)
                self.assertNotIn("E2E database dump", run.stdout)
                kind = "error" if fails else "warning"
                self.assertEqual(
                    re.findall(
                        r"^::(\w+) title=E2E database reuse::", run.stdout, re.M
                    ),
                    [kind],
                )
                self.assertNotIn("search-attribute list", calls)

    def test_a_restore_step_that_stops_is_undone(self):
        restore = self.step(self.job("e2e"), "Restore the saved database dump")
        undo = (
            'if [[ $1 == undo ]]; then echo "undo: $2" >> "$CALLS"; exit "$UNDO"; fi\n'
        )
        # The script's exit, the undo's exit, whether it is undone, the step's exit.
        for script, undone, undo_is, code in (
            ("exit 1\n", True, 0, 0),
            ("kill -TERM $$\n", True, 0, 0),
            ("exit 124\n", True, 0, 0),
            ("exit 1\n", True, 5, 5),
            ("kill -TERM $$\n", True, 5, 5),
            ('echo restored > "$RESULT"\n', False, 0, 0),
            # The script could not undo its own restore: nothing more is tried.
            ("exit 5\n", False, 0, 5),
        ):
            with self.subTest(script=script, undo=undo_is):
                work = pathlib.Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, work, ignore_errors=True)
                run, calls = self.run_step(
                    restore,
                    {"futureagi/.ci/e2e-db-restore.sh": undo + script},
                    {"RESULT": str(work / "result"), "UNDO": str(undo_is)},
                )
                self.assertEqual(run.returncode, code, run.stderr)
                self.assertEqual(
                    calls, "undo: the restore step stopped\n" if undone else ""
                )
        # A step that fails here ends the leg before its boot: the boot and the
        # suite run only on success, and nothing lets this step's failure pass.
        e2e = self.job("e2e")
        for name in ("Boot the e2e stack", "Run E2E suite"):
            self.assertNotIn("\n        if:", self.step(e2e, name))
        self.assertNotIn("continue-on-error", restore)
        self.assertNotIn("|| true", restore)

    def test_the_control_fails_every_run_on_a_difference_and_a_dev_push_on_any_failure(
        self,
    ):
        e2e = self.job("e2e")
        suite = e2e.index("      - name: Run E2E suite\n")
        control = self.step(
            e2e, "Compare the saved database dump with a fresh migrate, and save one"
        )
        self.assertLess(suite, e2e.index(control))
        self.assertIn(
            f"if: ${{{{ !cancelled() && steps.boot.outcome == 'success' && matrix.shard == 3"
            f" && ({self.DEV_PUSH} || {self.MINE}.restore == true || {self.QUEUE_SAVE}) }}}}\n",
            control,
        )
        # Below the step's own limit, or the script's exit code is not read.
        self.assertIn("timeout-minutes: 30\n", control)
        self.assertIn(
            "timeout 1700 bash futureagi/.ci/e2e-db-control.sh || status=$?\n", control
        )
        # On a hit it compares even when this leg's own restore fell back:
        # nothing in its condition reads the leg's result.
        self.assertNotIn("db-restore", control)
        self.assertIn(f"FOUND: ${{{{ {self.MINE}.found == true }}}}\n", control)
        self.assertIn(f"DEV_PUSH: ${{{{ {self.DEV_PUSH} }}}}\n", control)
        self.assertIn(
            f"PRODUCE: ${{{{ ({self.DEV_PUSH}) || {self.QUEUE_SAVE} }}}}\n",
            control,
        )
        self.assertIn(
            "RECORD: ${{ runner.temp }}/e2e-db-record/${{ matrix.stack }}\n", control
        )
        self.assertNotRegex(control, r"secrets\.|github\.token|TOKEN")
        self.assertIn(f"DUMP_KEY: ${{{{ {self.MINE}.dump }}}}\n", control)
        # An ancestor's dump (DUMP_KEY) was never compared by a dev push: a
        # control that cannot run fails that run too. On a fork-free dev merge
        # group saving a fresh dump (DEV_PUSH=false, PRODUCE=true), exit 3
        # still fails while infra errors warn so valid PRs are not ejected.
        for dev_push, produce, dump, status, fails in (
            ("true", "true", "", 0, False),
            ("true", "true", "", 1, True),
            ("true", "true", "", 3, True),
            ("false", "true", "", 0, False),
            ("false", "true", "", 1, False),
            ("false", "true", "", 3, True),
            ("false", "false", "", 0, False),
            ("false", "false", "", 1, False),
            ("false", "false", "", 3, True),
            ("false", "false", "anc", 0, False),
            ("false", "false", "anc", 1, True),
            ("false", "false", "anc", 124, True),
            ("false", "false", "anc", 3, True),
        ):
            with self.subTest(
                dev_push=dev_push, produce=produce, dump=dump, status=status
            ):
                run, _calls = self.run_step(
                    control,
                    {"futureagi/.ci/e2e-db-control.sh": f"exit {status}\n"},
                    {"DEV_PUSH": dev_push, "PRODUCE": produce, "DUMP_KEY": dump},
                )
                self.assertEqual(run.returncode != 0, fails, run.stdout)
                if status == 1 and dev_push == "false" and not dump:
                    self.assertIn("::warning", run.stdout)

    def test_a_dev_push_fails_a_fallen_back_leg_after_its_suite_and_uploads(self):
        e2e = self.job("e2e")
        late = self.step(
            e2e, "Fail a dev push whose leg could not restore the saved dump"
        )
        upload = self.step(e2e, "Upload this leg's database result")
        for earlier in (
            "Run E2E suite",
            "Upload report",
            "Save the database dump for later dev runs",
        ):
            self.assertLess(
                e2e.index(f"      - name: {earlier}\n"), e2e.index(late), earlier
            )
        self.assertLess(e2e.index(upload), e2e.index(late))
        self.assertIn(
            f"if: ${{{{ always() && steps.db-restore.outcome == 'success' && {self.DEV_PUSH} }}}}\n",
            late,
        )
        self.assertIn(f"if: ${{{{ always() && {self.RAN} }}}}\n", upload)
        self.assertIn(
            "name: db-reuse-${{ matrix.stack }}-${{ matrix.shard }}-attempt-${{ github.run_attempt }}\n",
            upload,
        )
        for result, fails in (
            ("restored", False),
            ("zero", False),
            ("miss: Postgres version", False),
            ("fell back: x", True),
        ):
            with self.subTest(result=result):
                work = pathlib.Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, work, ignore_errors=True)
                (work / "e2e-db-result").write_text(result + "\nsuite: failure\n")
                run = subprocess.run(
                    ["bash", "-e", "-c", self.run_block(late)],
                    env={**os.environ, "RUNNER_TEMP": str(work)},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(run.returncode != 0, fails, run.stdout)
                # The error names the restore's result, not the suite line.
                self.assertNotIn("suite:", run.stdout)
        note = self.step(e2e, "Note this leg's outcome for the database count")
        self.assertLess(e2e.index("      - name: Run E2E suite\n"), e2e.index(note))
        self.assertLess(e2e.index(note), e2e.index(upload))
        self.assertIn(f"if: ${{{{ always() && {self.RAN} }}}}\n", note)
        self.assertIn("OUTCOME: ${{ job.status }}\n", note)
        work = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        (work / "e2e-db-result").write_text("restored\n")
        subprocess.run(
            ["bash", "-e", "-c", self.run_block(note)],
            env={**os.environ, "RUNNER_TEMP": str(work), "OUTCOME": "failure"},
            check=True,
        )
        self.assertEqual(
            (work / "e2e-db-result").read_text(), "restored\nsuite: failure\n"
        )

    def test_the_dev_push_producer_still_saves_by_key(self):
        e2e = self.job("e2e")
        save = self.step(e2e, "Save the database dump for later dev runs")
        self.assertIn(
            f"if: ${{{{ !cancelled() && steps.db-control.outcome == 'success'"
            f" && matrix.shard == 3 && ({self.DEV_PUSH} || {self.QUEUE_SAVE}) }}}}\n",
            save,
        )
        self.assertIn("needs.queue-forks.outputs.forks == 'false'", save)
        self.assertIn(f"name: ${{{{ {self.MINE}.key }}}}\n", save)
        self.assertIn("if-no-files-found: ignore\n", save)
        self.assertIn("retention-days: 7\n", save)
        self.assertIn("overwrite: true\n", save)
        self.assertNotRegex(save, r"secrets\.|github\.token|TOKEN")
        # Referenced in the combined download pattern (2), stage step (2), and
        # fallback download step (1).
        self.assertEqual(e2e.count("db_artifact"), 5)
        # Every read of the plan's answer survives a run without one.
        for job in ("e2e", "db-reuse"):
            reads = re.findall(
                r"needs\.changes\.outputs\.db\b(?!_).{0,8}", self.job(job)
            )
            self.assertTrue(reads, job)
            for read in reads:
                self.assertIn(
                    read,
                    (
                        "needs.changes.outputs.db || '{}'",
                        "needs.changes.outputs.db || '', ",
                    ),
                    job,
                )

    def test_a_job_nothing_waits_for_counts_each_restoring_runs_legs(self):
        job = self.job("db-reuse")
        # queue-pool only picks the runner pool (hosted unless opted in).
        self.assertIn("    needs: [changes, e2e, queue-pool]\n", job)
        self.assertIn(
            "    if: ${{ !cancelled() && needs.changes.outputs.any == 'true'"
            " && contains(needs.changes.outputs.db || '',"
            """ '"restore":true')"""
            " && (github.event_name != 'pull_request' || !github.event.pull_request.draft) }}\n",
            job,
        )
        # A job's own condition cannot read its matrix: GitHub would refuse
        # the whole file. Each step checks its stack instead.
        condition = re.search(r"\n    if: (.*)\n", job).group(1)
        self.assertNotIn("matrix.", condition)
        for name in (
            "Download each leg's database result",
            "Count what each leg did with the saved database",
        ):
            self.assertIn(
                f"if: ${{{{ {self.MINE}.restore == true }}}}\n", self.step(job, name)
            )
        # The workflow's own read-only permissions; no token is used.
        self.assertNotIn("permissions:", job)
        self.assertNotRegex(job, r"secrets\.|github\.token|TOKEN")
        self.assertIn("permissions:\n  contents: read\n\n", self.text)
        self.assertIn("pattern: db-reuse-${{ matrix.stack }}-*\n", job)
        self.assertIn(
            'e2e_db.py summary "$RUNNER_TEMP/db-reuse" "$STACK" "$SHARD_TOTAL"'
            ' | tee -a "$GITHUB_STEP_SUMMARY"',
            job,
        )
        # No gate reads it.
        self.assertNotRegex(self.text, r"needs: \[[^]]*db-reuse")

    # The Skills cohorts (including native on Standalone) restore the same dump.
    # The campaign-executor job carries the same steps
    # (e2e/scripts/skills-ci.test.mjs keeps the two cohort jobs' steps equal),
    # switched off there by this condition.
    COHORTS = "matrix.cohort != 'campaign-executor'"

    def without_if(self, step):
        return [
            line
            for line in step.strip().splitlines()
            if not line.startswith("        if: ")
        ]

    def test_a_skills_leg_restores_before_its_boot_as_the_ordinary_legs_do(self):
        e2e, skills = self.job("e2e"), self.job("skills")
        order = [
            "Prepare verified Skills clients before stack boot",
            "Await the vendor image prefetch",
            "Download the saved database dump",
            "Restore the saved database dump",
            "Boot the e2e stack",
            "Run the Skills cohort",
        ]
        at = [skills.index(f"      - name: {name}\n") for name in order]
        self.assertEqual(at, sorted(at))
        download = self.step(skills, order[2])
        self.assertIn(
            f"if: ${{{{ {self.COHORTS} && {self.MINE}.found == true"
            " && steps.db-prefetched.outputs.staged != 'true' }}\n",
            download,
        )
        self.assertIn("continue-on-error: true\n", download)
        # The same artifact, into the same place, as the ordinary legs.
        self.assertEqual(
            self.without_if(download), self.without_if(self.step(e2e, order[2]))
        )
        restore = self.step(skills, order[3])
        ordinary = self.step(e2e, order[3])
        self.assertIn("        id: db-restore\n", restore)
        self.assertIn(
            f"if: ${{{{ {self.COHORTS} && {self.MINE}.restore == true }}}}\n", restore
        )
        # No shard here: the same run's e2e shards 2 and 3 keep the from-zero
        # and the control proofs, so every cohort restores.
        self.assertIn("          ROLE: restore\n", restore)
        for line in (
            f"KEY: ${{{{ {self.MINE}.key }}}}\n",
            "STACK: ${{ matrix.stack }}\n",
            'RESTORE: "true"\n',
            "RECORD: ${{ runner.temp }}/e2e-db-record/${{ matrix.stack }}\n",
            "RESULT: ${{ runner.temp }}/e2e-db-result\n",
        ):
            self.assertIn(line, restore)
            self.assertIn(line, ordinary)
        # The ordinary legs' shell, which test_a_restore_step_that_stops_is_undone
        # runs: the same ten-minute limit and the same undo.
        self.assertEqual(
            self.run_block(restore).strip(), self.run_block(ordinary).strip()
        )
        self.assertIn("timeout 600 bash futureagi/.ci/e2e-db-restore.sh ||", restore)
        self.assertNotIn("continue-on-error", restore)
        self.assertNotIn("|| true", restore)
        self.assertNotRegex(restore + download, r"secrets\.|github\.token|TOKEN")
        # A restore that could not be undone (exit 5) ends the leg before its
        # boot: the boot and the cohort run only on success.
        boot = self.step(skills, order[4])
        self.assertIn("        if: matrix.cohort != 'native' # ", boot)
        self.assertNotRegex(boot, r"always\(\)|cancelled\(\)|failure\(\)")
        self.assertNotIn("\n        if:", self.step(skills, order[5]))
        # Every read of the plan's answer survives a run without one.
        reads = re.findall(r"needs\.changes\.outputs\.db\b(?!_).{0,8}", skills)
        self.assertTrue(reads)
        for read in reads:
            self.assertEqual(read, "needs.changes.outputs.db || '{}'")
        # No leg result is uploaded: the db-reuse count reads the e2e legs'
        # alone, by name. No dump is compared or saved here either.
        self.assertNotIn("db-reuse", skills)
        for step in skills.split("\n      - ")[1:]:
            if "upload-artifact" in step:
                self.assertNotIn("e2e-db", step)
        self.assertNotIn("e2e-db-control.sh", skills)
        self.assertEqual(skills.count("db_artifact"), 5)

    def test_a_skills_leg_of_a_restoring_run_checks_temporals_attributes(self):
        e2e, skills = self.job("e2e"), self.job("skills")
        name = "Check Temporal's eval-task search attributes"
        check = self.step(skills, name)
        # After the cohort, whatever its outcome.
        for earlier in ("Run the Skills cohort", "Upload Skills execution receipt"):
            self.assertLess(
                skills.index(f"      - name: {earlier}\n"), skills.index(check), earlier
            )
        self.assertIn(
            "if: ${{ !cancelled() && steps.boot.outcome == 'success' && "
            "matrix.cohort != 'campaign-executor' && "
            f"matrix.stack == 'distributed' && {self.MINE}.restore == true }}}}\n",
            check,
        )
        self.assertIn("timeout-minutes: 3\n", check)
        self.assertIn("RESULT: ${{ runner.temp }}/e2e-db-result\n", check)
        self.assertNotIn("continue-on-error", check)
        # The ordinary legs' shell, which the attribute-check tests above run.
        self.assertEqual(
            self.run_block(check).strip(),
            self.run_block(self.step(e2e, name)).strip(),
        )

    def test_a_dev_push_fails_a_skills_leg_that_fell_back_after_its_cohort(self):
        e2e, skills = self.job("e2e"), self.job("skills")
        name = "Fail a dev push whose leg could not restore the saved dump"
        late = self.step(skills, name)
        for earlier in (
            "Run the Skills cohort",
            "Upload redacted Skills failure screenshots",
            "Upload Skills execution receipt",
            "Check Temporal's eval-task search attributes",
        ):
            self.assertLess(
                skills.index(f"      - name: {earlier}\n"), skills.index(late), earlier
            )
        # Skipped wherever the restore step was: native, the executor's leg.
        self.assertIn(
            f"if: ${{{{ always() && steps.db-restore.outcome == 'success' && {self.DEV_PUSH} }}}}\n",
            late,
        )
        # The ordinary legs' shell, which
        # test_a_dev_push_fails_a_fallen_back_leg_after_its_suite_and_uploads runs.
        self.assertEqual(
            self.run_block(late).strip(), self.run_block(self.step(e2e, name)).strip()
        )

    def test_no_job_gained_a_permission_or_a_dependency(self):
        # queue-forks: a merge group's fork answer for the read-only cache
        # login (merge-queue-runners.test.mjs); it reads no database state.
        # e2e-images: the images built once for the run (.github/scripts/
        # e2e_images.py); it reads no database state either.
        # Whitespace-insensitive: a formatter may wrap a long `needs` list.
        def flat(text):
            return " ".join(text.split()).replace("[ ", "[").replace(", ]", "]")

        self.assertIn(
            "needs: [changes, lock-wheels, queue-forks, e2e-images, e2e-images-frontend]",
            flat(self.job("e2e")),
        )
        self.assertNotIn("actions: read", self.job("e2e"))
        self.assertIn(
            "needs: [changes, lock-wheels, skill-packages, queue-forks, e2e-images, e2e-images-frontend]",
            flat(self.job("skills")),
        )
        self.assertNotIn("actions: read", self.job("skills"))

    EF = "fromJSON(needs.changes.outputs.db || '{}')['error-feed']"

    def test_every_error_feed_leg_restores_before_its_boot(self):
        job = self.job("error-feed")
        restore = self.step(job, "Restore the saved database dump")
        boot = self.step(
            job, "Boot the entitled stack and verify its images and one-shot services"
        )
        download = self.step(job, "Download the saved database dump")
        self.assertLess(job.index(download), job.index(restore))
        self.assertLess(job.index(restore), job.index(boot))
        # After the licence: the entitled compose project needs it.
        self.assertLess(
            job.index("Generate a one-day profile licence"), job.index(restore)
        )
        self.assertIn(
            f"if: ${{{{ {self.EF}.restore == true"
            " && steps.db-prefetched.outputs.staged != 'true' }}\n",
            download,
        )
        self.assertIn(f"if: ${{{{ {self.EF}.restore == true }}}}\n", restore)
        # No zero leg: every leg, whatever its number.
        self.assertNotIn("matrix.leg", restore)
        for line in (
            f"KEY: ${{{{ {self.EF}.key }}}}\n",
            f"DUMP_KEY: ${{{{ {self.EF}.dump }}}}\n",
            "STACK: error-feed\n",
            "ROLE: restore\n",
            "RECORD: ${{ runner.temp }}/e2e-db-record/distributed\n",
        ):
            self.assertIn(line, restore)
        self.assertIn("bash futureagi/.ci/e2e-db-restore.sh undo", restore)

    def boot(self, ups_fail, result):
        boot = self.step(
            self.job("error-feed"),
            "Boot the entitled stack and verify its images and one-shot services",
        )
        # Up to the boot: the image and bootstrap checks are not the point.
        boot = boot.split("          bin/e2e verify-images", 1)[0]
        e2e = (
            'echo "$*" >> "$CALLS"\n'
            'if [[ $1 == up ]]; then n=$(grep -c "^up" "$CALLS")\n'
            f"  (( n > {ups_fail} )) || exit 1; fi\n"
        )
        restore = 'echo "restore $*" >> "$CALLS"\n'
        folder = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "e2e-db-result").write_text(result)
        return self.run_step(
            boot,
            {
                "bin/e2e": e2e,
                "futureagi/.ci/e2e-db-restore.sh": restore,
                "stubs/sudo": "",
                "stubs/rg": "",
            },
            {
                "ERROR_FEED_DIR": str(folder),
                "IMAGE_TAG": "t",
                "RESULT": str(folder / "e2e-db-result"),
            },
        )

    def test_a_failed_boot_on_a_restored_dump_boots_again_from_zero(self):
        run, calls = self.boot(1, "restored\n")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(
            [c for c in calls.splitlines() if c.startswith(("up", "restore"))],
            ["up", "restore undo the boot on the restored dump failed", "up"],
        )
        # A leg that did not restore fails as before, with one boot.
        for result in ("fell back: x\n", "off\n", ""):
            with self.subTest(result=result):
                run, calls = self.boot(1, result)
                self.assertNotEqual(run.returncode, 0)
                self.assertNotIn("restore undo", calls)
        # A second boot from zero that fails fails the leg.
        run, _calls = self.boot(2, "restored\n")
        self.assertNotEqual(run.returncode, 0)

    def test_the_error_feed_control_runs_on_every_event_and_gates_the_run(self):
        job = self.job("error-feed-db-control")
        self.assertIn("    name: Error Feed E2E (db control)\n", job)
        self.assertIn(
            "    needs: [changes, lock-wheels, queue-forks, e2e-images]\n", job
        )
        condition = re.search(r"\n    if: (.*)\n", job).group(1)
        self.assertIn(f"{self.EF}.restore == true", condition)
        self.assertIn("needs.changes.outputs.error_feed_needed == 'true'", condition)
        # Merge queue and dev pushes too: only a draft skips it.
        self.assertNotIn("merge_group", condition)
        self.assertNotIn("event_name == 'push'", condition)
        self.assertIn(
            "github.event_name != 'pull_request' || !github.event.pull_request.draft",
            condition,
        )
        compare = self.step(
            job,
            "Compare the restored and forward-migrated dump with a fresh entitled migrate",
        )
        for line in (
            'FOUND: "true"\n',
            'PRODUCE: "false"\n',
            f"DUMP_KEY: ${{{{ {self.EF}.dump }}}}\n",
            "RECORD: ${{ runner.temp }}/e2e-db-record/distributed\n",
            "run: timeout 2000 bash futureagi/.ci/e2e-db-control.sh\n",
        ):
            self.assertIn(line, compare)
        # Never at the job: only the cache login and the download of the run's
        # images (a missing image makes the job build it) continue on error.
        self.assertNotIn("\n    continue-on-error", job)
        self.assertEqual(job.count("continue-on-error"), 2)
        self.assertIn(
            "continue-on-error: true\n",
            self.step(job, "Download the images built once for this run"),
        )
        self.assertIn("      E2E_STACK: error-feed\n", job)
        gate = self.job("e2e-tests")
        self.assertRegex(gate, r"    needs:\s*\[[^\]]*\berror-feed-db-control\b")

    def test_a_failed_or_missing_error_feed_control_fails_e2e_tests_pass(self):
        # The Error Feed step of the gate: E2E profile parity leaves it out.
        step = self.step(
            self.job("e2e-tests"), "Require the Error Feed result selected by the plan"
        )
        self.assertIn(
            f"RESTORED: ${{{{ needs.changes.outputs.error_feed_needed == 'true' && {self.EF}.restore == true }}}}\n",
            step,
        )
        self.assertIn("CONTROL: ${{ needs.error-feed-db-control.result }}\n", step)
        for restored, control, passes in (
            ("true", "success", True),
            ("false", "skipped", True),
            ("true", "failure", False),
            ("true", "cancelled", False),
            ("true", "skipped", False),
            ("false", "failure", False),
        ):
            with self.subTest(restored=restored, control=control):
                run, _ = self.run_step(
                    step,
                    {},
                    {
                        "NEEDED": "true",
                        "ERROR_FEED": "success",
                        "RESTORED": restored,
                        "CONTROL": control,
                    },
                )
                self.assertEqual(run.returncode == 0, passes, run.stdout)


if __name__ == "__main__":
    unittest.main()
