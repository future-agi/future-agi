"""The test impact map merge: every planned leg or none, and the importer table."""

import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "merge_impact_map", ROOT / "futureagi/.ci/merge_impact_map.py"
)
merger = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(merger)
SHA = "a" * 40
NOW = datetime.datetime(2026, 12, 8, tzinfo=datetime.UTC)
SHARDS = json.dumps(
    {"include": [{"suite": "main", "group": 1}, {"suite": "metrics", "group": 1}]}
)
X, Y = "futureagi/app/tests/test_x.py", "futureagi/app/tests/test_y.py"


def piece(tests, session=None, paths=()):
    """A recorder piece (collected_ids.py ImpactRecorder.write) from named paths."""
    index = list(paths)

    def numbers(found):
        for path in found:
            if path not in index:
                index.append(path)
        return sorted(index.index(path) for path in found)

    def entry(record):
        return {
            kind: numbers(record.get(kind, ())) for kind in ("ran", "read", "listed")
        } | {"opaque": record.get("opaque", False)}

    document = {
        "version": 1,
        "tests": {test: entry(record) for test, record in tests.items()},
        "session": entry(session or {}),
    }
    document["paths"] = index
    return document


class BuildTest(unittest.TestCase):
    def test_pieces_are_unioned_by_test_file_and_inverted(self):
        first = piece(
            {X: {"ran": ["futureagi/app/a.py"], "read": ["futureagi/app/d.json"]}},
            session={"ran": ["futureagi/app/boot.py"]},
        )
        # The same test file split across two shards.
        second = piece(
            {
                X: {"ran": ["futureagi/app/b.py"], "opaque": True},
                Y: {"ran": ["futureagi/app/a.py"], "listed": ["futureagi/app/f"]},
            }
        )
        document = merger.build(
            [first, second], {"futureagi/app/a.py": ["z"]}, SHA, NOW
        )
        self.assertEqual(document["tests"], [X, Y])
        self.assertEqual(document["opaque"], [0])
        self.assertEqual(
            document["ran"], {"futureagi/app/a.py": [0, 1], "futureagi/app/b.py": [0]}
        )
        self.assertEqual(document["read"], {"futureagi/app/d.json": [0]})
        self.assertEqual(document["listed"], {"futureagi/app/f": [1]})
        self.assertEqual(
            document["session"],
            {"ran": ["futureagi/app/boot.py"], "read": [], "listed": []},
        )
        self.assertEqual(document["importers"], {"futureagi/app/a.py": ["z"]})
        self.assertEqual(
            (document["sha"], document["built_at"]), (SHA, NOW.isoformat())
        )

    def test_a_malformed_piece_or_sha_is_refused(self):
        bad = piece({X: {"ran": ["a.py"]}})
        bad["tests"][X]["ran"] = [5]
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "impact.json"
            path.write_text(json.dumps(bad))
            with self.assertRaises(merger.PieceError):
                merger.load_piece(path)
            path.write_text(json.dumps(piece({}) | {"version": 2}))
            with self.assertRaises(merger.PieceError):
                merger.load_piece(path)
        with self.assertRaises(merger.PieceError):
            merger.build([piece({})], {}, "main", NOW)


class ImporterTableTest(unittest.TestCase):
    FILES = {
        "futureagi/app/__init__.py": "from .logic import f\n",
        "futureagi/app/logic.py": "def f():\n    return 1\n",
        "futureagi/app/models/__init__.py": "",
        "futureagi/app/models/trace.py": "X = 1\n",
        "futureagi/app/views.py": "from . import logic\nfrom .models import trace\n",
        "futureagi/other/api.py": (
            "import app.models.trace\n\n\ndef late():\n    from app import views\n"
        ),
        "futureagi/other/uses_package.py": "from app import f\n",
        "futureagi/broken.py": "def (:\n",
    }

    def test_absolute_relative_lazy_and_re_exported_imports(self):
        table = merger.importer_table(
            set(self.FILES), lambda path: self.FILES[path].encode()
        )
        self.assertEqual(
            table["futureagi/app/logic.py"],
            # Directly, and through app/__init__.py, which imports it: both
            # other/ files import the app package.
            [
                "futureagi/app/__init__.py",
                "futureagi/app/views.py",
                "futureagi/other/api.py",
                "futureagi/other/uses_package.py",
            ],
        )
        self.assertEqual(
            table["futureagi/app/models/trace.py"],
            ["futureagi/app/views.py", "futureagi/other/api.py"],
        )
        self.assertEqual(table["futureagi/app/views.py"], ["futureagi/other/api.py"])


@unittest.skipUnless(shutil.which("git"), "needs git")
class MainTest(unittest.TestCase):
    def setUp(self):
        self.temp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.temp / "repo"
        (self.root / "futureagi/app").mkdir(parents=True)
        (self.root / "futureagi/app/a.py").write_text("from app import b\n")
        (self.root / "futureagi/app/b.py").write_text("")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        self.pieces = self.temp / "pieces"
        self.out = self.temp / "map/impact-map.json"
        self.enterContext(patch.dict(os.environ, {"SHARDS": SHARDS, "GITHUB_SHA": SHA}))

    def deliver(self, *legs):
        for leg in legs:
            (self.pieces / leg).mkdir(parents=True)
            (self.pieces / leg / "impact.json").write_text(
                json.dumps(piece({X: {"ran": ["futureagi/app/b.py"]}}))
            )

    def merge(self):
        with contextlib.redirect_stdout(io.StringIO()):
            merger.main([str(self.pieces), str(self.root), str(self.out)])

    def test_every_planned_leg_gives_a_map(self):
        self.deliver("impact-data-main-1", "impact-data-metrics-1")
        self.merge()
        document = json.loads(self.out.read_text())
        self.assertEqual(document["ran"], {"futureagi/app/b.py": [0]})
        self.assertEqual(
            document["importers"], {"futureagi/app/b.py": ["futureagi/app/a.py"]}
        )

    def test_a_missing_or_extra_leg_gives_no_map(self):
        for legs in (
            ("impact-data-main-1",),
            ("impact-data-main-1", "impact-data-metrics-1", "impact-data-main-2"),
            (),
        ):
            with self.subTest(legs):
                shutil.rmtree(self.pieces, ignore_errors=True)
                self.deliver(*legs)
                with self.assertRaises(merger.PieceError):
                    self.merge()
                self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
