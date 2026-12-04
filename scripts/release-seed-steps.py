#!/usr/bin/env python3
"""Point the deployment repo's seed release steps at one release.

    python3 scripts/release-seed-steps.py STEPS_JSON VERSION BACKEND_DIGEST

The bump-deployment job in .github/workflows/release-images.yml runs this on
future-agi/deployment's deploy/release-steps.json, in the same commit as the
image bump. It removes every entry whose id starts with seed-system-evals- or
seed-ready-environments-, keeps every other entry unchanged and in order, and
appends one automatic step per seed for this release, system evals first.

Each step is bound to BACKEND_DIGEST, the EE backend digest the same commit
pins. The backend renders as repository@sha256:... with no tag, so a
backend_tag selector would never match it, and the deploy fails on an
unmatched selector. Step ids allow only [a-z0-9-], so the dots in VERSION
become dashes: v1.64.0 gives seed-system-evals-v1-64-0.

The file is rewritten with a 2-space indent and a trailing newline. A missing
or malformed file, or a bad version or digest, fails before anything is written.
"""

import json
import re
import sys
from pathlib import Path

SEEDS = ("seed_system_evals", "seed_ready_environments")
PREFIXES = tuple(command.replace("_", "-") + "-" for command in SEEDS)
VERSION = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-(beta|rc)\.(0|[1-9][0-9]*))?")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
# deployment's scripts/deploy/release_steps.py STEP_ID.
STEP_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def reject_duplicate_keys(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key in release steps")
    return dict(pairs)


def seed_steps(version, digest):
    if not VERSION.fullmatch(version):
        raise ValueError(f"invalid release version: {version!r}")
    if not DIGEST.fullmatch(digest):
        raise ValueError("invalid backend digest")
    suffix = re.sub(r"[^a-z0-9-]", "-", version)
    steps = []
    for command, prefix in zip(SEEDS, PREFIXES):
        step_id = prefix + suffix
        if not STEP_ID.fullmatch(step_id):
            raise ValueError(f"invalid step id: {step_id!r}")
        steps.append({
            "id": step_id,
            "kind": "auto",
            "command": ["python", "manage.py", command],
            "backend_digest": digest,
        })
    return steps


def rewrite(text, version, digest):
    document = json.loads(text, object_pairs_hook=reject_duplicate_keys)
    if not isinstance(document, dict) or set(document) != {"steps"} or not isinstance(document["steps"], list):
        raise ValueError('release steps must be {"steps": [...]}')
    kept = []
    for step in document["steps"]:
        if not isinstance(step, dict) or not isinstance(step.get("id"), str):
            raise ValueError("every release step needs a string id")
        if not step["id"].startswith(PREFIXES):
            kept.append(step)
    return json.dumps({"steps": kept + seed_steps(version, digest)}, indent=2) + "\n"


def main(argv):
    if len(argv) != 4:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    path, version, digest = Path(argv[1]), argv[2], argv[3]
    try:
        if not path.is_file():
            raise ValueError(f"{path} not found; refusing to create it")
        output = rewrite(path.read_text(), version, digest)
    except ValueError as error:
        print(f"::error::release seed steps: {error}", file=sys.stderr)
        return 1
    path.write_text(output)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
