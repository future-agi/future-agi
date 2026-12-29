#!/usr/bin/env python3
"""Check that every setup-buildx driver image comes from the pinned pull.

    python3 -I .github/scripts/check_buildx_driver_image.py

A docker/setup-buildx-action step that sets `image=` in its driver-opts must
name the local tag (LOCAL_TAG), and the step just before it, in the same job,
must run ./.github/actions/pull-pinned-buildkit, which pulls the pinned
BuildKit image from mirror.gcr.io or Docker Hub and sets that tag. Rules, for
every workflow under .github/workflows and every action under .github/actions:

  1. A setup-buildx step that sets image= sets it to LOCAL_TAG.
  2. The step just before it uses the pull action.
  3. Every step that uses the pull action has only `name:` and `uses:`, so it
     runs with the action's defaults, and never conditionally.
  4. The pull action's defaults are DIGEST and LOCAL_TAG.
  5. What cannot be read is a failure: driver-opts with an expression in it,
     in folded (>) style, or in any shape but a `|` block or a one-line value
     (an anchor, alias or tag, or a plain value that runs onto more lines), a
     flow-style `with:` or step, a setup-buildx reference outside a step's
     `uses:`, or a `- *name` step that no earlier `- &name` step anchors.

A `- *name` step is the step anchored `- &name`, so rule 2 applies where the
alias stands too; the anchored step itself is checked, and counted, once.
The driver-opts key is matched in any case, as action inputs are.

Setup-buildx steps that set no image (the runner's default BuildKit, or a
remote endpoint) are not checked. Stdlib only, and line-based: it reads the
block style the workflows here are written in, and reports anything else as
unreadable rather than passing it.

Exit 0: every step passes. 1: a step fails a rule (each is listed).
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PULL_ACTION = "./.github/actions/pull-pinned-buildkit"
ACTION_FILE = ROOT / ".github/actions/pull-pinned-buildkit/action.yml"
DIGEST = "sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c"
LOCAL_TAG = "localhost/fagi-buildkit:v0.35.1"
BUILDX = "docker/setup-buildx-action@"  # compared lower-cased
PULL_STEP_KEYS = {"name", "uses"}
LITERAL_BLOCKS = {"|", "|-", "|+"}

# `key: |`, `- run: >-`, `- |`: a block scalar starts, and its lines are text.
BLOCK_START = re.compile(r"^(?P<lead>\s*(?:-\s+)*)(?P<key>[^\s#][^#]*?:\s+)?[|>][-+1-9]*\s*(?:#.*)?$")
KEY = re.compile(r"""^(?P<key>[A-Za-z0-9_-]+|"[^"]*"|'[^']*')\s*:(?:\s+(?P<value>.*))?$""")
# `steps:` or `steps: &name`: the list an anchor names is checked where it is
# written; a job that reuses it with `steps: *name` runs the same checked steps.
STEPS = re.compile(r"^\s*(?:-\s+)?steps\s*:\s*(?:&[\w-]+\s*)?(?:#.*)?$")
BUILDX_ANYWHERE = re.compile(r"(?<![\w./-])docker/setup-buildx-action@", re.IGNORECASE)


def indent(line):
    return len(line) - len(line.lstrip(" "))


def is_comment(line):
    return line.lstrip().startswith("#")


def scalar(value):
    """A plain or quoted one-line scalar, without its trailing comment."""
    value = (value or "").strip()
    if value[:1] in {'"', "'"}:
        end = value.find(value[0], 1)
        return value[1:end] if end > 0 else value
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def block_lines(lines):
    """Indexes of lines inside block scalars (run scripts, driver-opts: |, ...)."""
    inside, i = set(), 0
    while i < len(lines):
        match = BLOCK_START.match(lines[i])
        if not match or is_comment(lines[i]) or not (match["key"] or "-" in match["lead"]):
            i += 1
            continue
        column = len(match["lead"])
        j = i + 1
        while j < len(lines) and (not lines[j].strip() or indent(lines[j]) > column):
            inside.add(j)
            j += 1
        i = j
    return inside


