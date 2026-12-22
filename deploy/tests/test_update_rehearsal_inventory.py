"""The reviewed field shapes and the source reader fail closed.

scripts/update_rehearsal_inventory.py holds the shape check every family's
programs embed; deploy/tests/reference_inventory_sources.py reads the models at
the release tags, main and this checkout. Each refusal is pinned here, and the
shape check, rendered for each family, runs against every shape of the
error-feed, call-snapshot, test-execution and call-execution inventories.
"""

import ast
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest import mock

from deploy.tests import reference_inventory_sources as sources
from scripts import update_rehearsal_call_snapshot_reference as call_snapshot
from scripts import update_rehearsal_inventory as inventory
from scripts import update_rehearsal_investigation_reference as investigation
from scripts import update_rehearsal_shipping as shipping
from scripts import update_rehearsal_test_execution_reference as test_execution
from scripts import update_rehearsal_trace_reference as trace

ROOT = Path(__file__).resolve().parents[2]
# The scripts a test runs with runpy from futureagi/, where `scripts` is futureagi/scripts.
STANDALONE_SCRIPTS = (
    "scripts/update_rehearsal_call_snapshot_reference.py",
    "scripts/update_rehearsal_eval_task_reference.py",
    "scripts/update_rehearsal_investigation_reference.py",
    "scripts/update_rehearsal_test_execution_reference.py",
    "scripts/update_rehearsal_trace_reference.py",
)


class ShapeListTests(unittest.TestCase):
    def test_check_shapes_refuses_every_malformed_inventory(self):
        cases = {
            "no reviewed shape for M": [{"M": {}}, {"M": None}, {"M": [("id",)]}],
            "malformed shape for M": [
                {"M": {"": ("id",)}},
                {"M": {1: ("id",)}},
                {"M": {"v1": ["id"]}},
                {"M": {"v1": ()}},
            ],
            "duplicate field or shape for M": [
                {"M": {"v1": ("id", "id")}},
                {"M": {"v1": ("id", "a"), "v2": ("a", "id")}},
            ],
        }
        for message, bad in cases.items():
            for value in bad:
                with (
                    self.subTest(value=value),
                    self.assertRaisesRegex(ValueError, "^" + message + "$"),
                ):
                    inventory.check_shapes(value)
        good = {"M": {"v1": ("id",), "dev": ("id", "a")}}
        self.assertIs(inventory.check_shapes(good), good)

    def test_common_fields_needs_a_shape_and_keeps_only_shared_names(self):
        with self.assertRaisesRegex(ValueError, "at least one reviewed shape"):
            inventory.common_fields({})
        self.assertEqual(
            inventory.common_fields({"v1": ("id", "a"), "dev": ("id", "b")}), {"id"}
        )

    def test_shape_check_writes_the_family_into_each_assert_literal(self):
        for bad in ("", "Trace", "1trace", "trace-ref", "trace'", "trace\n", None, 7):
            with (
                self.subTest(family=bad),
                self.assertRaisesRegex(ValueError, "^malformed family name$"),
            ):
                inventory.shape_check(bad)
        text = inventory.shape_check("trace")
        self.assertIn("'trace_reference: field inventory drift '", text)
        self.assertIn("'trace_reference: unwritten field without default '", text)
        self.assertNotIn("FAMILY", text)
        self.assertNotIn("family", text)


def shape_check(family):
    env = {}
    exec(inventory.shape_check(family), env)  # noqa: S102 - the program text the families embed
    return env["inventory_shape"]


def field(name, null=False, default=False, **flags):
    return SimpleNamespace(name=name, null=null, has_default=lambda: default, **flags)


def model(name, fields):
    return type(name, (), {"_meta": SimpleNamespace(concrete_fields=list(fields))})


FAMILIES = (
    ("error_feed", shipping.ERROR_FEED_REFERENCE_INVENTORY),
    ("call_snapshot", call_snapshot.SNAPSHOT_INVENTORY),
    ("test_execution", test_execution.TEST_EXECUTION_INVENTORY),
    ("call_execution", test_execution.CALL_EXECUTION_INVENTORY),
)


