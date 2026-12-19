"""The trace reference seed runs whole against this checkout's models.

The update rehearsal runs these programs inside the source app, after the
driver's Django prefix. Here they run in the test database: PREPARE, every
CHUNK, a replayed CHUNK and VERIFY, with the arguments the driver passes, so a
field-shape or write-path drift fails before a Real leg meets it.
"""

import json
import runpy
import sys
import time
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _programs():
    sys.path.insert(0, str(ROOT))
    try:
        return runpy.run_path(
            str(ROOT / "scripts" / "update_rehearsal_trace_reference.py")
        )
    finally:
        sys.path.remove(str(ROOT))


def _run(programs, name, args):
    # The driver sends DJANGO_PREFIX + program; the prefix sets up Django,
    # imports json and reads `a`. Django is already set up here.
    with redirect_stdout(StringIO()) as output:
        exec(programs[name], {"a": args, "json": json, "__name__": "reference_program"})
    return json.loads(output.getvalue())


@pytest.mark.django_db(transaction=True)
def test_trace_reference_seeds_and_verifies_on_current_models(user, workspace):
    programs = _programs()
    rows = 100000  # the driver's minimum: one scale unit
    scale = 1
    plan = programs["trace_reference_plan"](scale)
    step = programs["CHUNK_TRACES"]
    arguments = {
        "namespace": "trace-reference-test",
        "email": user.email,
        "organization_id": str(workspace.organization_id),
        "workspace_id": str(workspace.pk),
        "rows": rows,
    }
    began = time.monotonic()

    prepared = _run(programs, "PREPARE", arguments)
    assert prepared["seeded_counts"] == dict.fromkeys(plan["counts"], 0)
    context = prepared["context"]
    for start in range(0, plan["counts"]["tracer_trace"], step):
        chunk = dict(
            arguments, context=context, start=start, stop=start + step, scale=scale
        )
        assert _run(programs, "CHUNK", chunk) == {"skipped": False}
    replay = dict(arguments, context=context, start=0, stop=step, scale=scale)
    assert _run(programs, "CHUNK", replay) == {"skipped": True}

    verified = _run(programs, "VERIFY", dict(arguments, context=context, scale=scale))
    assert verified["seeded_counts"] == plan["counts"]
    assert verified["cohorts"] == plan["cohorts"]
    for table, added in plan["counts"].items():
        assert verified["counts"][table] >= added
    # A second PREPARE resumes: it reports the rows already seeded.
    again = _run(programs, "PREPARE", arguments)
    assert again["seeded_counts"] == plan["counts"]
    assert again["context"] == context
    print(f"trace reference seed: {time.monotonic() - began:.1f}s")
