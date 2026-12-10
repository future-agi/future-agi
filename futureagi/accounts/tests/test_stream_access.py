"""Open HTTP streams end once their requester loses access.

The clock is a stand-in; memberships are real rows.
"""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import OperationalError
from django.http import StreamingHttpResponse

from accounts import stream_access
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.stream_access import (
    DEFAULT_RECHECK_SECONDS,
    IncrementalStreamingHttpResponse,
    arecheck_access,
    astream_while_member,
    recheck_access,
    request_access_is_current,
    stream_while_member,
)
from accounts.tests._asgi_stream import asgi_bodies
from tfc.constants.levels import Level


class FakeClock:
    """A monotonic clock the stream reads instead of the real one."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Source:
    """Chunks that count their reads and record whether they were closed."""

    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.reads = 0
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        self.reads += 1
        return next(self.chunks)

    def close(self):
        self.closed = True


@pytest.fixture
def clock(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(
        stream_access, "time", SimpleNamespace(monotonic=clock.monotonic)
    )
    return clock


def recorded(clock, checks, allowed):
    def still_allowed():
        checks.append(clock.now)
        return allowed["value"]

    return still_allowed


def test_chunks_within_the_interval_pass_without_a_check(clock):
    checks = []
    chunks = recheck_access(["a", "b", "c"], recorded(clock, checks, {"value": False}))
    assert next(chunks) == "a"
    clock.advance(DEFAULT_RECHECK_SECONDS - 0.5)
    assert list(chunks) == ["b", "c"]
    assert checks == []


def test_the_stream_ends_at_the_first_check_after_access_is_gone(clock):
    checks = []
    allowed = {"value": True}
    source = Source(["a", "b", "c", "d"])
    chunks = recheck_access(source, recorded(clock, checks, allowed))
    assert next(chunks) == "a"
    clock.advance(DEFAULT_RECHECK_SECONDS)
    assert next(chunks) == "b"
    assert checks == [1010.0]

    allowed["value"] = False
    # The interval runs from the last check.
    clock.advance(DEFAULT_RECHECK_SECONDS - 0.5)
    assert next(chunks) == "c"
    clock.advance(0.5)
    assert list(chunks) == []
    assert checks == [1010.0, 1020.0]
    # Nothing more is read, and the source is closed.
    assert source.reads == 3
    assert source.closed


def test_the_ended_line_is_sent_when_access_ends(clock):
    chunks = recheck_access(["a", "b"], lambda: False, ended="# incomplete\n")
    assert next(chunks) == "a"
    clock.advance(DEFAULT_RECHECK_SECONDS)
    assert list(chunks) == ["# incomplete\n"]


def test_a_check_that_cannot_run_ends_the_stream(clock):
    source = Source(["a", "b"])

    def still_allowed():
        raise OperationalError("synthetic database outage")

    chunks = recheck_access(source, still_allowed)
    assert next(chunks) == "a"
    clock.advance(DEFAULT_RECHECK_SECONDS)
    with pytest.raises(OperationalError):
        next(chunks)
    assert source.reads == 1
    assert source.closed


def test_a_check_that_cannot_run_leaves_nothing_more_to_read(clock):
    source = Source(["a", "b", "c"])

    def still_allowed():
        raise OperationalError("synthetic database outage")

    chunks = recheck_access(source, still_allowed, ended="# incomplete\n")
    assert next(chunks) == "a"
    clock.advance(DEFAULT_RECHECK_SECONDS)
    with pytest.raises(OperationalError):
        next(chunks)
    # The stream is finished: no chunk and no further read follows.
    assert list(chunks) == []
    assert source.reads == 1
    assert source.closed


def test_an_async_check_that_cannot_run_leaves_nothing_more_to_read(clock):
    async def collect():
        reads = []
        closed = []

        async def source():
            try:
                for chunk in ["a", "b", "c"]:
                    reads.append(chunk)
                    yield chunk
            finally:
                closed.append(True)

        def still_allowed():
            raise OperationalError("synthetic database outage")

        chunks = arecheck_access(source(), still_allowed, ended="# incomplete\n")
        first = await anext(chunks)
        clock.advance(DEFAULT_RECHECK_SECONDS)
        with pytest.raises(OperationalError):
            await anext(chunks)
        rest = [chunk async for chunk in chunks]
        return first, rest, reads, closed

    first, rest, reads, closed = asyncio.run(collect())
    assert first == "a"
    assert rest == []
    assert reads == ["a"]
    assert closed == [True]


def test_closing_the_stream_closes_its_source(clock):
    source = Source(["a", "b"])
    chunks = recheck_access(source, lambda: True)
    assert next(chunks) == "a"
    chunks.close()
    assert source.closed


def test_the_interval_comes_from_settings(clock, settings):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 30
    checks = []
    chunks = recheck_access(["a", "b", "c"], recorded(clock, checks, {"value": True}))
    assert next(chunks) == "a"
    clock.advance(DEFAULT_RECHECK_SECONDS)
    assert next(chunks) == "b"
    assert checks == []
    clock.advance(30 - DEFAULT_RECHECK_SECONDS)
    assert next(chunks) == "c"
    assert checks == [1030.0]


class SlowSource(Source):
    """A source whose second read takes longer than the check interval."""

    def __init__(self, chunks, clock):
        super().__init__(chunks)
        self.clock = clock

    def __next__(self):
        if self.reads == 1:
            self.clock.advance(DEFAULT_RECHECK_SECONDS)
        return super().__next__()


@pytest.mark.parametrize("ended", [None, "# incomplete\n"])
def test_a_chunk_read_after_access_ended_is_not_sent(clock, ended):
    checks = []
    source = SlowSource(["a", "b", "c"], clock)
    chunks = recheck_access(
        source, recorded(clock, checks, {"value": False}), ended=ended
    )
    assert next(chunks) == "a"
    assert list(chunks) == ([] if ended is None else [ended])
    assert checks == [1010.0]
    assert source.reads == 2
    assert source.closed


def test_a_slow_read_is_sent_while_access_holds(clock):
    checks = []
    source = SlowSource(["a", "b"], clock)
    chunks = recheck_access(source, recorded(clock, checks, {"value": True}))
    assert list(chunks) == ["a", "b"]
    assert checks == [1010.0]


def test_an_async_chunk_read_after_access_ended_is_not_sent(clock):
    async def collect(ended):
        reads = []
        closed = []

        async def source():
            try:
                for chunk in ["a", "b", "c"]:
                    if reads:
                        clock.advance(DEFAULT_RECHECK_SECONDS)
                    reads.append(chunk)
                    yield chunk
            finally:
                closed.append(True)

        sent = [
            chunk
            async for chunk in arecheck_access(source(), lambda: False, ended=ended)
        ]
        return sent, reads, closed

    sent, reads, closed = asyncio.run(collect("# incomplete\n"))
    assert sent == ["a", "# incomplete\n"]
    assert reads == ["a", "b"]
    assert closed == [True]
    sent, _, _ = asyncio.run(collect(None))
    assert sent == ["a"]


@pytest.fixture
def member_case(db):
    org = Organization.objects.create(name="Synthetic stream organization")
    member = User.objects.create_user(
        email=f"{uuid4()}@example.invalid",
        password="Test-password-42",
        organization=org,
    )
    org_member, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=org,
        defaults={
            "role": "Member",
            "level": Level.MEMBER,
            "is_active": True,
            "deleted": False,
        },
    )
    workspace = Workspace.objects.create(
        name="Synthetic stream workspace", organization=org, created_by=member
    )
    ws_member = WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        role="workspace_member",
        level=Level.WORKSPACE_MEMBER,
    )
    return SimpleNamespace(
        org=org,
        member=member,
        org_member=org_member,
        ws_member=ws_member,
        request=SimpleNamespace(user=member, organization=org, workspace=workspace),
    )


@pytest.mark.parametrize("workspace_bound", [True, False])
def test_a_current_member_keeps_access(member_case, workspace_bound):
    c = member_case
    if not workspace_bound:
        c.request.workspace = None
    assert request_access_is_current(c.request, c.org.id)


@pytest.mark.parametrize(
    "change",
    [
        "removed-from-organization",
        "deleted-membership",
        "deactivated-user",
        "removed-from-workspace",
        "other-organization",
    ],
)
def test_access_is_not_current_once_the_membership_ends(member_case, change):
    c = member_case
    organization_id = c.org.id
    if change == "removed-from-organization":
        c.org_member.is_active = False
        c.org_member.save()
    elif change == "deleted-membership":
        c.org_member.deleted = True
        c.org_member.save()
    elif change == "deactivated-user":
        User.objects.filter(pk=c.member.pk).update(is_active=False)
    elif change == "removed-from-workspace":
        c.ws_member.is_active = False
        c.ws_member.save()
    else:
        organization_id = Organization.objects.create(name="Synthetic other").id
    assert not request_access_is_current(c.request, organization_id)


def test_an_open_stream_ends_within_one_interval_of_the_removal(member_case, clock):
    c = member_case
    source = Source(["header\n", "row 1\n", "row 2\n", "row 3\n"])
    chunks = stream_while_member(source, c.request, c.org)
    assert next(chunks) == "header\n"
    clock.advance(DEFAULT_RECHECK_SECONDS)
    assert next(chunks) == "row 1\n"

    OrganizationMembership.no_workspace_objects.filter(pk=c.org_member.pk).update(
        is_active=False
    )
    # The last check still holds until the interval has passed.
    assert next(chunks) == "row 2\n"
    clock.advance(DEFAULT_RECHECK_SECONDS)
    assert list(chunks) == []
    assert source.closed


def _admin_without_a_workspace(c):
    OrganizationMembership.no_workspace_objects.filter(pk=c.org_member.pk).update(
        role="Admin", level=Level.ADMIN
    )
    c.request.workspace = None


def test_an_org_wide_stream_ends_once_the_admin_is_moved_to_member(
    member_case, clock
):
    c = member_case
    _admin_without_a_workspace(c)
    source = Source(["header\n", "row 1\n", "row 2\n"])
    chunks = stream_while_member(source, c.request, c.org)
    assert next(chunks) == "header\n"

    OrganizationMembership.no_workspace_objects.filter(pk=c.org_member.pk).update(
        role="Member", level=Level.MEMBER
    )
    clock.advance(DEFAULT_RECHECK_SECONDS)
    assert list(chunks) == []
    assert source.closed


def test_an_org_wide_stream_continues_while_the_admin_stays(member_case, clock):
    c = member_case
    _admin_without_a_workspace(c)
    source = Source(["header\n", "row 1\n"])
    chunks = stream_while_member(source, c.request, c.org)
    assert next(chunks) == "header\n"
    clock.advance(DEFAULT_RECHECK_SECONDS)
    assert list(chunks) == ["row 1\n"]


def test_a_member_stream_without_a_workspace_keeps_the_membership_rule(member_case):
    c = member_case
    c.request.workspace = None
    assert request_access_is_current(c.request, c.org.id, every_workspace=False)


def test_an_asgi_response_sends_nothing_after_the_member_is_removed(
    member_case, settings
):
    """Under ASGI each chunk is read as it is sent, so the check runs mid-send."""
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    c = member_case
    source = Source([b"header\n", b"row 1\n", b"row 2\n"])
    response = IncrementalStreamingHttpResponse(
        stream_while_member(source, c.request, c.org)
    )

    def remove_member():
        OrganizationMembership.no_workspace_objects.filter(pk=c.org_member.pk).update(
            is_active=False
        )

    assert asgi_bodies(response, remove_member) == [b"header\n"]
    assert source.reads == 1
    assert source.closed


class AsyncSource:
    """Async chunks that count their reads and record whether they were closed."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.reads = 0
        self.closed = False

    async def __aiter__(self):
        try:
            for chunk in self.chunks:
                self.reads += 1
                yield chunk
        finally:
            self.closed = True