class Step:
    def __init__(self, start, end, column):
        self.start, self.end, self.column = start, end, column  # lines [start, end)
        self.keys = {}  # key -> (line index, raw value)
        self.anchor = self.alias = None  # `- &name` / `- *name`
        self.image = False  # a setup-buildx step that sets image=


def step_lists(lines, text_lines):
    """Each `steps:` list, as its steps in order."""
    out = []
    for i, line in enumerate(lines):
        if i in text_lines or is_comment(line) or not STEPS.match(line):
            continue
        steps, dash, j = [], None, i + 1
        while j < len(lines):
            current = lines[j]
            if j in text_lines or not current.strip() or is_comment(current):
                j += 1
                continue
            if dash is None:
                if not current.lstrip().startswith("-") or indent(current) < indent(line):
                    break
                dash = indent(current)
            if indent(current) < dash or (indent(current) == dash and not current.lstrip().startswith("-")):
                break
            if indent(current) == dash:
                body = current[dash + 1:]
                steps.append(Step(j, None, dash + 1 + indent(body)))
            j += 1
        for k, step in enumerate(steps):
            step.end = steps[k + 1].start if k + 1 < len(steps) else j
            read_keys(lines, text_lines, step)
        if steps:
            out.append(steps)
    return out


def read_keys(lines, text_lines, step):
    for j in range(step.start, step.end):
        line = lines[j]
        if j in text_lines or not line.strip() or is_comment(line):
            continue
        text = line[step.column:] if j == step.start else line
        if j != step.start and indent(line) != step.column:
            continue
        node = None
        if j == step.start and text.strip()[:1] in {"&", "*"}:
            node = re.fullmatch(r"([&*])(\S+)", scalar(text))
        if node:  # `- &name` anchors the step; `- *name` is the step so anchored
            if node[1] == "&":
                step.anchor = node[2]
            else:
                step.alias = node[2]
            continue
        match = KEY.match(text.strip())
        key = scalar(match["key"]) if match else None
        step.keys[key] = (j, match["value"] if match else text.strip())


def driver_opts(lines, text_lines, step):
    """(line index, [entries]) of the step's driver-opts, None when it sets none,
    or a str saying why it cannot be read."""
    if "with" not in step.keys:
        return None
    at, value = step.keys["with"]
    if scalar(value):
        return f"line {at + 1}: `with:` is not a block mapping"
    child = None
    for j in range(at + 1, step.end):
        line = lines[j]
        if j in text_lines or not line.strip() or is_comment(line):
            continue
        if indent(line) <= step.column:
            break
        child = indent(line) if child is None else child
        if indent(line) != child:
            continue
        match = KEY.match(line.strip())
        if not match or scalar(match["key"]).lower() != "driver-opts":
            continue
        value = match["value"] or ""
        if value.startswith(">"):
            return f"line {j + 1}: driver-opts is a folded scalar, which joins its lines"
        unreadable = f"line {j + 1}: the driver-opts shape could not be read; it must be a `|` block or a one-line value"
        if value[:1] in {"&", "*", "!"}:  # anchor, alias or tag
            return unreadable
        if BLOCK_START.match(line):
            if scalar(value) not in LITERAL_BLOCKS:
                return unreadable
            entries, k = [], j + 1
            while k < step.end and k in text_lines:  # this block only, not the next key's
                entries.append(lines[k].strip())
                k += 1
        else:
            for k in range(j + 1, step.end):  # a deeper line continues the value
                if not lines[k].strip() or is_comment(lines[k]):
                    continue
                if indent(lines[k]) > child:
                    return unreadable
                break
            entries = [scalar(value)]
        entries = [entry for entry in entries if entry]
        if any("${{" in entry for entry in entries):
            return f"line {j + 1}: driver-opts has an expression; its image cannot be checked"
        return j, entries
    return None


