#!/usr/bin/env python3
"""Fail when a release doc links to a file that is not in the product tree.

Checks every Markdown file under docs/release/ (or the files given on the
command line): inline links and images, ``[text](target)``, and reference
definitions, ``[label]: target``. A relative target must name a file or
directory that exists, resolved from the doc's own directory (a leading ``/``
is taken from the repository root). Web, mail and other ``scheme:`` links and
in-page ``#anchor`` links are skipped; a ``#fragment`` or ``?query`` is
stripped before the check. Links inside fenced code blocks and code spans are
not links and are skipped. A link whose text wraps onto the next line of the
same paragraph is still read as one link.

Also reported: a target outside the repository, a target in the ``proof/``
evidence archive (it is not shipped with the product), and a ``[text][label]``
use whose label has no definition.

Usage, from anywhere:
    python3 -I scripts/check_release_doc_links.py [--root DIR] [FILE ...]

Exit 0 when every link resolves, 1 when any does not (each one is printed as
``path:line: reason: target``), 2 on bad arguments.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
RELEASE_DOCS = Path("docs") / "release"
# Top-level directories that hold rehearsal evidence, not product files.
EVIDENCE_DIRS = ("proof",)

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CODE_SPAN = re.compile(r"(`+)(?:.+?)\1")
_REFERENCE_DEFINITION = re.compile(
    r"^ {0,3}\[(?P<label>[^\]]+)\]:[ \t]*(?:<(?P<angled>[^>]*)>|(?P<bare>\S+))"
)
# [text](target) and ![alt](target); text may hold one level of brackets.
_INLINE = re.compile(
    r"!?\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*(?:<(?P<angled>[^>]*)>|(?P<bare>[^\s)]+))"
)
# [text][label] and the collapsed form [label][].
_REFERENCE_USE = re.compile(
    r"\[(?P<text>(?:[^\[\]]|\[[^\[\]]*\])*)\]\[(?P<label>[^\]]*)\]"
)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass(frozen=True)
class Problem:
    doc: Path
    line: int
    reason: str
    target: str

    def render(self, root: Path) -> str:
        try:
            shown = self.doc.resolve().relative_to(root.resolve())
        except ValueError:
            shown = self.doc
        return f"{shown}:{self.line}: {self.reason}: {self.target}"


def _label_key(label: str) -> str:
    return " ".join(label.split()).casefold()


def _prose_lines(text: str):
    """Yield (line number, line) outside fenced code, with code spans blanked."""
    fence = None
    for number, line in enumerate(text.splitlines(), start=1):
        match = _FENCE.match(line)
        if fence is None:
            if match:
                fence = match.group(1)
                continue
            yield number, _CODE_SPAN.sub(lambda m: " " * len(m.group(0)), line)
        elif (
            match
            and match.group(1)[0] == fence[0]
            and len(match.group(1)) >= len(fence)
        ):
            fence = None


def _blocks(text: str):
    """Yield (line, kind, payload) for prose outside fenced code.

    kind "definition" carries a reference-definition match. kind "block"
    carries (first line number, joined text) for a run of non-blank lines,
    so a link whose text wraps onto the next line is still one match.
    """
    run: list[tuple[int, str]] = []

    def flush():
        if run:
            yield run[0][0], "block", "\n".join(line for _, line in run)
            run.clear()

    for number, line in _prose_lines(text):
        definition = _REFERENCE_DEFINITION.match(line)
        if definition or not line.strip():
            yield from flush()
            if definition:
                yield number, "definition", definition
            continue
        run.append((number, line))
    yield from flush()


def links(text: str):
    """Return (definitions, link targets, reference uses) found in ``text``.

    definitions: {label key: (line, target)}; targets: [(line, target)];
    uses: [(line, label as written)]. A wrapped link is reported on the line
    that holds its target (inline) or its label (reference use).
    """
    definitions: dict[str, tuple[int, str]] = {}
    targets: list[tuple[int, str]] = []
    uses: list[tuple[int, str]] = []
    for number, kind, payload in _blocks(text):
        if kind == "definition":
            target = payload.group("angled")
            if target is None:
                target = payload.group("bare")
            definitions.setdefault(_label_key(payload.group("label")), (number, target))
            targets.append((number, target))
            continue

        def line_of(offset, block=payload, first=number):
            return first + block.count("\n", 0, offset)

        for match in _INLINE.finditer(payload):
            group = "bare" if match.group("angled") is None else "angled"
            targets.append((line_of(match.start(group)), match.group(group)))
        for match in _REFERENCE_USE.finditer(payload):
            group = "label" if match.group("label") else "text"
            uses.append((line_of(match.start(group)), match.group(group)))
    return definitions, targets, uses


def _is_skipped(target: str) -> bool:
    return not target or target.startswith("#") or bool(_SCHEME.match(target))


def check_file(doc: Path, root: Path) -> list[Problem]:
    root = root.resolve()
    definitions, targets, uses = links(doc.read_text(encoding="utf-8"))
    problems: list[Problem] = []
    for line, target in targets:
        if _is_skipped(target):
            continue
        path_part = unquote(re.split(r"[#?]", target, maxsplit=1)[0])
        if not path_part:
            continue
        if path_part.startswith("/"):
            resolved = (root / path_part.lstrip("/")).resolve()
        else:
            resolved = (doc.resolve().parent / path_part).resolve()
        try:
            inside = resolved.relative_to(root)
        except ValueError:
            problems.append(Problem(doc, line, "link leaves the repository", target))
            continue
        if inside.parts and inside.parts[0] in EVIDENCE_DIRS:
            problems.append(
                Problem(doc, line, "link into the evidence archive", target)
            )
        elif not resolved.exists():
            problems.append(Problem(doc, line, "missing link target", target))
    for line, label in uses:
        if _label_key(label) not in definitions:
            problems.append(
                Problem(doc, line, "undefined link reference", f"[{label}]")
            )
    return sorted(problems, key=lambda p: (str(p.doc), p.line, p.target))


def default_docs(root: Path) -> list[Path]:
    return sorted((root / RELEASE_DOCS).rglob("*.md"))


def main(argv: list[str] | None = None, out=None) -> int:
    out = sys.stdout if out is None else out
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="repository root (default: this checkout)",
    )
    parser.add_argument(
        "docs",
        nargs="*",
        type=Path,
        help="Markdown files (default: docs/release/**/*.md)",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    docs = args.docs or default_docs(root)
    if not docs:
        print(f"no Markdown files under {root / RELEASE_DOCS}", file=out)
        return 1
    problems: list[Problem] = []
    for doc in docs:
        if not doc.is_file():
            parser.error(f"not a file: {doc}")
        problems.extend(check_file(doc, root))
    for problem in problems:
        print(problem.render(root), file=out)
    if problems:
        print(f"{len(problems)} broken link(s) in {len(docs)} file(s)", file=out)
        return 1
    print(
        f"release doc links: {len(docs)} file(s), every relative link resolves",
        file=out,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