class InventoryShapeTests(unittest.TestCase):
    """The program-side check, on every shape of the four families named in review."""

    def test_each_reviewed_shape_is_accepted_and_anything_else_refused(self):
        for family, models in FAMILIES:
            for name, shapes in models.items():
                common = inventory.common_fields(shapes)
                check = shape_check(family)
                for label, names in shapes.items():
                    with self.subTest(family=family, model=name, shape=label):
                        # Fields outside the common set are nullable, as reviewed.
                        fields = [field(n, null=n not in common) for n in names]
                        self.assertEqual(check(model(name, fields), shapes), label)
                        drift = (
                            "^"
                            + family
                            + "_reference: field inventory drift "
                            + name
                            + "$"
                        )
                        with self.assertRaisesRegex(AssertionError, drift):
                            check(
                                model(name, fields + [field("unreviewed", null=True)]),
                                shapes,
                            )
                        kept = min(
                            common
                        )  # in every shape, so dropping it matches none
                        with self.assertRaisesRegex(AssertionError, drift):
                            check(
                                model(name, [f for f in fields if f.name != kept]),
                                shapes,
                            )
                        uncommon = [n for n in names if n not in common]
                        if uncommon:
                            required = [
                                field(n, null=n not in common and n != uncommon[0])
                                for n in names
                            ]
                            with self.assertRaisesRegex(
                                AssertionError,
                                "^"
                                + family
                                + "_reference: unwritten field without default "
                                + name
                                + "."
                                + uncommon[0]
                                + "$",
                            ):
                                check(model(name, required), shapes)

    def test_an_unwritten_field_needs_a_python_side_default(self):
        # The seed's comparators read the model's own values back, so a field
        # filled only by the database (db_default) would never compare equal.
        check = shape_check("f")
        shapes = {"v1": ("id",), "dev": ("id", "extra")}
        for ok in (
            field("extra", null=True),
            field("extra", default=True),
            field("extra", auto_now=True),
            field("extra", auto_now_add=True),
        ):
            with self.subTest(ok=ok):
                self.assertEqual(check(model("M", [field("id"), ok]), shapes), "dev")
        with self.assertRaisesRegex(
            AssertionError, "unwritten field without default M.extra$"
        ):
            check(model("M", [field("id"), field("extra", db_default=0)]), shapes)


# Each family's written fields, the inventory they are checked against and
# the program that runs the shape check before any write.
def written_families():
    return (
        (
            "error_feed",
            shipping.ERROR_FEED_REFERENCE_INVENTORY,
            shipping.ERROR_FEED_REFERENCE_WRITTEN,
            shipping.ERROR_FEED_REFERENCE_PREPARE,
        ),
        (
            "call_snapshot",
            call_snapshot.SNAPSHOT_INVENTORY,
            call_snapshot.SNAPSHOT_WRITTEN,
            call_snapshot.PREPARE,
        ),
        (
            "test_execution",
            test_execution.TEST_EXECUTION_INVENTORY,
            test_execution.TEST_EXECUTION_WRITTEN,
            test_execution.PREPARE,
        ),
        (
            "call_execution",
            test_execution.CALL_EXECUTION_INVENTORY,
            test_execution.CALL_EXECUTION_WRITTEN,
            test_execution.CALL_PREPARE,
        ),
        (
            "trace",
            trace.TRACE_REFERENCE_INVENTORY,
            trace.TRACE_REFERENCE_WRITTEN,
            trace.SCHEMA_CHECK,
        ),
        (
            "investigation",
            investigation.INVESTIGATION_REFERENCE_INVENTORY,
            investigation.INVESTIGATION_REFERENCE_WRITTEN,
            investigation.PLAIN_SCHEMA_CHECK,
        ),
    )


