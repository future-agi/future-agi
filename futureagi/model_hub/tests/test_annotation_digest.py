"""Tests for the annotation digest emails (realtime + daily).

Covers:
- Skip-if-empty (no email when zero pending)
- Per-user 1-hour throttle on the realtime track
- Snooze respected (realtime paused; daily still fires)
- Unsubscribe respected (both tracks paused)
- Recipient filtering: annotators see assignments, managers see review queue
- Timezone window matching for the daily track
- HMAC unsubscribe token round-trip
- Overlapping runs send once (claim before send)
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationNotificationState,
    AnnotationQueue,
    AnnotationQueueAnnotator,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)

User = get_user_model()


def _make_project(organization, workspace, name="Digest Project"):
    from tracer.models.project import Project

    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _make_trace(project, name="t"):
    from tracer.models.trace import Trace

    return Trace.objects.create(
        name=name,
        project=project,
        input={"message": "hi"},
        output={"response": "ok"},
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def digest_org():
    return Organization.objects.create(name="Digest Org")


@pytest.fixture
def digest_user(digest_org):
    return User.objects.create_user(
        email="digest-annotator@example.com",
        password="pw",
        name="Digest Annotator",
        organization=digest_org,
    )


@pytest.fixture
def manager_user(digest_org):
    return User.objects.create_user(
        email="digest-manager@example.com",
        password="pw",
        name="Digest Manager",
        organization=digest_org,
    )


@pytest.fixture
def reviewer_user(digest_org):
    return User.objects.create_user(
        email="digest-reviewer@example.com",
        password="pw",
        name="Digest Reviewer",
        organization=digest_org,
    )


@pytest.fixture
def digest_workspace(digest_org, digest_user):
    return Workspace.objects.create(
        name="Digest WS", organization=digest_org, created_by=digest_user
    )


@pytest.fixture
def digest_project(digest_org, digest_workspace):
    return _make_project(digest_org, digest_workspace)


def _make_member(user, organization, workspace):
    """Active organization and workspace rows: digests only reach users who
    are still active members of the queue's organization and workspace."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return user


