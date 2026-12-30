"""Helpers of the tests of recording URLs on the tracer trace responses."""

import re

from rest_framework import status

from tracer.services import simulation_recordings

DOCS_URL = "https://docs.example.test/page"


def _with_docs(attributes):
    """``attributes`` holding ``DOCS_URL`` too, under a key that names no
    recording and quoted in a sentence."""
    return {**attributes, "docs.page": DOCS_URL, "docs.note": f"See {DOCS_URL} now"}


def _docs_row():
    """A trace row whose metadata, input and output hold ``DOCS_URL``."""
    return {
        "metadata": {"help": DOCS_URL, "note": "kept"},
        "input": {"transcript": "hello", "page": DOCS_URL},
        "output": f"done, see {DOCS_URL}",
    }


def _statement_kind(sql):
    """``resource_mark``, ``probe``, ``provenance`` or ``evidence``: which
    statement of the evidence read ``sql`` is."""
    if sql == simulation_recordings.resource_mark_statement():
        return "resource_mark"
    if sql == simulation_recordings.probe_statement():
        return "probe"
    if sql == simulation_recordings.provenance_statement():
        return "provenance"
    return "evidence"


def _timeout_ms(text: str) -> int:
    """A ``statement_timeout`` setting, in milliseconds."""
    match = re.fullmatch(r"(\d+)\s*(ms|s|min|h)?", text.strip())
    assert match is not None, text
    value, unit = match.groups()
    return (
        int(value) * {"ms": 1, "s": 1_000, "min": 60_000, "h": 3_600_000}[unit or "ms"]
    )


def _trace_list_response(client, project):
    return client.get("/tracer/trace/", {"project_id": str(project.id), "limit": 50})


def _trace_rows(client, project):
    """The trace rows of the project's list page, by name."""
    response = _trace_list_response(client, project)
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    return {row["name"]: row for row in body.get("result", body)["results"]}