class InsertedFieldTests(unittest.TestCase):
    """Every row a seed inserts is built with each field its family declares written.

    Django fills a field a row was not built with ('' for a text field with no
    default), so an insert alone cannot show that a declared field went unwritten.
    """

    class M:
        def __init__(self, **fields):
            self.fields = fields

    @staticmethod
    def build(written):
        env = {}
        exec(inventory.insert_check("f", written), env)  # noqa: S102 - the program text the families embed
        return env["build"]

    def test_a_row_without_a_declared_field_is_refused(self):
        build = self.build({"M": ("id", "a", "b")})
        with self.assertRaisesRegex(
            AssertionError, "^f_reference: declared written field not inserted M.a$"
        ):
            build(self.M, id=1, b_id=2)

    def test_a_row_with_every_declared_field_by_name_or_column_is_built(self):
        build = self.build({"M": ("id", "a", "b")})
        for fields in (
            {"id": 1, "a": "", "b": 2},
            {"id": 1, "a": "", "b_id": 2, "c": 3},
        ):
            with self.subTest(fields=fields):
                row = build(self.M, **fields)
                self.assertIsInstance(row, self.M)
                self.assertEqual(row.fields, fields)

    def test_a_model_without_a_written_list_is_not_checked(self):
        build = self.build({"Other": ("id", "a")})
        self.assertEqual(build(self.M, id=1).fields, {"id": 1})

    def test_the_family_name_is_literal_in_the_messages(self):
        text = inventory.insert_check("trace", {})
        self.assertIn("'trace_reference: declared written field not inserted '", text)
        self.assertNotIn("FAMILY", text)
        for bad in ("", "Trace", "trace-x", None):
            with (
                self.subTest(bad=bad),
                self.assertRaisesRegex(ValueError, "malformed family name"),
            ):
                inventory.insert_check(bad, {})

    # Programs that insert without a written list, and why.
    UNLISTED = MappingProxyType(
        {
            # The model hub and the older seed families declare no written list.
            **{
                "scripts.update_rehearsal_shipping." + name: "no written list"
                for name in vars(shipping)
                if name.startswith(("MODEL_HUB_", "REFERENCE_SEED"))
            },
            # The backfill path runs only on a source before 0118 and is checked
            # against its own SOURCE_FIELDS; the written list is the plain path's.
            "scripts.update_rehearsal_investigation_reference.PREPARE": "backfill path",
            "scripts.update_rehearsal_investigation_reference.CHUNK": "backfill path",
        }
    )

    def test_every_family_with_a_written_list_builds_its_rows_through_the_check(self):
        # eval_task is not here: its matching() reads back exactly the declared
        # columns and indexes each payload row by every one of them.
        modules = (shipping, call_snapshot, test_execution, investigation, trace)
        checked = 0
        for module in modules:
            texts = {n: t for n, t in vars(module).items() if isinstance(t, str)}
            for name, text in texts.items():
                key = module.__name__ + "." + name
                # Whole programs only: a piece other programs are built from is
                # checked as part of them.
                if "bulk_create(" not in text or any(
                    text in other for o, other in texts.items() if o != name
                ):
                    continue
                if key in self.UNLISTED:
                    continue
                with self.subTest(program=key):
                    self.assertIn("\ndef build(model,**fields):\n", text)
                    self.assertEqual(direct_builds(text), [])
                    checked += 1
        self.assertGreaterEqual(checked, 10)

    def test_a_direct_build_of_a_listed_model_is_found(self):
        program = (
            "def build(model,**fields):\n"
            "    declared={'TraceErrorGroup': ('id',)}.get(model.__name__,())\n"
            "    return model(**fields)\n"
            "Group=apps.get_model('tracer','TraceErrorGroup')\n"
            "Project=apps.get_model('tracer','Project')\n"
            "rows=[Group(id=1), build(Group,id=2), Project(id=3)]\n"
            "more=[model(**row) for row in rows]\n"
            "kinds=[models[kind](**row) for row in rows]\n"
            "stub=models[kind](pk=1,created_at=None)\n"
            "Group.all_objects.bulk_update([Group(id=1,title='')],['title'])\n"
            "Group.objects.create(id=4)\n"
            "Group.all_objects.get_or_create(id=5)\n"
            "models[kind].objects.update_or_create(id=6)\n"
            "Project.objects.create(id=7)\n"
            "Group.objects.bulk_create([build(Group,id=8)])\n"
        )
        self.assertEqual(direct_builds(program), [6, 7, 8, 11, 12, 13])


def direct_builds(text):
    """The lines that build a row of a model with a written list other than
    through build(): a call of a name bound to such a model by apps.get_model,
    of `model`, or of `models[...]`, or a create, get_or_create or
    update_or_create on one of their managers. A constructor call with pk=, or
    inside a bulk_update call, builds an update stub rather than a row to
    insert; test_execution collects such stubs before its bulk_update call."""
    tree = ast.parse(text)
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    check = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "build"
    )
    declared = ast.literal_eval(
        next(node for node in ast.walk(check) if isinstance(node, ast.Dict))
    )
    bound = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and getattr(node.value.func, "attr", None) == "get_model"
        and getattr(node.value.args[-1], "value", None) in declared
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    def exempt(node):
        while node in parents:
            node = parents[node]
            if node is check or (
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", None) == "bulk_update"
            ):
                return True
        return False

    def builds_a_row(func):
        if isinstance(func, ast.Name):
            return func.id in bound or func.id == "model"
        return (
            isinstance(func, ast.Subscript)
            and getattr(func.value, "id", None) == "models"
        )

    def creates_a_row(func):
        # Model.<manager>.create(...) and its get_or_create, update_or_create.
        return (
            isinstance(func, ast.Attribute)
            and func.attr in ("create", "get_or_create", "update_or_create")
            and isinstance(func.value, ast.Attribute)
            and builds_a_row(func.value.value)
        )

    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and not exempt(node)
        and (
            creates_a_row(node.func)
            or (
                builds_a_row(node.func)
                and not any(keyword.arg == "pk" for keyword in node.keywords)
            )
        )
    )


