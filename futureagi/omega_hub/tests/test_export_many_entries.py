"""The registry export reads the versions and the remixes of all entries at once. It says the same
about an entry as the entry's own page, and a larger Hub needs no more queries."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from omega_hub.models import Version
from omega_hub.services import cache_keys, export
from omega_hub.tests.flows import publish

pytestmark = pytest.mark.django_db
ENTRIES = "/omega-hub/v1/entries/future-agi"


def _publish(world, name, version="1.0.0", **manifest):
    manifest = {"id": name, "version": version, **manifest}
    return publish(world, "first-agent", manifest=manifest)


def _build():
    with CaptureQueriesContext(connection) as captured:
        document = export.build()
    return document, len(captured)


def test_the_export_says_what_the_page_of_each_entry_says(world):
    _publish(world, "one")
    _publish(world, "one", "1.1.0")
    _publish(world, "one", "1.10.0")
    Version.objects.filter(entry__name="one", version="1.1.0").update(
        status="yanked", yanked_reason="It sent mail twice."
    )
    _publish(world, "two", remix_of="future-agi/one@1.0.0")
    _publish(world, "three", remix_of="future-agi/one@1.10.0")
    # An entry that builds on its own first version is not a remix of itself.
    _publish(world, "one", "1.11.0", remix_of="future-agi/one@1.0.0")

    entries = {entry["name"]: entry for entry in _build()[0]["entries"]}
    assert set(entries) == {"one", "two", "three"}
    assert entries["one"]["remixCount"] == 2
    assert entries["two"]["remixOf"] == "future-agi/one@1.0.0"
    for name, entry in entries.items():
        page = world.c.get(f"{ENTRIES}/{name}").json()
        versions = world.c.get(f"{ENTRIES}/{name}/versions").json()
        assert entry["remixCount"] == page["remixCount"]
        assert entry["versions"] == [
            {
                "version": version["version"],
                "publishedAt": version["publishedAt"],
                "yanked": version["yankedReason"],
            }
            for version in versions
        ]
    assert [row["version"] for row in entries["one"]["versions"]] == [
        "1.11.0",
        "1.10.0",
        "1.1.0",
        "1.0.0",
    ]


def test_more_entries_need_no_more_queries(world):
    _publish(world, "one")
    _publish(world, "two", remix_of="future-agi/one@1.0.0")
    _, before = _build()
    for name in ("three", "four", "five"):
        _publish(world, name, remix_of="future-agi/one@1.0.0")
    document, after = _build()
    assert len(document["entries"]) == 5 and after == before


def test_the_texts_of_an_entry_are_not_read(world):
    _publish(world, "one")
    _publish(world, "two", remix_of="future-agi/one@1.0.0")
    with CaptureQueriesContext(connection) as captured:
        assert len(export.build()["entries"]) == 2
    asked = " ".join(query["sql"] for query in captured)
    for column in ("search_text", "search_vector", "readme"):
        assert f'"{column}"' not in asked


def test_versions_with_one_sort_key_come_in_the_order_of_their_approval(world):
    _publish(world, "one", "1.0.3")
    _publish(world, "one", "1.0.4")
    rows = Version.objects.filter(entry__name="one")
    # Rows from before strict versions can share a key, as 1.0.3 and 1.0.03 did.
    rows.update(semver_key=rows.get(version="1.0.3").semver_key)
    for newest, other in (("1.0.3", "1.0.4"), ("1.0.4", "1.0.3")):
        rows.filter(version=newest).update(approved_at=timezone.now())
        versions = _build()[0]["entries"][0]["versions"]
        assert [row["version"] for row in versions] == [newest, other]


def test_the_kept_export_is_the_document_itself(world):
    _publish(world, "one", title="Résumé writer")
    first, second = (world.c.get("/omega-hub/v1/export") for _ in range(2))
    assert first.content == second.content and first["ETag"] == second["ETag"]
    assert first.json()["entries"][0]["title"] == "Résumé writer"
    unchanged = world.c.get("/omega-hub/v1/export", HTTP_IF_NONE_MATCH=first["ETag"])
    assert unchanged.status_code == 304


def test_an_export_too_large_to_keep_is_still_an_answer(world, monkeypatch):
    _publish(world, "one")
    keep = cache_keys.cache.set

    def refuse(key, value, *args, **kwargs):
        if key.startswith(cache_keys.EXPORT) and not key.endswith(":mark"):
            raise ConnectionError("command not allowed when used memory > 'maxmemory'")
        return keep(key, value, *args, **kwargs)

    monkeypatch.setattr(cache_keys.cache, "set", refuse)
    for _ in range(2):
        response = world.c.get("/omega-hub/v1/export")
        assert response.status_code == 200
        assert [entry["name"] for entry in response.json()["entries"]] == ["one"]