def uses_of(step, anchors):
    """The step's `uses:`, read through a `- *name` step to the step it names."""
    step = anchors.get(step.alias, step) if step.alias else step
    return scalar(step.keys["uses"][1]) if "uses" in step.keys else ""


def check_text(text, name):
    """(problems, setup-buildx steps, of them those that set image=)."""
    lines = text.split("\n")
    text_lines = block_lines(lines)
    problems, buildx, images, anchors = [], 0, 0, {}
    for steps in step_lists(lines, text_lines):
        for k, step in enumerate(steps):
            if step.anchor:
                anchors[step.anchor] = step
            before_uses = uses_of(steps[k - 1], anchors) if k else ""
            if step.alias:
                target = anchors.get(step.alias)
                if target is None:
                    problems.append(f"{name}:{step.start + 1}: *{step.alias} names no step anchored before it; the step cannot be read")
                elif target.image and before_uses != PULL_ACTION:
                    problems.append(f"{name}:{step.start + 1}: the step before this setup-buildx step must use {PULL_ACTION}")
                continue
            uses = uses_of(step, anchors)
            if None in step.keys and not step.keys.keys() - {None}:
                at, raw = step.keys[None]
                if BUILDX_ANYWHERE.search(raw):
                    problems.append(f"{name}:{at + 1}: a setup-buildx step that is not in block style")
            if uses == PULL_ACTION and set(step.keys) - PULL_STEP_KEYS:
                extra = ", ".join(sorted(str(key) for key in set(step.keys) - PULL_STEP_KEYS))
                problems.append(f"{name}:{step.start + 1}: the pull step has {extra}; it takes only name and uses")
            if not uses.lower().startswith(BUILDX):
                continue
            buildx += 1
            opts = driver_opts(lines, text_lines, step)
            if isinstance(opts, str):
                problems.append(f"{name}:{step.start + 1}: {opts}")
                continue
            if opts is None:
                continue
            at, entries = opts
            set_image = [entry for entry in entries if "image=" in entry]
            if not set_image:
                continue
            images += 1
            step.image = True
            for entry in set_image:
                if entry != f"image={LOCAL_TAG}":
                    problems.append(f"{name}:{at + 1}: driver-opts sets {entry}; use image={LOCAL_TAG}")
            if before_uses != PULL_ACTION:
                problems.append(f"{name}:{step.start + 1}: the step before this setup-buildx step must use {PULL_ACTION}")
    raw = sum(1 for line in lines if not is_comment(line) and BUILDX_ANYWHERE.search(line))
    if raw != buildx:
        problems.append(f"{name}: {raw} setup-buildx references but {buildx} setup-buildx steps read")
    return problems, buildx, images


def default_of(text, name):
    match = re.search(rf"(?m)^  {re.escape(name)}:\n(?:    .*\n)*?    default: *(.+)$", text)
    return scalar(match[1]) if match else None


def check_action(text):
    problems = []
    for name, want in (("digest", DIGEST), ("local-tag", LOCAL_TAG)):
        got = default_of(text, name)
        if got != want:
            problems.append(f"{ACTION_FILE.relative_to(ROOT)}: input {name} defaults to {got}; expected {want}")
    return problems


def main(root=ROOT):
    github = root / ".github"
    files = sorted(github.glob("workflows/*.y*ml")) + sorted(github.glob("actions/**/action.y*ml"))
    problems, buildx, images = [], 0, 0
    for path in files:
        found, steps, image_steps = check_text(path.read_text(encoding="utf-8"), str(path.relative_to(root)))
        problems += found
        buildx += steps
        images += image_steps
    action = root / ACTION_FILE.relative_to(ROOT)
    if action.exists():
        problems += check_action(action.read_text(encoding="utf-8"))
    else:
        problems.append(f"{action.relative_to(root)} is missing")
    for problem in problems:
        print(problem)
    print(f"{len(files)} files, {buildx} setup-buildx steps, {images} set image=, {len(problems)} problems.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
