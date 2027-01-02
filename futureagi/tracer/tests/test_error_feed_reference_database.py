"""The error-feed reference seed runs whole against this checkout's models.

The update rehearsal runs these programs inside the source app. Here they run
in the test database: PREPARE, every CHUNK, a replayed CHUNK and VERIFY, with
the arguments the driver passes, so a field-shape or write-path drift fails
before a Real leg meets it.
"""

import json
import runpy
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

from tracer.models.project import Project

ROOT = Path(__file__).resolve().parents[3]


def _programs():
    sys.path.insert(0, str(ROOT))
    try:
        return runpy.run_path(str(ROOT / "scripts" / "update_rehearsal_shipping.py"))
    finally:
        sys.path.remove(str(ROOT))


def _run(programs, name, args):
    # The driver sends DJANGO_PREFIX + program: the prefix sets up Django,
    # imports json and reads `a` from stdin. Django is already set up here, so
    # run the program alone and pass `a` and json in directly.
    prefix = programs["DJANGO_PREFIX"]
    source = programs[name]
    assert source.startswith(prefix)
    with redirect_stdout(StringIO()) as output:
        exec(
            source[len(prefix) :],
            {"a": args, "json": json, "__name__": "reference_program"},
        )
    return json.loads(output.getvalue())


@pytest.mark.django_db(transaction=True)
def test_error_feed_reference_seeds_and_verifies_on_current_models(workspace):
    programs = _programs()
    namespace = "error-feed-reference-test"
    Project.objects.create(
        name=namespace,
        organization_id=workspace.organization_id,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    arguments = {
        "namespace": namespace,
        "organization_id": str(workspace.organization_id),
        "workspace_id": str(workspace.pk),
    }
    plan = programs["error_feed_reference_plan"](1)
    groups = plan["counts"]["tracer_trace_error_group"]
    step = programs["ERROR_FEED_REFERENCE_CHUNK_GROUPS"]

    prepared = _run(programs, "ERROR_FEED_REFERENCE_PREPARE", arguments)
    assert prepared["seeded_counts"] == dict.fromkeys(plan["counts"], 0)
    context = prepared["context"]
    for start in range(0, groups, step):
        chunk = dict(
            arguments, context=context, start=start, stop=start + step, scale=1
        )
        assert _run(programs, "ERROR_FEED_REFERENCE_CHUNK", chunk) == {"skipped": False}
    replay = dict(arguments, context=context, start=0, stop=step, scale=1)
    assert _run(programs, "ERROR_FEED_REFERENCE_CHUNK", replay) == {"skipped": True}

    verified = _run(
        programs, "ERROR_FEED_REFERENCE_VERIFY", dict(arguments, context=context)
    )
    assert verified["seeded_counts"] == plan["counts"]
    assert verified["cohorts"] == plan["cohorts"]
    # A second PREPARE resumes: it reports the rows already seeded.
    again = _run(programs, "ERROR_FEED_REFERENCE_PREPARE", arguments)
    assert again["seeded_counts"] == plan["counts"]


@pytest.mark.django_db(transaction=True)
def test_a_declared_written_field_the_seed_stops_writing_fails_the_chunk(workspace):
    # severity_reason has no default, but Django fills '' for it, so the insert
    # alone succeeds without it: the check reads what each row was built with.
    programs = _programs()
    line = "                severity_reason='',\n"
    assert programs["ERROR_FEED_REFERENCE_CHUNK"].count(line) == 1
    programs["ERROR_FEED_REFERENCE_CHUNK"] = programs[
        "ERROR_FEED_REFERENCE_CHUNK"
    ].replace(line, "")
    namespace = "error-feed-reference-unwritten-test"
    Project.objects.create(
        name=namespace,
        organization_id=workspace.organization_id,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    arguments = {
        "namespace": namespace,
        "organization_id": str(workspace.organization_id),
        "workspace_id": str(workspace.pk),
    }
    context = _run(programs, "ERROR_FEED_REFERENCE_PREPARE", arguments)["context"]
    step = programs["ERROR_FEED_REFERENCE_CHUNK_GROUPS"]
    chunk = dict(arguments, context=context, start=0, stop=step, scale=1)
    with pytest.raises(
        AssertionError,
        match="^error_feed_reference: declared written field not inserted "
        "TraceErrorGroup.severity_reason$",
    ):
        _run(programs, "ERROR_FEED_REFERENCE_CHUNK", chunk)
