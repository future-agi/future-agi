"""The investigation reference seed runs whole against this checkout's models.

The update rehearsal runs these programs inside the source app. Every seedable
release has already run tracer 0118, so the driver takes the plain path there:
PLAIN_PREPARE, the bucket counts, every PLAIN_CHUNK, a replayed chunk, every
PLAIN_VERIFY_SLICE and the counts again, with the arguments the driver passes.
A field-shape or write-path drift therefore fails here before a Real leg meets it.
"""

import json
import runpy
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _programs():
    sys.path.insert(0, str(ROOT))
    try:
        return runpy.run_path(
            str(ROOT / "scripts" / "update_rehearsal_investigation_reference.py")
        )
    finally:
        sys.path.remove(str(ROOT))


def _run(programs, name, args):
    # The driver prepends DJANGO_PREFIX, which sets Django up and imports json;
    # the test process already has Django, so only json is supplied here.
    source = programs[name]
    with redirect_stdout(StringIO()) as output:
        exec(source, {"a": args, "json": json, "__name__": "reference_program"})
    return json.loads(output.getvalue())


@pytest.mark.django_db(transaction=True)
def test_investigation_plain_reference_seeds_and_verifies_on_current_models(
    workspace, user
):
    programs = _programs()
    assert workspace.created_by_id == user.id
    arguments = {
        "namespace": "investigation-reference-test",
        "email": user.email,
        "organization_id": str(workspace.organization_id),
        "workspace_id": str(workspace.pk),
        "rows": 100000,
    }
    scale = 1
    plan = programs["investigation_reference_plan"](scale)["counts"]
    chunk_jobs = programs["CHUNK_JOBS"]
    verify_jobs = programs["VERIFY_JOBS"]

    # The backfill source check is for pre-0117 sources only: these models
    # are newer, so it refuses before any write. It accepts 0117's issue
    # fields on Group and Member (dev's post-0117 allowance), so the first
    # refusal may come from Finding's v1.68.0 fields instead of Group.
    with pytest.raises(AssertionError, match="field inventory drift (Group|Finding)"):
        _run(programs, "PREPARE", arguments)

    prepared = _run(programs, "PLAIN_PREPARE", arguments)
    context = prepared["context"]
    check = dict(arguments, context=context, scale=scale)
    buckets = dict(check, bucket=0, buckets=scale)
    before = _run(programs, "PLAIN_COUNTS_PROGRAM", buckets)
    assert before["seeded_counts"] == dict.fromkeys(plan, 0)

    for start in range(0, plan["tracer_trace_investigation_job"], chunk_jobs):
        chunk = dict(check, start=start, stop=start + chunk_jobs)
        assert _run(programs, "PLAIN_CHUNK", chunk) == {"skipped": False}
    replay = dict(check, start=0, stop=chunk_jobs)
    assert _run(programs, "PLAIN_CHUNK", replay) == {"skipped": True}

    for start in range(0, 100000 * scale, verify_jobs):
        piece = dict(check, start=start, stop=start + verify_jobs)
        assert _run(programs, "PLAIN_VERIFY_SLICE", piece) == {"verified": verify_jobs}
    after = _run(programs, "PLAIN_COUNTS_PROGRAM", buckets)
    assert after["seeded_counts"] == plan
    for table, added in plan.items():
        assert after["counts"][table] == before["counts"][table] + added

    # A second PLAIN_PREPARE resumes against the same project and context.
    assert _run(programs, "PLAIN_PREPARE", arguments) == prepared
