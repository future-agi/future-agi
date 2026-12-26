"""A block is lifted while somebody else has the entry: the version is back all the same."""

from __future__ import annotations

import pytest

from omega_hub.models import AuditEvent, BlockedDigest, Version
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import session_client
from omega_hub.tests.test_yank_with_unlist import _overlapping

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

ENTRY = "/omega-hub/v1/entries/c-test/first-agent"
REVIEW = "/omega-hub/v1/review"
PAGE = f"{REVIEW}/entries/c-test/first-agent"
NOTE = {"note": "The appeal was granted."}


@pytest.fixture
def blocked(world) -> list[BlockedDigest]:
    """Two versions. The files of the first are blocked twice, by its digest and by its archive."""
    for version in ("1.0.0", "1.1.0"):
        manifest = {"version": version}
        publish(world, token=world.token_c, publisher="c-test", manifest=manifest)
    old = Version.objects.get(version="1.0.0")
    blocks = [{"digest": old.digest}, {"bundleSha256": old.bundle_sha256}]
    for block in blocks:
        data = {**NOTE, **block, "category": "security issue"}
        made = world.b.post(f"{REVIEW}/blocklist", data, format="json")
        assert made.status_code == 201, made.content
    assert Version.objects.get(version="1.0.0").status == "removed"
    return list(BlockedDigest.objects.order_by("added_at"))


def _lift(client, block: BlockedDigest):
    path = f"{REVIEW}/blocklist/{block.pk}/lift"
    return lambda: client.post(path, {}, format="json")


@pytest.mark.parametrize("other", ["like", "unrank", "yank", "move", "restore", "lift"])
@pytest.mark.parametrize("lift_is", ["first", "second"])
def test_the_version_is_back_whoever_has_the_entry(world, blocked, other, lift_is):
    one, two = session_client(world.maint_a), session_client(world.maint_b)
    last, rest = blocked[0], blocked[1]
    if other == "restore":
        gone = {**NOTE, "category": "breaks Hub rules"}
        assert one.post(f"{PAGE}/remove", gone, format="json").status_code == 200
    if other != "lift":
        assert _lift(one, rest)().status_code == 200
    calls = {
        "like": lambda: one.post(f"{ENTRY}/like", {}, format="json"),
        "unrank": lambda: one.post(
            f"{PAGE}/unrank", {**NOTE, "reason": "quality"}, format="json"
        ),
        "yank": lambda: one.post(
            f"{REVIEW}/versions/c-test/first-agent/1.1.0/yank",
            {"reason": "It leaks."},
            format="json",
        ),
        "move": lambda: one.post(
            f"{PAGE}/move", {**NOTE, "toName": "tide"}, format="json"
        ),
        "restore": lambda: one.post(
            f"{PAGE}/restore", {**NOTE, "blockedVersions": ["1.0.0"]}, format="json"
        ),
        "lift": _lift(one, rest),
    }
    pair = [_lift(two, last), calls[other]]
    answers = _overlapping(*(pair if lift_is == "first" else reversed(pair)))
    assert [answer.status_code for answer in answers] == [200, 200], [
        answer.content for answer in answers
    ]
    assert Version.objects.get(version="1.0.0").status == "approved"
    assert AuditEvent.objects.filter(action="version.unblocked").count() == 1
