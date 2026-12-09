"""Tests for scripts/check_release_doc_links.py.

Run from the repo root: python3 -I scripts/test_check_release_doc_links.py
(pytest collects it too). The first test is the gate on the real release docs;
the others build throwaway docs in a temporary repository root.
"""

import importlib.util
import io
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_release_doc_links.py"

spec = importlib.util.spec_from_file_location("check_release_doc_links", SCRIPT)
checker = importlib.util.module_from_spec(spec)
sys.modules["check_release_doc_links"] = checker
spec.loader.exec_module(checker)


def run(argv):
    out = io.StringIO()
    code = checker.main(argv, out=out)
    return code, out.getvalue()


class ReleaseDocsTests(unittest.TestCase):
    def test_every_relative_link_in_the_release_docs_resolves(self):
        code, output = run([])
        self.assertEqual(code, 0, output)
        self.assertIn("every relative link resolves", output)


class TempDocTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.docs = self.root / "docs" / "release"
        (self.docs / "sql").mkdir(parents=True)
        (self.docs / "sql" / "present.sql").write_text("SELECT 1;\n")
        (self.root / "tool.py").write_text("")

    def write(self, body, name="DOC.md"):
        path = self.docs / name
        path.write_text(textwrap.dedent(body))
        return path

    def check(self, *docs):
        return run(["--root", str(self.root), *map(str, docs)])

    def test_a_missing_relative_link_fails_and_names_each_one(self):
        doc = self.write(
            """\
            # Doc

            Inline [gone](missing/result.log) and [kept](sql/present.sql).
            Reference [gone too][evidence] and [kept too][remedy].

            [evidence]: ../../proof-elsewhere/run.log
            [remedy]: sql/present.sql
            """
        )
        code, output = self.check(doc)
        self.assertEqual(code, 1, output)
        self.assertIn("DOC.md:3: missing link target: missing/result.log", output)
        self.assertIn(
            "DOC.md:6: missing link target: ../../proof-elsewhere/run.log", output
        )
        self.assertNotIn("present.sql", output)
        self.assertIn("2 broken link(s) in 1 file(s)", output)

    def test_the_default_run_reads_every_doc_under_docs_release(self):
        self.write("[ok](sql/present.sql)\n", name="A.md")
        self.write("[bad](sql/absent.sql)\n", name="B.md")
        code, output = run(["--root", str(self.root)])
        self.assertEqual(code, 1, output)
        self.assertIn(
            "docs/release/B.md:1: missing link target: sql/absent.sql", output
        )
        self.assertNotIn("A.md", output)

    def test_a_link_wrapped_onto_the_next_line_is_still_checked(self):
        doc = self.write(
            """\
            # Doc

            A wrapped [inline link to a
            gone file](missing/wrapped.log) and a wrapped [reference
            use][no-such-label], then a kept [wrapped
            link](sql/present.sql).

            A blank line ends a paragraph, so this [split

            text](missing/not-a-link.log) is not a link.
            """
        )
        code, output = self.check(doc)
        self.assertEqual(code, 1, output)
        self.assertIn("DOC.md:4: missing link target: missing/wrapped.log", output)
        self.assertIn("DOC.md:5: undefined link reference: [no-such-label]", output)
        self.assertNotIn("present.sql", output)
        self.assertNotIn("not-a-link.log", output)
        self.assertIn("2 broken link(s) in 1 file(s)", output)

    def test_web_mail_and_anchor_links_are_skipped_and_fragments_stripped(self):
        doc = self.write(
            """\
            [web](https://example.com/x.md) [plain](http://example.com) [mail](mailto:ops@example.com)
            [here](#findings) [there](sql/present.sql#L3) [query](sql/present.sql?plain=1)
            [rooted](/tool.py) [dir](sql/) [angled](<sql/present.sql>)

            [ref-web]: https://example.com/missing.log
            """
        )
        code, output = self.check(doc)
        self.assertEqual(code, 0, output)

    def test_links_in_code_are_not_links(self):
        doc = self.write(
            """\
            Run `[x](not/a/link.md)` as written.

            ```md
            [y](also/not/a/link.md)
            [z]: not/a/definition.log
            ```
            """
        )
        code, output = self.check(doc)
        self.assertEqual(code, 0, output)

    def test_an_evidence_archive_link_fails_even_when_the_file_exists(self):
        evidence = self.root / "proof" / "run"
        evidence.mkdir(parents=True)
        (evidence / "recheck.log").write_text("ok\n")
        doc = self.write(
            "[Recheck][recheck]\n\n[recheck]: ../../proof/run/recheck.log\n"
        )
        code, output = self.check(doc)
        self.assertEqual(code, 1, output)
        self.assertIn(
            "DOC.md:3: link into the evidence archive: ../../proof/run/recheck.log",
            output,
        )

    def test_a_link_outside_the_repository_fails(self):
        doc = self.write("[up](../../../outside.md)\n")
        code, output = self.check(doc)
        self.assertEqual(code, 1, output)
        self.assertIn("link leaves the repository: ../../../outside.md", output)

    def test_an_undefined_reference_label_fails(self):
        doc = self.write(
            "See [the log][no-such-label] and [ok][Remedy].\n\n[remedy]: sql/present.sql\n"
        )
        code, output = self.check(doc)
        self.assertEqual(code, 1, output)
        self.assertIn("DOC.md:1: undefined link reference: [no-such-label]", output)
        self.assertNotIn("[Remedy]", output)


if __name__ == "__main__":
    unittest.main()
