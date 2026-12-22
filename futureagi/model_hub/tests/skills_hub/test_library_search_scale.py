"""Exercise the library's real content-search budgets through the list API."""

from concurrent.futures import ThreadPoolExecutor
from math import ceil
from threading import Barrier

import pytest
from django.db import close_old_connections, connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillBlob,
    HubSkillFile,
    HubSkillVersion,
)
from model_hub.services.skills_hub import limits
from model_hub.services.skills_hub.checks import estimate_tokens
from model_hub.services.skills_hub.packages import file_sha256, manifest_digest
from model_hub.tests.skills_hub import test_api_endpoints as fixtures

BASE = fixtures.BASE
client = fixtures.client
credentials = fixtures.credentials
result = fixtures.result
pytestmark = [pytest.mark.django_db, pytest.mark.slow]

QUERY = {
    "content_search": "handoff",
    "sort": "name",
    "order": "asc",
    "page_size": limits.MAX_PAGE_SIZE,
}


def _body(name):
    width = limits.MAX_CONTENT_SNIPPET
    return "α" * width + f"handoff {name}" + "β" * width


def _bulk_publish(skills, bundles):
    versions = []
    blobs = {}
    rows = []
    for skill, bundle in zip(skills, bundles, strict=True):
        version = HubSkillVersion(
            skill=skill,
            number=1,
            created_by_id=skill.created_by_id,
            digest=manifest_digest(bundle),
            file_count=len(bundle),
            total_bytes=sum(len(file["content"].encode()) for file in bundle),
            frontmatter={"name": skill.name, "description": skill.description},
            checks={},
        )
        versions.append(version)
        for file in bundle:
            text = file["content"]
            digest = file_sha256(text)
            if digest not in blobs:
                blobs[digest] = HubSkillBlob(
                    organization_id=skill.organization_id,
                    sha256=digest,
                    size_bytes=len(text.encode()),
                    content=text,
                )
            rows.append(
                HubSkillFile(
                    version=version,
                    path=file["path"],
                    blob=blobs[digest],
                    size_bytes=blobs[digest].size_bytes,
                    sha256=digest,
                    token_estimate=estimate_tokens(text),
                )
            )
    HubSkill.no_workspace_objects.bulk_create(skills)
    HubSkillVersion.objects.bulk_create(versions)
    HubSkillBlob.objects.bulk_create(list(blobs.values()))
    HubSkillFile.objects.bulk_create(rows)
    # Production tables carry planner statistics; freshly seeded test tables do
    # not, and a plan chosen from stale statistics can run for minutes. ANALYZE
    # counts this transaction's own rows. The timeout turns any slow statement
    # into a test error instead of a killed worker (ignored outside a transaction).
    with connection.cursor() as cursor:
        for model in (HubSkill, HubSkillVersion, HubSkillBlob, HubSkillFile):
            cursor.execute(f"ANALYZE {connection.ops.quote_name(model._meta.db_table)}")
        cursor.execute("SET LOCAL statement_timeout = '120s'")
    return rows


@pytest.fixture
def seed_library(hub_skill, publish_skill, make_skill_files):
    # Publish one real head for the small query baseline. It sorts last after
    # filling the library and is the only match outside SKILL.md.
    card = {"path": "references/card.md", "content": _body(hub_skill.name)}
    last = publish_skill(hub_skill, files=make_skill_files(extra=[card])).version

    def seed(
        *,
        heads=limits.MAX_CONTENT_HEADS,
        files=limits.MAX_CONTENT_FILES,
        total_bytes=limits.MAX_CONTENT_BYTES,
    ):
        skills = [
            HubSkill(
                organization_id=hub_skill.organization_id,
                workspace_id=hub_skill.workspace_id,
                created_by_id=last.created_by_id,
                updated_by_id=last.created_by_id,
                name=f"guide-{index:04d}",
                description=hub_skill.description,
                latest_version_number=1,
            )
            for index in range(heads - 1)
        ]
        bundles = [make_skill_files(s.name, body=_body(s.name)) for s in skills]
        # Spread the remaining bytes over reference files, counting shared blobs
        # once per file, not once per digest. Use UTF-8 bytes, not characters.
        remaining = total_bytes - last.total_bytes
        remaining -= sum(len(bundle[0]["content"].encode()) for bundle in bundles)
        references = files - last.file_count - len(bundles)
        size, extra = divmod(remaining, references)
        for index in range(references):
            part, owner = divmod(index, len(bundles))
            chars, tail = divmod(size + (index < extra), len("界".encode()))
            path = f"references/part-{part}.md"
            content = "界" * chars + "." * tail
            bundles[owner].append({"path": path, "content": content})
        rows = _bulk_publish(skills, bundles)
        assert len(rows) + last.file_count == files
        assert sum(row.size_bytes for row in rows) + last.total_bytes == total_bytes
        return [str(skill.pk) for skill in skills] + [str(hub_skill.pk)]

    return seed


