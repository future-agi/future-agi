"""The episode relay's stream ends once its trainer's membership has ended."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.tests._asgi_stream import asgi_bodies
from simulate.services import rl_sessions
from tfc.constants.levels import Level


class FakeUpstream:
    status_code = 200
    headers = {"Content-Type": "text/event-stream"}

    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size=None):
        yield from self.chunks

    def close(self):
        self.closed = True


@pytest.fixture
def trainer_case(db, monkeypatch, settings):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    org = Organization.objects.create(name="Synthetic relay organization")
    user = User.objects.create_user(
        email=f"{uuid4()}@example.invalid",
        password="Test-password-42",
        organization=org,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=org,
        defaults={
            "role": "Member",
            "level": Level.MEMBER,
            "is_active": True,
            "deleted": False,
        },
    )
    upstream = FakeUpstream([b"event: a\n\n", b"event: b\n\n", b"event: c\n\n"])
    monkeypatch.setattr(rl_sessions, "_upstream", lambda *a, **k: upstream)
    monkeypatch.setattr(rl_sessions, "record_call", lambda *a, **k: None)
    return SimpleNamespace(
        request=SimpleNamespace(user=user, organization=org, workspace=None),
        membership=membership,
        upstream=upstream,
        session=SimpleNamespace(id=uuid4()),
    )


def _call(c):
    return rl_sessions.relay(c.session, "POST", "env/call", b"{}", request=c.request)


def test_a_call_stream_ends_after_the_member_is_removed(trainer_case):
    c = trainer_case

    def remove_member():
        OrganizationMembership.no_workspace_objects.filter(pk=c.membership.pk).update(
            is_active=False
        )

    bodies = asgi_bodies(_call(c), remove_member)
    assert bodies == [
        b"event: a\n\n",
        b"\n\nevent: error\ndata: access_ended\n\n",
    ]
    assert c.upstream.closed


def test_a_call_stream_runs_to_its_end_while_the_member_stays(trainer_case):
    c = trainer_case
    bodies = asgi_bodies(_call(c), lambda: None)
    assert bodies == [b"event: a\n\n", b"event: b\n\n", b"event: c\n\n"]
    assert c.upstream.closed
