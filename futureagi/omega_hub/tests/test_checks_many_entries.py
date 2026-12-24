"""A check asks only about entries that share a file with the upload, so it does not slow down
with every entry on the Hub."""

from __future__ import annotations

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from omega_hub.models import Version
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import checker_client, clear_caches, entry_files, submit

pytestmark = pytest.mark.django_db

CLAIM = "/omega-hub/internal/checker/claim"


def _uploaded(world, name, version="1.0.0"):
    files = entry_files("engineering-team", manifest={"id": name, "version": version})
    answer = submit(world.c, "c-test", files, name=name, version=version)
    assert answer.status_code == 201, answer.content


def _claimed() -> dict:
    clear_caches()
    answer = checker_client().post(CLAIM)
    assert answer.status_code == 200, answer.content
    return answer.json()


def _hashes(job, name, version="1.0.0", **asked) -> dict:
    data = {"name": name, "version": version, **asked}
    answer = checker_client().post(job["contextUrl"], data, format="json")
    assert answer.status_code == 200, answer.content
    return answer.json()["codeHashes"]


def _own(ref) -> list[str]:
    version = Version.objects.get(entry__name=ref.split("/")[1])
    return [row["sha256"] for row in version.files if row["path"].endswith(".mjs")]


def test_the_context_names_only_entries_that_share_a_file(world):
    publish(world, "first-agent")
    publish(world, "notes-plugin")
    _uploaded(world, "a-new-one")
    job = _claimed()
    every = _hashes(job, "a-new-one")
    assert set(every) == {"future-agi/first-agent", "future-agi/notes-plugin"}
    shared = _own("future-agi/first-agent")[:1]
    assert shared
    some = _hashes(job, "a-new-one", fileHashes=[*shared, "0" * 64, 7])
    assert some == {"future-agi/first-agent": every["future-agi/first-agent"]}
    assert _hashes(job, "a-new-one", fileHashes=[]) == {}


def test_a_new_version_is_not_compared(world):
    publish(world, "first-agent")
    publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    _uploaded(world, "notes-plugin", "1.1.0")
    job = _claimed()
    assert job["previousVersion"]["version"] == "1.0.0"
    assert _hashes(job, "notes-plugin", "1.1.0") == {}


def test_a_claim_does_not_read_the_other_entries(world):
    publish(world, "first-agent")
    _uploaded(world, "a-new-one")
    with CaptureQueriesContext(connection) as asked:
        assert _claimed()["codeHashes"] == {}
    assert not [q["sql"] for q in asked if '"omega_hub_version"."files"' in q["sql"]]


def test_the_hashes_are_read_without_the_rest_of_each_entry(world):
    publish(world, "first-agent")
    _uploaded(world, "a-new-one")
    job = _claimed()
    with CaptureQueriesContext(connection) as asked:
        _hashes(job, "a-new-one", fileHashes=["0" * 64])
    (read,) = [q["sql"] for q in asked if '"omega_hub_version"."files"' in q["sql"]]
    assert "readme" not in read and "search_text" not in read