def _assert_page(data, ids, page):
    size = limits.MAX_PAGE_SIZE
    start = (page - 1) * size
    assert data["count"] == len(ids)
    assert data["page"] == page and data["page_size"] == size
    assert data["total_pages"] == ceil(len(ids) / size)
    assert data["content_search_incomplete"] is False
    assert data["content_search_withheld"] == 0
    assert [row["id"] for row in data["results"]] == ids[start : start + size]
    for row in data["results"]:
        (hit,) = row["content_matches"]
        path = "references/card.md" if row["id"] == ids[-1] else "SKILL.md"
        assert hit["path"] == path and hit["version"] == row["latest_version"] == 1
        snippet = hit["snippet"]
        assert f"handoff {row['name']}" in snippet
        assert len(snippet) == limits.MAX_CONTENT_SNIPPET
        assert snippet.startswith("…") and snippet.endswith("…")


def test_content_search_pages_at_all_limits(client, seed_library, hub_skill):
    ids = seed_library()
    assert len(ids) == limits.MAX_CONTENT_HEADS
    for page in range(1, ceil(len(ids) / limits.MAX_PAGE_SIZE) + 1):
        data = result(client.get(BASE, {**QUERY, "page": page}))
        _assert_page(data, ids, page)

    # A search unique to the final row must also find it on the first filtered page.
    query = {**QUERY, "content_search": f"handoff {hub_skill.name}"}
    _assert_page(result(client.get(BASE, query)), [ids[-1]], 1)


@pytest.mark.parametrize(
    "overflow",
    [
        pytest.param({"heads": limits.MAX_CONTENT_HEADS + 1}, id="heads"),
        pytest.param({"files": limits.MAX_CONTENT_FILES + 1}, id="files"),
        pytest.param({"total_bytes": limits.MAX_CONTENT_BYTES + 1}, id="bytes"),
    ],
)
def test_content_search_one_over_limit_returns_no_page(client, seed_library, overflow):
    seed_library(**overflow)
    response = client.get(BASE, QUERY)
    assert response.status_code == 503, response.data
    assert response.data["status"] is False
    assert response.data["code"] == "content_search_too_large"
    assert "results" not in response.data
    assert response.data["result"] == response.data["message"]


def test_content_search_query_count_at_all_limits(client, seed_library, hub_skill):
    def capture(ids):
        with CaptureQueriesContext(connection) as captured:
            data = result(client.get(BASE, QUERY))
        _assert_page(data, ids, 1)
        return len(captured)

    result(client.get(BASE, QUERY))  # Warm request setup before counting either page.
    small = capture([str(hub_skill.pk)])
    assert capture(seed_library()) == small > 0


@pytest.mark.django_db(transaction=True)
def test_concurrent_content_search_at_all_limits(client, credentials, seed_library):
    ids = seed_library()
    page = ceil(len(ids) / limits.MAX_PAGE_SIZE)
    query = {**QUERY, "page": page}
    expected = result(client.get(BASE, query))
    _assert_page(expected, ids, page)
    start = Barrier(4, timeout=15)

    def search():
        close_old_connections()
        try:
            reader = APIClient()
            reader.credentials(**credentials[0])
            start.wait()
            return result(reader.get(BASE, query))
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(search) for _ in range(4)]
        pages = [future.result(timeout=60) for future in futures]
    assert pages == [expected] * 4
