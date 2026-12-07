#!/usr/bin/env python3
"""Fail when the public E2E build cache could take a secret as an input.

    python3 -I .github/scripts/check_public_cache_inputs.py [REPO_ROOT]

The ghcr package e2e-cache is public, and a public package cannot be made
private again. Everything the build step in e2e-cache.yml reads can end up in
those layers, so this runs before any image is built or pushed. It fails when:

  1. A docker/build-push-action step sets secrets:, secret-files: or
     secret-envs:, or reads ${{ secrets.* }} or github.token.
  2. A matrix `args` entry names a build arg that looks like a secret.
  3. A Dockerfile the matrix builds (its `file:` values) has an ARG or ENV
     named like a secret, or a RUN --mount of type secret or ssh.

What it cannot read is a failure too: a matrix entry that is not a
flow `- {...}` mapping (one line or wrapped), no build step, or a missing Dockerfile. Stdlib only, and
line-based like the other checkers here.

Exit 0: the inputs are clean. 1: a rule fails (each is listed).
"""

import re
import shlex
import sys
from pathlib import Path

WORKFLOW = ".github/workflows/e2e-cache.yml"
SECRET_NAME = re.compile(
    r"KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|DSN|PRIVATE|AUTH", re.IGNORECASE
)
BUILD_ACTION = re.compile(r"^\s*-?\s*uses:\s*docker/build-push-action@")
SECRET_INPUT = re.compile(r"^\s*(secrets|secret-files|secret-envs)\s*:", re.IGNORECASE)
SECRET_REF = re.compile(r"\$\{\{[^}]*\b(secrets\.|github\.token)", re.IGNORECASE)
SECRET_MOUNT = re.compile(r"--mount=[^\s]*type=(secret|ssh)\b", re.IGNORECASE)


def _code_lines(text):
    """Yield (line number, line) with comment-only lines dropped."""
    for number, line in enumerate(text.splitlines(), 1):
        if not line.lstrip().startswith("#"):
            yield number, line


def _indent(line):
    return len(line) - len(line.lstrip())


def matrix_entries(text, problems):
    """Return the matrix include entries as dicts of key to value string."""
    lines = list(_code_lines(text))
    start = next((i for i, (_, l) in enumerate(lines) if l.strip() == "include:"), None)
    if start is None:
        problems.append(f"{WORKFLOW}: no matrix `include:` found")
        return []
    base = _indent(lines[start][1])
    entries = []
    # Entries are flow mappings; prettier may wrap one over several lines.
    body, first = "", 0
    for number, line in lines[start + 1 :]:
        if not body and line.strip() and _indent(line) <= base:
            break
        if not line.strip():
            continue
        if not body:
            first = number
        body += " " + line.strip()
        if body.count("{") != body.count("}"):
            continue
        match = re.fullmatch(r"\s*-\s*\{(.*)\}\s*", body)
        if match:
            entry = dict(
                (k, v.strip()) for k, v in re.findall(r"(\w+):\s*([^,]*)(?:,|$)", match.group(1))
            )
            entry["_line"] = first
            entries.append(entry)
        else:
            problems.append(f"{WORKFLOW}:{first}: matrix entry is not a flow mapping `- {{...}}`")
        body = ""
    if body:
        problems.append(f"{WORKFLOW}:{first}: matrix entry has unbalanced braces")
    if not entries and not problems:
        problems.append(f"{WORKFLOW}: matrix `include:` has no entries")
    return entries


def _step_block(lines, i):
    """The lines of the step that holds lines[i], from its `- ` to its end."""
    start = i
    while not (lines[start][1].lstrip().startswith("- ") and _indent(lines[start][1]) <= _indent(lines[i][1])):
        start -= 1
    step_indent = _indent(lines[start][1])
    end = i + 1
    while end < len(lines) and not (lines[end][1].strip() and _indent(lines[end][1]) <= step_indent):
        end += 1
    return lines[start:end]


def check_build_steps(text, problems):
    lines = list(_code_lines(text))
    found = False
    for i, (_, line) in enumerate(lines):
        if not BUILD_ACTION.match(line):
            continue
        found = True
        for number, l in _step_block(lines, i):
            if SECRET_INPUT.match(l):
                problems.append(f"{WORKFLOW}:{number}: build step sets `{l.strip().split(':')[0]}`")
            if SECRET_REF.search(l):
                problems.append(f"{WORKFLOW}:{number}: build step reads a secret or the token: {l.strip()}")
    if not found:
        problems.append(f"{WORKFLOW}: no docker/build-push-action step found")


def check_matrix_args(entries, problems):
    for entry in entries:
        for arg in entry.get("args", "").split():
            name = arg.split("=", 1)[0]
            if SECRET_NAME.search(name):
                problems.append(
                    f"{WORKFLOW}:{entry['_line']}: matrix build arg `{name}` looks like a secret"
                )


def _instructions(text):
    """Yield (line number, instruction text) with continuations joined."""
    pending, first = "", 0
    for number, line in enumerate(text.splitlines(), 1):
        if not pending and line.lstrip().startswith("#"):
            continue
        if not pending:
            first = number
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            continue
        pending += stripped
        if pending.strip():
            yield first, pending.strip()
        pending = ""
    if pending.strip():
        yield first, pending.strip()


def _declared_names(keyword, rest):
    try:
        tokens = shlex.split(rest)
    except ValueError:
        tokens = rest.split()
    if not tokens:
        return []
    if keyword == "ENV" and "=" not in tokens[0]:
        return [tokens[0]]  # legacy `ENV name value`
    return [t.split("=", 1)[0] for t in tokens]


def check_dockerfile(path, label, problems):
    for number, text in _instructions(path.read_text()):
        word, _, rest = text.partition(" ")
        keyword = word.upper()
        if keyword in ("ARG", "ENV"):
            for name in _declared_names(keyword, rest):
                if SECRET_NAME.search(name):
                    problems.append(f"{label}:{number}: {keyword} `{name}` looks like a secret")
        if SECRET_MOUNT.search(text):
            problems.append(f"{label}:{number}: RUN --mount of type secret or ssh")


def run(root):
    problems = []
    workflow = root / WORKFLOW
    if not workflow.is_file():
        return [f"{WORKFLOW}: not found under {root}"]
    text = workflow.read_text()
    check_build_steps(text, problems)
    entries = matrix_entries(text, problems)
    check_matrix_args(entries, problems)
    for entry in entries:
        file = entry.get("file")
        if not file:
            problems.append(f"{WORKFLOW}:{entry['_line']}: matrix entry has no `file:`")
            continue
        path = root / file
        if not path.is_file():
            problems.append(f"{WORKFLOW}:{entry['_line']}: Dockerfile {file} not found")
            continue
        check_dockerfile(path, file, problems)
    return problems


def main(argv):
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[2]
    problems = run(root)
    for problem in problems:
        print(f"FAIL {problem}")
    if problems:
        print("The e2e-cache package is public; remove the secret input (or keep it out of the cache build).")
        return 1
    print("OK: e2e-cache build inputs hold no secrets")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
