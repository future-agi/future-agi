"""notify_observe_comment_mentions: after-commit mail to org members only."""

import uuid
from unittest import mock

import pytest
from django.core import mail

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.services import observe_comment_notifications as notifications
from tracer.tests.test_observe_comment_create import _member

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _empty_outbox():
    mail.outbox = []


def _notify(actor, mentioned_user_ids, workspace):
    notifications.notify_observe_comment_mentions(
        actor=actor,
        organization=actor.organization,
        workspace=workspace,
        mentioned_user_ids=mentioned_user_ids,
        comment_text="hello",
        context_name="Project",
        item_label="trace abc",
        item_url="https://app.example/trace/abc",
        notification_key="observe-comment-1",
    )


def test_self_mention_queues_nothing(
    user, workspace, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks() as callbacks:
        _notify(user, [user.id], workspace)

    assert callbacks == []


def test_mail_failure_is_logged_not_raised(
    user, workspace, django_capture_on_commit_callbacks
):
    ada = _member(user.organization, workspace, "Ada")

    with (
        mock.patch.object(
            notifications, "email_helper", side_effect=RuntimeError("smtp")
        ) as send,
        mock.patch.object(notifications.logger, "exception") as log_exception,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _notify(user, [ada.id], workspace)

    send.assert_called_once()
    log_exception.assert_called_once_with(
        "comment_mention_email_failed", notification_key="observe-comment-1"
    )
    assert mail.outbox == []


def test_mail_is_sent_off_the_request_thread(
    user, workspace, settings, django_capture_on_commit_callbacks
):
    ada = _member(user.organization, workspace, "Ada")
    settings.ANNOTATION_DISCUSSION_NOTIFICATIONS_ASYNC = True

    with (
        mock.patch.object(notifications, "email_helper") as send,
        mock.patch("model_hub.views.annotation_queues.threading.Thread") as thread_cls,
        mock.patch("model_hub.views.annotation_queues.connections") as conns,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            _notify(user, [ada.id], workspace)

        send.assert_not_called()
        assert thread_cls.call_args.kwargs["daemon"] is True
        assert thread_cls.return_value.start.call_count == 1

        # Run the thread body inline; the patched connections keep the
        # test's DB connection open.
        thread_cls.call_args.kwargs["target"]()

    conns.close_all.assert_called_once()
    send.assert_called_once()
    assert send.call_args.args[3] == [ada.email]


def test_user_outside_the_organization_gets_no_mail(
    user, workspace, django_capture_on_commit_callbacks
):
    ada = _member(user.organization, workspace, "Ada")
    other_org = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:6]}")
    outsider = User.objects.create_user(
        email=f"outsider-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        name="Outsider",
        organization=other_org,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=outsider,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )

    with django_capture_on_commit_callbacks(execute=True):
        _notify(user, [ada.id, outsider.id], workspace)

    assert [m.to for m in mail.outbox] == [[ada.email]]