class WrittenFieldTests(unittest.TestCase):
    """Fields in every shape that a seed leaves unwritten need a default too."""

    SHAPES = MappingProxyType({"v1": ("id", "a", "b"), "dev": ("id", "a", "b", "c")})

    def test_check_written_refuses_a_list_a_seed_cannot_meet_on_every_shape(self):
        shapes = {"M": self.SHAPES}
        self.assertEqual(
            inventory.check_written(shapes, {"M": ("id", "a")}), {"M": ("id", "a")}
        )
        for bad, message in (
            ({}, "^written fields must name every inventory model$"),
            (
                {"M": ("id",), "N": ("id",)},
                "^written fields must name every inventory model$",
            ),
            ({"M": ()}, "^malformed written fields for M$"),
            ({"M": ["id"]}, "^malformed written fields for M$"),
            ({"M": ("id", "id")}, "^malformed written fields for M$"),
            (
                {"M": ("id", "c")},
                (
                    "^M writes c, which shape v1 lacks; delete that shape if it is "
                    "retired, else leave the field unwritten$"
                ),
            ),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, message):
                inventory.check_written(shapes, bad)

    def test_an_unwritten_field_every_shape_has_needs_a_default(self):
        check = shape_check("f")
        fields = [field("id"), field("a"), field("b"), field("c", null=True)]
        self.assertEqual(
            check(model("M", fields), self.SHAPES, ("id", "a", "b")), "dev"
        )
        with self.assertRaisesRegex(
            AssertionError, "^f_reference: unwritten field without default M.a$"
        ):
            check(model("M", fields), self.SHAPES, ("id", "b"))
        # Without a written list the shared fields stay unchecked, as before.
        self.assertEqual(check(model("M", fields), self.SHAPES), "dev")

    def test_a_written_field_outside_the_shared_set_is_refused(self):
        check = shape_check("f")
        fields = [field("id"), field("a"), field("b"), field("c", null=True)]
        with self.assertRaisesRegex(
            AssertionError, "^f_reference: written field outside the shared set M.c$"
        ):
            check(model("M", fields), self.SHAPES, ("id", "a", "b", "c"))

    def test_every_family_writes_only_shared_fields_and_checks_the_rest(self):
        for family, shapes, written, program in written_families():
            with self.subTest(family=family):
                self.assertIs(inventory.check_written(shapes, written), written)
                self.assertIn("\nWRITTEN = " + repr(written) + "\n", program)
                calls = [
                    line
                    for line in program.splitlines()
                    if "inventory_shape(" in line and "def inventory_shape(" not in line
                ]
                self.assertTrue(calls)
                for line in calls:
                    self.assertRegex(line, r"inventory_shape\(model,.*,WRITTEN\[")


class StandaloneScriptTests(unittest.TestCase):
    def test_each_family_script_runs_with_futureagi_first_on_the_path(self):
        # Backend CI runs these with runpy from futureagi/, whose own scripts/
        # directory is then the `scripts` package.
        program = "import runpy,sys\nsys.path[:0]=[sys.argv[1]]\nrunpy.run_path(sys.argv[2])\n"
        for path in STANDALONE_SCRIPTS:
            with self.subTest(script=path):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        program,
                        str(ROOT / "futureagi"),
                        str(ROOT / path),
                    ],
                    cwd=str(ROOT / "futureagi"),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr[-2000:])