def _remove_member(user, organization):
    """Deactivate the rows the way member removal does; the account and the
    queue row stay."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(is_active=False)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace__organization=organization
    ).update(is_active=False)


@pytest.fixture
def digest_queue(
    digest_org, digest_workspace, digest_project, digest_user, manager_user
):
    _make_member(digest_user, digest_org, digest_workspace)
    _make_member(manager_user, digest_org, digest_workspace)
    queue = AnnotationQueue.objects.create(
        name="Digest Queue",
        organization=digest_org,
        workspace=digest_workspace,
        project=digest_project,
    )
    AnnotationQueueAnnotator.objects.create(
        queue=queue, user=digest_user, role=AnnotatorRole.ANNOTATOR.value
    )
    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=manager_user,
        role=AnnotatorRole.MANAGER.value,
        roles=[AnnotatorRole.MANAGER.value],
    )
    return queue


def _create_queue_item(queue, *, assigned_to, status, organization, project):
    trace = _make_trace(project)
    return QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.TRACE.value,
        organization=organization,
        trace=trace,
        assigned_to=assigned_to,
        status=status,
    )


# ---------------------------------------------------------------------------
# Realtime track
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRealtimeDigest:
    """Realtime digest = 15-min cron, throttled to 1/hour/user, delta-only."""

    def test_skip_if_empty(self, digest_user):
        """No pending items → no email, no state mutation."""
        from model_hub.utils.annotation_digest import _send_realtime_for_user

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(digest_user, timezone.now())

        assert sent is False
        mock_send.assert_not_called()
        assert not AnnotationNotificationState.objects.filter(
            user=digest_user, last_realtime_digest_at__isnull=False
        ).exists()

    def test_sends_email_with_assignment_bucket(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """User has pending items → email goes out and last_realtime_digest_at bumps."""
        from model_hub.utils.annotation_digest import _send_realtime_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(digest_user, timezone.now())

        assert sent is True
        assert mock_send.call_count == 1
        # Subject mentions the count.
        kwargs = mock_send.call_args.kwargs
        assert "1 new item" in kwargs["mail_subject"]
        # State was updated so the next tick skips this user.
        state = AnnotationNotificationState.objects.get(user=digest_user)
        assert state.last_realtime_digest_at is not None

    def test_throttle_blocks_second_send_within_hour(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """A user who got an email in the last hour is skipped on next tick."""
        from model_hub.utils.annotation_digest import (
            REALTIME_THROTTLE,
            _send_realtime_for_user,
        )

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )

        # Pretend we just sent one.
        state, _ = AnnotationNotificationState.objects.get_or_create(user=digest_user)
        state.last_realtime_digest_at = (
            timezone.now() - REALTIME_THROTTLE + timedelta(minutes=10)
        )
        state.save()

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(digest_user, timezone.now())

        assert sent is False
        mock_send.assert_not_called()

    def test_snooze_blocks_realtime_track(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        state, _ = AnnotationNotificationState.objects.get_or_create(user=digest_user)
        state.realtime_snoozed_until = timezone.now() + timedelta(days=3)
        state.save()

        from model_hub.utils.annotation_digest import _send_realtime_for_user

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(digest_user, timezone.now())

        assert sent is False
        mock_send.assert_not_called()

    def test_unsubscribe_blocks_realtime_track(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        state, _ = AnnotationNotificationState.objects.get_or_create(user=digest_user)
        state.digest_enabled = False
        state.save()

        from model_hub.utils.annotation_digest import _send_realtime_for_user

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(digest_user, timezone.now())

        assert sent is False
        mock_send.assert_not_called()

    def test_reviewer_bucket_includes_completed_items(
        self,
        digest_user,
        manager_user,
        digest_queue,
        digest_org,
        digest_project,
    ):
        """Manager role sees items with status=COMPLETED and reviewed_at=None."""
        # Item completed but not yet reviewed.
        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.COMPLETED.value,
            organization=digest_org,
            project=digest_project,
        )

        from model_hub.utils.annotation_digest import _send_realtime_for_user

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(manager_user, timezone.now())

        assert sent is True
        kwargs = mock_send.call_args.kwargs
        assert "pending review" in kwargs["mail_subject"]

    def test_reviewer_role_gets_pending_review_digest(
        self,
        digest_user,
        reviewer_user,
        digest_queue,
        digest_org,
        digest_project,
    ):
        """Explicit reviewer role sees completed items awaiting review."""
        _make_member(reviewer_user, digest_org, digest_queue.workspace)
        AnnotationQueueAnnotator.objects.create(
            queue=digest_queue,
            user=reviewer_user,
            role=AnnotatorRole.REVIEWER.value,
            roles=[AnnotatorRole.REVIEWER.value],
        )
        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.COMPLETED.value,
            organization=digest_org,
            project=digest_project,
        )

        from model_hub.utils.annotation_digest import _send_realtime_for_user

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(reviewer_user, timezone.now())

        assert sent is True
        kwargs = mock_send.call_args.kwargs
        assert "pending review" in kwargs["mail_subject"]


# ---------------------------------------------------------------------------
# Daily track
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestDailyDigest:
    """Daily digest fires per user-local hour; current-state snapshot."""

    def test_skip_when_local_hour_does_not_match(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        from model_hub.utils.annotation_digest import _send_daily_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        # User's preferred hour is 9, but force a "now" where their local
        # hour is 14 — should skip.
        digest_user.last_timezone = "UTC"
        digest_user.save()
        now = datetime(2026, 5, 15, 14, 0, tzinfo=UTC)

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_daily_for_user(digest_user, now)

        assert sent is False
        mock_send.assert_not_called()

    def test_fires_when_local_hour_matches(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        from model_hub.utils.annotation_digest import _send_daily_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        digest_user.last_timezone = "UTC"
        digest_user.save()
        now = datetime(2026, 5, 15, 9, 0, tzinfo=UTC)

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_daily_for_user(digest_user, now)

        assert sent is True
        mock_send.assert_called_once()

    def test_tz_local_hour_respects_user_timezone(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """User in LA (UTC-7/8) — daily fires at 9am LA, not 9am UTC."""
        from model_hub.utils.annotation_digest import _send_daily_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        digest_user.last_timezone = "America/Los_Angeles"
        digest_user.save()

        # 9am LA in summer (PDT, UTC-7) = 16:00 UTC. Should fire.
        now_summer = datetime(2026, 7, 15, 16, 0, tzinfo=UTC)
        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_daily_for_user(digest_user, now_summer)
        assert sent is True

        # 9am UTC = 2am LA. Should skip.
        digest_user.refresh_from_db()
        state = AnnotationNotificationState.objects.get(user=digest_user)
        state.last_daily_digest_at = None
        state.save()
        now_utc_morning = datetime(2026, 7, 15, 9, 0, tzinfo=UTC)
        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_daily_for_user(digest_user, now_utc_morning)
        assert sent is False
        mock_send.assert_not_called()

    def test_skip_if_empty_daily(self, digest_user):
        from model_hub.utils.annotation_digest import _send_daily_for_user

        digest_user.last_timezone = "UTC"
        digest_user.save()
        now = datetime(2026, 5, 15, 9, 0, tzinfo=UTC)

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_daily_for_user(digest_user, now)

        assert sent is False
        mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# Overlapping runs
# ---------------------------------------------------------------------------


def _stale_states(user, count=2):
    """State rows as each of ``count`` overlapping runs read them: all
    loaded before any run recorded its send."""
    AnnotationNotificationState.objects.get_or_create(user=user)
    return [AnnotationNotificationState.objects.get(user=user) for _ in range(count)]


@pytest.mark.django_db
class TestOverlappingRuns:
    def test_two_daily_ticks_at_once_send_one_email(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        from model_hub.utils import annotation_digest
        from model_hub.utils.annotation_digest import (
            send_annotation_daily_digest_tick,
        )

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        digest_user.last_timezone = "UTC"
        digest_user.save()
        tick_now = datetime(2026, 5, 15, 9, 0, tzinfo=UTC)  # default digest hour
        stale = _stale_states(digest_user)
        real_get_state = annotation_digest._get_state

        def get_state(user):
            # The tick also visits the queue's manager, who has nothing pending.
            return stale.pop(0) if user.pk == digest_user.pk else real_get_state(user)

        with (
            patch(
                "model_hub.utils.annotation_digest._get_state", side_effect=get_state
            ),
            patch("model_hub.utils.annotation_digest.email_helper") as mock_send,
            patch(
                "model_hub.utils.annotation_digest.timezone.now", return_value=tick_now
            ),
        ):
            first = send_annotation_daily_digest_tick()
            second = send_annotation_daily_digest_tick()

        assert mock_send.call_count == 1
        assert mock_send.call_args.kwargs["to_email_list"] == [digest_user.email]
        assert (first["sent"], second["sent"]) == (1, 0)
        state = AnnotationNotificationState.objects.get(user=digest_user)
        assert state.last_daily_digest_at is not None

    def test_two_realtime_runs_at_once_send_one_email(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        from model_hub.utils.annotation_digest import _send_realtime_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        stale = _stale_states(digest_user)
        now = timezone.now()

        with (
            patch(
                "model_hub.utils.annotation_digest._get_state",
                side_effect=lambda user: stale.pop(0),
            ),
            patch("model_hub.utils.annotation_digest.email_helper") as mock_send,
        ):
            sent = [_send_realtime_for_user(digest_user, now) for _ in range(2)]

        assert sent == [True, False]
        assert mock_send.call_count == 1

    def test_failed_send_releases_claim_for_next_tick(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        from model_hub.utils.annotation_digest import _send_daily_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        digest_user.last_timezone = "UTC"
        digest_user.save()
        now = datetime(2026, 5, 15, 9, 0, tzinfo=UTC)

        with patch(
            "model_hub.utils.annotation_digest.email_helper",
            side_effect=RuntimeError("mailgun down"),
        ):
            assert _send_daily_for_user(digest_user, now) is False
        state = AnnotationNotificationState.objects.get(user=digest_user)
        assert state.last_daily_digest_at is None

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            assert _send_daily_for_user(digest_user, now) is True
        mock_send.assert_called_once()

    def test_candidates_come_from_one_query_one_row_per_user(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """Review round 2: candidates are de-duplicated in PostgreSQL."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from model_hub.utils.annotation_digest import _digest_candidates

        for _ in range(3):
            _create_queue_item(
                digest_queue,
                assigned_to=digest_user,
                status=QueueItemStatus.PENDING.value,
                organization=digest_org,
                project=digest_project,
            )

        with CaptureQueriesContext(connection) as queries:
            users = list(_digest_candidates())

        assert len(queries) == 1
        assert [u.pk for u in users].count(digest_user.pk) == 1

    def test_failed_daily_send_retries_next_morning_not_next_hour(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """Review round 2: the hour filter runs before the claim, so a daily
        digest that failed at 09:00 goes out at 09:00 the next day."""
        from model_hub.utils.annotation_digest import _send_daily_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        digest_user.last_timezone = "UTC"
        digest_user.save()
        nine = datetime(2026, 5, 15, 9, 0, tzinfo=UTC)

        with patch(
            "model_hub.utils.annotation_digest.email_helper",
            side_effect=RuntimeError("mailgun down"),
        ):
            assert _send_daily_for_user(digest_user, nine) is False

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            assert _send_daily_for_user(digest_user, nine + timedelta(hours=1)) is False
            assert _send_daily_for_user(digest_user, nine + timedelta(days=1)) is True
        mock_send.assert_called_once()

    @pytest.mark.parametrize("track", ["daily", "realtime"])
    def test_digest_email_is_an_annotation_digest_email(
        self, digest_user, digest_queue, digest_org, digest_project, track
    ):
        """Review round 2: the category is checked at the real sender, with
        the real helper and template."""
        from urllib.parse import parse_qs, urlparse

        from django.core import mail

        from model_hub.utils.annotation_digest import (
            _send_daily_for_user,
            _send_realtime_for_user,
        )
        from tfc.utils import email_unsubscribe as eu

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        digest_user.last_timezone = "UTC"
        digest_user.save()
        mail.outbox = []
        if track == "daily":
            assert _send_daily_for_user(
                digest_user, datetime(2026, 5, 15, 9, 0, tzinfo=UTC)
            )
        else:
            assert _send_realtime_for_user(digest_user, timezone.now())

        (message,) = mail.outbox
        header = message.extra_headers["List-Unsubscribe"]
        token = parse_qs(urlparse(header.strip("<>")).query)["token"][0]
        link = eu.read_token(token)
        assert link.category == eu.ANNOTATION_DIGEST
        assert link.user_id == str(digest_user.pk)

    def test_suppressed_digest_does_not_throttle_the_next_one(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """Review round 2: a send that reached nobody (the user unsubscribed
        after this run read their state) releases its claim."""
        from model_hub.utils.annotation_digest import _send_realtime_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        now = timezone.now()

        with patch("model_hub.utils.annotation_digest.email_helper", return_value=0):
            assert _send_realtime_for_user(digest_user, now) is False

        state = AnnotationNotificationState.objects.get(user=digest_user)
        assert state.last_realtime_digest_at is None


# ---------------------------------------------------------------------------
# Members removed from the organization
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRemovedMemberGetsNoDigest:
    @pytest.mark.parametrize("track", ["daily", "realtime"])
    def test_removed_annotator_gets_no_digest(
        self, digest_user, digest_queue, digest_org, digest_project, track
    ):
        from model_hub.utils.annotation_digest import (
            _digest_candidates,
            _send_daily_for_user,
            _send_realtime_for_user,
        )

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        digest_user.last_timezone = "UTC"
        digest_user.save()
        nine = datetime(2026, 5, 15, 9, 0, tzinfo=UTC)

        _remove_member(digest_user, digest_org)
        digest_user.refresh_from_db()
        assert digest_user.is_active

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            if track == "daily":
                sent = _send_daily_for_user(digest_user, nine)
            else:
                sent = _send_realtime_for_user(digest_user, timezone.now())

        assert sent is False
        mock_send.assert_not_called()
        assert digest_user.pk not in {u.pk for u in _digest_candidates()}

    def test_removed_manager_gets_no_review_digest(
        self, digest_user, manager_user, digest_queue, digest_org, digest_project
    ):
        from model_hub.utils.annotation_digest import _send_realtime_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.COMPLETED.value,
            organization=digest_org,
            project=digest_project,
        )
        _remove_member(manager_user, digest_org)

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(manager_user, timezone.now())

        assert sent is False
        mock_send.assert_not_called()

    def test_member_removed_only_from_queue_loses_that_queue(
        self, digest_user, digest_queue, digest_org, digest_workspace, digest_project
    ):
        """The assignment stays after a queue removal; the daily reminder does not."""
        from model_hub.utils.annotation_digest import (
            _annotator_pending_by_queue,
            _send_daily_for_user,
        )

        other_queue = AnnotationQueue.objects.create(
            name="Other Digest Queue",
            organization=digest_org,
            workspace=digest_workspace,
        )
        AnnotationQueueAnnotator.objects.create(
            queue=other_queue, user=digest_user, role=AnnotatorRole.ANNOTATOR.value
        )
        for queue in (digest_queue, other_queue):
            _create_queue_item(
                queue,
                assigned_to=digest_user,
                status=QueueItemStatus.PENDING.value,
                organization=digest_org,
                project=digest_project,
            )
        assert set(_annotator_pending_by_queue(digest_user)) == {
            str(digest_queue.pk),
            str(other_queue.pk),
        }

        AnnotationQueueAnnotator.objects.filter(
            queue=digest_queue, user=digest_user
        ).update(deleted=True, deleted_at=timezone.now())
        assert QueueItem.objects.filter(
            queue=digest_queue, assigned_to=digest_user, deleted=False
        ).exists()

        assert set(_annotator_pending_by_queue(digest_user)) == {str(other_queue.pk)}
        digest_user.last_timezone = "UTC"
        tick = datetime(2026, 5, 15, 9, tzinfo=UTC)
        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_daily_for_user(digest_user, tick)

        assert sent is True
        buckets = mock_send.call_args.kwargs["template_data"]["annotator_buckets"]
        assert [bucket["queue_id"] for bucket in buckets] == [str(other_queue.pk)]

    def test_admin_removed_from_queue_still_gets_digest(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """Org admins can still submit on the queue, so the work is still theirs."""
        from accounts.models.organization_membership import OrganizationMembership
        from model_hub.utils.annotation_digest import _annotator_pending_by_queue
        from tfc.constants.levels import Level

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        OrganizationMembership.no_workspace_objects.filter(user=digest_user).update(
            level=Level.ADMIN, role="Admin"
        )
        AnnotationQueueAnnotator.objects.filter(
            queue=digest_queue, user=digest_user
        ).update(deleted=True, deleted_at=timezone.now())

        assert set(_annotator_pending_by_queue(digest_user)) == {str(digest_queue.pk)}

    def test_member_removed_only_from_workspace_gets_no_digest(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """Still in the organization, but no longer in the queue's workspace."""
        from accounts.models.workspace import WorkspaceMembership
        from model_hub.utils.annotation_digest import _send_realtime_for_user

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        WorkspaceMembership.no_workspace_objects.filter(
            user=digest_user, workspace=digest_queue.workspace
        ).update(is_active=False)

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(digest_user, timezone.now())

        assert sent is False
        mock_send.assert_not_called()

    def test_pending_invite_gets_no_digest(
        self, digest_org, digest_workspace, digest_queue, digest_project
    ):
        """An invited user whose memberships are not yet active."""
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import WorkspaceMembership
        from model_hub.utils.annotation_digest import _send_realtime_for_user

        invitee = User.objects.create_user(
            email="digest-invitee@example.com",
            password="pw",
            name="Digest Invitee",
            organization=digest_org,
        )
        _make_member(invitee, digest_org, digest_workspace)
        OrganizationMembership.no_workspace_objects.filter(user=invitee).update(
            is_active=False
        )
        WorkspaceMembership.no_workspace_objects.filter(user=invitee).update(
            is_active=False
        )
        AnnotationQueueAnnotator.objects.create(
            queue=digest_queue, user=invitee, role=AnnotatorRole.ANNOTATOR.value
        )
        _create_queue_item(
            digest_queue,
            assigned_to=invitee,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(invitee, timezone.now())

        assert sent is False
        mock_send.assert_not_called()

    def test_org_admin_without_workspace_row_still_gets_digest(
        self, digest_user, digest_queue, digest_org, digest_project
    ):
        """Admins reach every workspace through global access."""
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import WorkspaceMembership
        from model_hub.utils.annotation_digest import _send_realtime_for_user
        from tfc.constants.levels import Level

        _create_queue_item(
            digest_queue,
            assigned_to=digest_user,
            status=QueueItemStatus.PENDING.value,
            organization=digest_org,
            project=digest_project,
        )
        WorkspaceMembership.no_workspace_objects.filter(user=digest_user).delete()
        OrganizationMembership.no_workspace_objects.filter(user=digest_user).update(
            level=Level.ADMIN, role="Admin"
        )

        with patch("model_hub.utils.annotation_digest.email_helper") as mock_send:
            sent = _send_realtime_for_user(digest_user, timezone.now())

        assert sent is True
        mock_send.assert_called_once()


@pytest.mark.django_db
class TestRuleCompletionRecipients:
    def test_removed_creator_and_manager_not_emailed(
        self, digest_user, manager_user, digest_queue, digest_org
    ):
        from model_hub.models.annotation_queues import AutomationRule
        from model_hub.utils.annotation_queue_helpers import (
            _rule_completion_recipients,
        )

        rule = AutomationRule.objects.create(
            name="Digest rule",
            queue=digest_queue,
            source_type="trace",
            conditions={},
            organization=digest_org,
            created_by=digest_user,
        )
        # Control: both are emailed while they are members.
        assert set(_rule_completion_recipients(rule)) == {
            digest_user.email,
            manager_user.email,
        }

        _remove_member(digest_user, digest_org)
        _remove_member(manager_user, digest_org)

        assert _rule_completion_recipients(rule) == []
        assert (
            _rule_completion_recipients(rule, triggered_by_user_id=manager_user.id)
            == []
        )


# ---------------------------------------------------------------------------
# Unsubscribe token
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestUnsubscribeToken:
    def test_round_trip_valid_token(self, digest_user):
        from model_hub.utils.annotation_digest import (
            _unsubscribe_token,
            _verify_unsubscribe_token,
        )

        token = _unsubscribe_token(digest_user.id)
        assert _verify_unsubscribe_token(token) == str(digest_user.id)

    def test_invalid_token_returns_none(self):
        from model_hub.utils.annotation_digest import _verify_unsubscribe_token

        assert _verify_unsubscribe_token("not-a-token") is None
        assert _verify_unsubscribe_token("") is None
