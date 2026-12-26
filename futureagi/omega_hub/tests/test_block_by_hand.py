"""Files that a maintainer blocks by hand are not on offer any more, and are back when the block goes."""

from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from omega_hub.models import AuditEvent, EmailOutbox, Entry, Version
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import saved

pytestmark = pytest.mark.django_db

ENTRY = "/omega-hub/v1/entries/c-test/first-agent"
REVIEW = "/omega-hub/v1/review"
OLD, NEW = "c-test/first-agent@1.0.0", "c-test/first-agent@1.1.0"


@pytest.fixture
def two(world) -> dict[str, Version]:
    for version in ("1.0.0", "1.1.0"):
        manifest = {"version": version}
        publish(world, token=world.token_c, publisher="c-test", manifest=manifest)
    return {version.version: version for version in Version.objects.all()}


def _block(world, **files) -> dict:
    data = {"category": "security issue", "note": "It sends keys away.", **files}
    answer = world.b.post(f"{REVIEW}/blocklist", data, format="json")
    assert answer.status_code == 201, answer.content
    return answer.json()


def _lift(world, block: dict) -> None:
    with saved():
        answer = world.b.post(
            f"{REVIEW}/blocklist/{block['id']}/lift", {}, format="json"
        )
    assert answer.status_code == 200, answer.content


def _downloads() -> dict[str, int]:
    get = APIClient().get
    return {
        version: get(f"{ENTRY}/versions/{version}/bundle").status_code
        for version in ("1.0.0", "1.1.0")
    }


def _latest() -> str | None:
    return APIClient().get(ENTRY).json()["latestVersion"]


@pytest.mark.parametrize("by", ["digest", "bundle_sha256"])
def test_the_newest_version_comes_off_and_the_one_before_takes_its_place(
    world, two, by
):
    field = {"digest": "digest", "bundle_sha256": "bundleSha256"}[by]
    block = _block(world, **{field: getattr(two["1.1.0"], by)})
    assert (block["takenOff"], block["entry"]) == ([NEW], "c-test/first-agent")
    assert _downloads() == {"1.0.0": 200, "1.1.0": 410}
    assert _latest() == "1.0.0"
    gone = APIClient().get(f"{ENTRY}/versions/1.1.0").json()["tombstone"]
    assert gone["category"] == "security issue"
    said = APIClient().get(f"{ENTRY}/versions/1.1.0").json()["error"]["message"]
    assert said == "This version is off the Hub: security issue."
    _lift(world, block)
    assert _downloads() == {"1.0.0": 200, "1.1.0": 200}
    assert _latest() == "1.1.0"
    told = EmailOutbox.objects.order_by("created_at").values_list("subject", flat=True)
    assert list(told)[-2:] == [
        f"Omega Hub: taken off the Hub on {NEW}",
        f"Omega Hub: back on the Hub on {NEW}",
    ]
    for action in ("version.blocked", "version.unblocked"):
        assert AuditEvent.objects.get(action=action).data["ref"] == NEW


def test_a_yanked_version_cannot_be_downloaded_by_its_number_either(world, two):
    yank = f"{REVIEW}/versions/c-test/first-agent/1.0.0/yank"
    assert world.b.post(yank, {"reason": "It leaks."}, format="json").status_code == 200
    assert _downloads()["1.0.0"] == 200
    block = _block(world, digest=two["1.0.0"].digest)
    assert _downloads() == {"1.0.0": 410, "1.1.0": 200}
    _lift(world, block)
    assert _downloads()["1.0.0"] == 200
    assert Version.objects.get(version="1.0.0").status == "yanked"


def test_without_a_version_left_the_entry_is_gone_until_the_lift(world, two):
    blocks = [_block(world, digest=version.digest) for version in two.values()]
    assert sorted(ref for block in blocks for ref in block["takenOff"]) == [OLD, NEW]
    page = APIClient().get(ENTRY)
    assert page.status_code == 410
    assert page.json()["tombstone"]["category"] == "security issue"
    assert "allBlocked" not in page.json()["tombstone"]
    # A maintainer reads that there is nothing to restore.
    seen = world.b.get(ENTRY).json()["tombstone"]
    assert (seen["blockedVersions"], seen["allBlocked"]) == (["1.0.0", "1.1.0"], True)
    listed = APIClient().get("/omega-hub/v1/entries").json()["results"]
    assert "c-test/first-agent" not in {row["ref"] for row in listed}
    _lift(world, blocks[0])
    assert APIClient().get(ENTRY).status_code == 200
    assert Entry.objects.get().status == "listed"


def test_a_second_block_on_the_same_files_still_holds(world, two):
    first = _block(world, digest=two["1.0.0"].digest)
    second = _block(world, bundleSha256=two["1.0.0"].bundle_sha256)
    assert second["takenOff"] == []
    _lift(world, first)
    assert _downloads()["1.0.0"] == 410
    _lift(world, second)
    assert _downloads()["1.0.0"] == 200


def test_the_list_names_the_version_behind_each_block(world, two):
    _block(world, digest=two["1.0.0"].digest)
    nobody = _block(world, digest=f"sha256:{'0' * 64}")
    assert (nobody["takenOff"], nobody["entry"]) == ([], None)
    rows = world.b.get(f"{REVIEW}/blocklist").json()
    named = {(row["entry"], row["version"]) for row in rows}
    assert named == {("c-test/first-agent", "1.0.0"), (None, None)}