class ReleaseSelectionTests(unittest.TestCase):
    def test_upgrade_floor_must_name_exactly_one_stable_version(self):
        for text in (
            "",
            "# only a comment\n",
            "v1.2.3\nv1.2.4\n",
            "v1.2\n",
            "1.2.3\n",
            "v1.2.3-rc1\n",
        ):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as root:
                (Path(root) / "deploy/update").mkdir(parents=True)
                (Path(root) / "deploy/update/upgrade-floor").write_text(text)
                with (
                    mock.patch.object(sources, "ROOT", Path(root)),
                    self.assertRaisesRegex(
                        AssertionError, "exactly one stable version"
                    ),
                ):
                    sources.upgrade_floor()

    def test_seedable_releases_are_the_newest_stable_tags_at_or_above_the_floor(self):
        tags = "v1.9.0 v1.10.0 v1.10.1-rc1 v1.8.9 v1.11.0 v2.0.0rc v1.10.2 nightly"
        with (
            mock.patch.object(sources, "upgrade_floor", return_value="v1.9.0"),
            mock.patch.object(sources, "_git", return_value=tags.replace(" ", "\n")),
        ):
            self.assertEqual(
                sources.seedable_releases(), ["v1.11.0", "v1.10.2", "v1.10.0"]
            )
            self.assertEqual(
                sources.seedable_releases(5),
                ["v1.11.0", "v1.10.2", "v1.10.0", "v1.9.0"],
            )

    def test_no_tag_at_or_above_the_floor_fails_instead_of_skipping(self):
        for tags in ("", "v1.8.9\nv1.10.0-rc1"):
            with (
                self.subTest(tags=tags),
                mock.patch.object(sources, "upgrade_floor", return_value="v1.9.0"),
                mock.patch.object(sources, "_git", return_value=tags),
                self.assertRaisesRegex(AssertionError, "no stable release tag"),
            ):
                sources.seedable_releases()

    def test_a_missing_main_fails_instead_of_skipping(self):
        with (
            mock.patch.object(
                sources, "MAIN", "refs/heads/no-such-branch-for-this-test"
            ),
            mock.patch.object(sources, "seedable_releases", return_value=["v1.9.0"]),
            self.assertRaisesRegex(
                AssertionError, "no-such-branch-for-this-test is missing"
            ),
        ):
            sources.source_revisions()


class SourceReaderTests(unittest.TestCase):
    def fields(self, source, name="M"):
        return sources._class_fields(None, source, name)

    def test_annotated_and_plain_field_assignments_both_count(self):
        source = (
            "from django.db import models\n"
            "class M(models.Model):\n"
            "    plain = models.CharField(max_length=1)\n"
            "    typed: models.CharField = models.CharField(max_length=1)\n"
            "    only_annotated: int\n"
            "    key = models.UUIDField(primary_key=True)\n"
        )
        self.assertEqual(
            self.fields(source), {"plain": False, "typed": False, "key": True}
        )

    def test_a_subclass_removing_an_annotated_field_drops_it(self):
        source = (
            "from django.db import models\n"
            "class Base(models.Model):\n"
            "    gone: models.CharField = models.CharField(max_length=1)\n"
            "    kept = models.CharField(max_length=1)\n"
            "class M(Base):\n"
            "    gone: None = None\n"
        )
        self.assertEqual(self.fields(source), {"kept": False})

    def test_an_unresolved_base_or_unmapped_model_fails(self):
        with self.assertRaisesRegex(AssertionError, "unresolved base Mystery of M"):
            self.fields("class M(Mystery):\n    a = 1\n")
        with self.assertRaisesRegex(
            AssertionError, "no reviewed source file for tracer.NoSuchModel"
        ):
            sources.field_names(None, "tracer", "NoSuchModel")

    def test_every_mapped_model_is_defined_in_its_file_here(self):
        for (app, name), paths in sources.MODEL_FILES.items():
            with self.subTest(model=app + "." + name):
                self.assertIsInstance(paths, tuple)
                self.assertTrue(paths)
                for path in paths:
                    self.assertTrue(path.startswith("futureagi/" + app + "/"), path)
                self.assertTrue(
                    any(
                        "class " + name + "("
                        in (ROOT / path).read_text(encoding="utf-8")
                        for path in paths
                        if (ROOT / path).is_file()
                    )
                )