def _remove_member(c):
    def remove_member():
        OrganizationMembership.no_workspace_objects.filter(pk=c.org_member.pk).update(
            is_active=False
        )

    return remove_member


def test_an_async_stream_ends_with_its_line_after_the_member_is_removed(
    member_case, settings
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    c = member_case
    source = AsyncSource([b"header\n", b"row 1\n", b"row 2\n"])
    response = StreamingHttpResponse(
        astream_while_member(source, c.request, c.org, ended=b"# ended\n")
    )
    bodies = asgi_bodies(response, _remove_member(c))
    assert bodies == [b"header\n", b"# ended\n"]
    assert source.reads == 1
    assert source.closed


def test_an_async_stream_sends_every_chunk_while_the_member_stays(
    member_case, settings
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    c = member_case
    source = AsyncSource([b"header\n", b"row 1\n"])
    response = StreamingHttpResponse(astream_while_member(source, c.request, c.org))
    assert asgi_bodies(response, lambda: None) == [b"header\n", b"row 1\n"]
    assert source.closed


def test_an_asgi_response_sends_every_chunk_while_the_member_stays(
    member_case, settings
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    c = member_case
    response = IncrementalStreamingHttpResponse(
        stream_while_member(iter([b"header\n", b"row 1\n"]), c.request, c.org)
    )
    assert asgi_bodies(response, lambda: None) == [b"header\n", b"row 1\n"]