class SourcePathTests(unittest.TestCase):
    """A model may live in another file at another release (MODEL_FILES paths)."""

    def field_names(self, files, revision):
        source = "class M(models.Model):\n    a = models.CharField(max_length=1)\n"
        with (
            mock.patch.dict(sources.MODEL_FILES, {("app", "M"): ("old.py", "new.py")}),
            mock.patch.object(
                sources,
                "_read",
                lambda rev, path: source if path in files.get(rev, ()) else None,
            ),
        ):
            return sources.field_names(revision, "app", "M")

    def test_each_revision_reads_the_first_listed_file_that_defines_the_model(self):
        files = {"v1": ("old.py",), "v2": ("new.py",), "v3": ("old.py", "new.py")}
        for revision in files:
            with self.subTest(revision=revision):
                self.assertEqual(self.field_names(files, revision), {"a", "id"})

    def test_a_model_in_none_of_its_files_fails_naming_every_file(self):
        with self.assertRaisesRegex(
            AssertionError, r"^model app\.M not in old\.py, new\.py at v4$"
        ):
            self.field_names({}, "v4")


TRACE_MODEL = "futureagi/tracer/models/trace.py"  # at every tag since the floor


class GitReadTests(unittest.TestCase):
    """_read: None only when the path is absent from that revision's tree."""

    def test_a_path_absent_from_a_revision_reads_as_none(self):
        floor = sources.upgrade_floor()
        self.assertIsNone(sources._read(floor, "futureagi/no/such/file.py"))
        self.assertIn("class Trace(", sources._read(floor, TRACE_MODEL))

    def test_an_unknown_revision_fails_instead_of_reading_as_missing(self):
        with self.assertRaisesRegex(
            AssertionError, "^unknown revision no-such-revision-for-this-test"
        ):
            # Any path: the revision fails first. One git does not track keeps
            # this test off the update CI's list of files its jobs read.
            sources._read("no-such-revision-for-this-test", "no/such/file.md")

    def test_a_failing_read_names_git_s_own_error(self):
        real = subprocess.run

        def failing_show(command, **kwargs):
            if command[3] == "show":
                return SimpleNamespace(
                    returncode=128, stdout="", stderr="fatal: could not fetch abc123\n"
                )
            return real(command, **kwargs)

        floor = sources.upgrade_floor()
        with (
            mock.patch.object(sources.subprocess, "run", failing_show),
            self.assertRaisesRegex(
                AssertionError,
                "^git could not read "
                + TRACE_MODEL
                + " at "
                + floor
                + ": fatal: could not fetch abc123$",
            ),
        ):
            sources._read(floor, TRACE_MODEL)


class MismatchTests(unittest.TestCase):
    def mismatches(self, found, shapes, releases=("v1", "v2"), older=()):
        # None for releases or older: the defaults, read from the tags.
        self.read = []

        def read(revision, app, name):
            self.read.append(revision)
            if found.get(revision) is None:
                raise AssertionError(f"model {app}.{name} not in m.py at {revision}")
            return frozenset(found[revision])

        with (
            mock.patch.object(sources, "field_names", read),
            warnings.catch_warnings(record=True) as caught,
        ):
            warnings.simplefilter("always")
            problems = sources.inventory_mismatches(
                {"M": shapes},
                {"M": ("app", "M")},
                None if releases is None else list(releases),
                older=None if older is None else list(older),
                name="M_INVENTORY",
            )
        self.warned = [str(w.message) for w in caught]
        return problems

    def test_every_revision_and_this_checkout_must_be_a_reviewed_shape(self):
        shapes = {"v1": ("id",), "v2": ("id", "a")}
        self.assertEqual(
            self.mismatches(
                {"v1": {"id"}, "v2": {"id", "a"}, None: {"id", "a"}}, shapes
            ),
            [],
        )
        self.assertEqual(
            self.mismatches(
                {"v1": {"id"}, "v2": {"id", "b"}, None: {"id", "a"}}, shapes
            ),
            ["v2 M: unreviewed ['b'], missing []"],
        )
        self.assertEqual(
            self.mismatches(
                {"v1": {"id"}, "v2": {"id", "a"}, None: {"id", "a", "c"}}, shapes
            ),
            ["dev M: unreviewed ['c'], missing []"],
        )

    def test_this_checkout_may_match_an_older_shape(self):
        # A main or hotfix checkout can still have a release's shape.
        shapes = {"v1": ("id",), "v2": ("id", "a")}
        self.assertEqual(
            self.mismatches({"v1": {"id"}, "v2": {"id", "a"}, None: {"id"}}, shapes), []
        )

    def test_a_shape_no_revision_has_is_stale(self):
        shapes = {"v0": ("id", "old"), "v1": ("id",), "v2": ("id", "a")}
        self.assertEqual(
            self.mismatches(
                {"v1": {"id"}, "v2": {"id", "a"}, None: {"id", "a"}}, shapes
            ),
            ["stale shape M_INVENTORY M v0: no supported release has it; delete it"],
        )

    def test_a_shape_only_an_older_supported_release_has_is_retired_not_stale(self):
        # A new tag never turns a pull request red.
        found = {"v1": {"id"}, "v2": {"id", "a"}, None: {"id", "a"}}
        found["v0"] = {"id", "old"}
        shapes = {"v0": ("id", "old"), "v1": ("id",), "v2": ("id", "a")}
        self.assertEqual(self.mismatches(found, shapes, older=["v0"]), [])
        self.assertEqual(
            self.warned,
            [
                (
                    "retired shape M_INVENTORY M v0: the newest supported release with "
                    "it is v0; remove it with this model's next shape change"
                )
            ],
        )

    def test_the_newest_older_release_with_the_shape_is_named(self):
        found = {"v1": {"id"}, "v2": {"id"}, None: {"id"}}
        found.update(v0={"id", "old"}, vm1={"id", "old"}, vm2={"id"})
        shapes = {"old": ("id", "old"), "v1": ("id",)}
        with mock.patch.object(
            sources, "field_names", lambda r, a, n: frozenset(found[r])
        ):
            self.assertEqual(
                sources.retired_shapes(
                    {"M": shapes},
                    {"M": ("app", "M")},
                    ["v1", "v2"],
                    older=["vm2", "v0", "vm1"],
                ),
                [("M", "old", "v0")],
            )

    def test_a_shape_only_a_release_below_the_floor_has_stays_stale(self):
        # Through the defaults: the window and the older supported releases
        # both come from the tags, and a tag below the floor is in neither.
        found = {tag: {"id"} for tag in ("v1.3.0", "v1.2.0", "v1.1.0", "v1.0.0")}
        found.update({sources.MAIN: {"id"}, None: {"id"}, "v0.9.0": {"id", "old"}})
        shapes = {"old": ("id", "old"), "v1": ("id",)}
        tags = "v0.9.0\nv1.0.0\nv1.1.0\nv1.2.0\nv1.3.0"
        main_exists = SimpleNamespace(
            run=lambda *args, **kwargs: SimpleNamespace(returncode=0)
        )
        with (
            mock.patch.object(sources, "upgrade_floor", return_value="v1.0.0"),
            mock.patch.object(sources, "_git", return_value=tags),
            mock.patch.object(sources, "subprocess", main_exists),
        ):
            problems = self.mismatches(found, shapes, releases=None, older=None)
        self.assertEqual(
            problems,
            ["stale shape M_INVENTORY M old: no supported release has it; delete it"],
        )
        self.assertIn("v1.0.0", self.read)
        self.assertNotIn("v0.9.0", self.read)

    def test_an_older_release_that_cannot_read_the_model_is_no_match(self):
        found = {"v1": {"id"}, "v2": {"id"}, None: {"id"}, "v0": None}
        shapes = {"old": ("id", "old"), "v1": ("id",)}
        self.assertEqual(
            self.mismatches(found, shapes, older=["v0"]),
            ["stale shape M_INVENTORY M old: no supported release has it; delete it"],
        )

    def test_a_git_failure_at_an_older_release_is_not_no_match(self):
        def read(revision, app, name):
            if revision == "v0":
                raise sources.GitReadError("git could not read m.py at v0: fatal")
            return frozenset({"id"})

        with (
            mock.patch.object(sources, "field_names", read),
            self.assertRaisesRegex(sources.GitReadError, "fatal"),
        ):
            sources.inventory_mismatches(
                {"M": {"old": ("id", "old"), "v1": ("id",)}},
                {"M": ("app", "M")},
                ["v1"],
                older=["v0"],
                name="M_INVENTORY",
            )

    def test_older_releases_are_only_read_for_an_unmatched_shape(self):
        # v0 is readable, so reading it would not fail on its own: the record
        # of reads is what shows it was never read.
        found = {"v1": {"id"}, "v2": {"id", "a"}, None: {"id", "a"}, "v0": {"id"}}
        shapes = {"v1": ("id",), "v2": ("id", "a")}
        self.assertEqual(self.mismatches(found, shapes, older=["v0"]), [])
        self.assertNotIn("v0", self.read)


if __name__ == "__main__":
    unittest.main()
