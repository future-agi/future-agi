"""Unit regression tests for C0861 PromptLabelEvent audit history."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib import admin

from accounts.models import User
from model_hub.models.prompt_label import (
    PromptLabelEvent,
    PromptLabelEventAction,
    PromptLabelEventActorKind,
)
from model_hub.services.prompt_actor import NO_PERSON, acting_as, events_suppressed
from model_hub.services.prompt_label import (
    CAUSE_CHANGE,
    _apply,
    label_event_actor_kind,
    record_label_changes,
)


def _make_user():
    user = User.__new__(User)
    user.pk = uuid.uuid4()
    user.id = user.pk
    user.email = f"{user.pk}@example.invalid"
    user.is_active = True
    user._state = SimpleNamespace(adding=False, db="default")
    return user


def _mock_through():
    through = MagicMock()
    through.objects.filter.return_value.exclude.return_value.delete.return_value = (0, {})
    through.objects.get_or_create.return_value = (MagicMock(), True)
    return through


def test_prompt_label_event_registered_in_admin_unconditionally():
    assert PromptLabelEvent in admin.site._registry
    event_admin = admin.site._registry[PromptLabelEvent]
    req = SimpleNamespace(resolver_match=SimpleNamespace(url_name="model_hub_promptlabelevent_changelist"))
    assert event_admin.has_add_permission(req) is False
    assert event_admin.has_change_permission(req) is False
    assert event_admin.has_delete_permission(req) is False


def test_apply_records_add_move_remove_independently_of_webhook_publishing():
    tpl = SimpleNamespace(id=uuid.uuid4())
    v1 = SimpleNamespace(id=uuid.uuid4(), template_version="v1")
    v2 = SimpleNamespace(id=uuid.uuid4(), template_version="v2")
    prod = SimpleNamespace(id=uuid.uuid4(), name="Production")
    canary = SimpleNamespace(id=uuid.uuid4(), name="Canary")
    staging = SimpleNamespace(id=uuid.uuid4(), name="Staging")

    user = _make_user()

    head_prod = MagicMock(label=prod, version_id=v1.id, revision=1)
    head_canary = MagicMock(label=canary, version_id=v2.id, revision=1)
    head_staging = MagicMock(label=staging, version_id=None, revision=0)
    heads = {
        str(prod.id): head_prod,
        str(canary.id): head_canary,
        str(staging.id): head_staging,
    }
    targets = {
        str(prod.id): (v2, CAUSE_CHANGE),      # move v1 -> v2
        str(canary.id): (None, CAUSE_CHANGE),  # remove from v2
        str(staging.id): (v2, CAUSE_CHANGE),   # add to v2
    }

    created_events: list[PromptLabelEvent] = []

    def capture_bulk_create(objs):
        items = list(objs)
        created_events.extend(items)
        return items

    version_map = {v1.id: v1, v2.id: v2}
    with (
        patch("model_hub.services.prompt_label._through", return_value=_mock_through()),
        patch(
            "model_hub.services.prompt_label.PromptVersion._base_manager.get",
            side_effect=lambda pk: version_map[pk],
        ),
        patch(
            "model_hub.services.prompt_label.PromptLabelEvent.objects.bulk_create",
            side_effect=capture_bulk_create,
        ),
        patch(
            "model_hub.services.prompt_label.prompt_events.publish_label_changes"
        ) as mock_publish,
        acting_as(user),
        events_suppressed("unit-test"),
    ):
        changes = _apply(tpl, heads, targets, publish=False)

    assert len(changes) == 3
    mock_publish.assert_not_called()

    summary = sorted(
        (e.action, e.version_id, e.label_id, e.moved_from_id, e.actor, e.actor_kind)
        for e in created_events
    )
    assert summary == sorted(
        [
            (PromptLabelEventAction.ADD, v2.id, staging.id, None, user, PromptLabelEventActorKind.USER),
            (PromptLabelEventAction.MOVE, v2.id, prod.id, v1.id, user, PromptLabelEventActorKind.USER),
            (PromptLabelEventAction.REMOVE, v2.id, canary.id, None, user, PromptLabelEventActorKind.USER),
        ]
    )


def test_apply_noop_records_no_audit_event_and_no_webhook():
    tpl = SimpleNamespace(id=uuid.uuid4())
    v2 = SimpleNamespace(id=uuid.uuid4(), template_version="v2")
    prod = SimpleNamespace(id=uuid.uuid4(), name="Production")
    head_prod = MagicMock(label=prod, version_id=v2.id, revision=2)

    with (
        patch("model_hub.services.prompt_label._through", return_value=_mock_through()),
        patch(
            "model_hub.services.prompt_label.PromptLabelEvent.objects.bulk_create"
        ) as mock_bulk,
        patch(
            "model_hub.services.prompt_label.prompt_events.publish_label_changes"
        ) as mock_publish,
    ):
        changes = _apply(tpl, {str(prod.id): head_prod}, {str(prod.id): (v2, CAUSE_CHANGE)}, publish=True)

    assert changes == []
    mock_bulk.assert_not_called()
    mock_publish.assert_not_called()


def test_apply_system_key_records_null_actor_and_system_key_kind():
    tpl = SimpleNamespace(id=uuid.uuid4())
    v1 = SimpleNamespace(id=uuid.uuid4(), template_version="v1")
    prod = SimpleNamespace(id=uuid.uuid4(), name="Production")
    head_prod = MagicMock(label=prod, version_id=None, revision=0)

    captured: list[PromptLabelEvent] = []
    with (
        patch("model_hub.services.prompt_label._through", return_value=_mock_through()),
        patch(
            "model_hub.services.prompt_label.PromptLabelEvent.objects.bulk_create",
            side_effect=lambda objs: captured.extend(objs) or captured,
        ),
        patch("model_hub.services.prompt_label.prompt_events.publish_label_changes"),
        acting_as(NO_PERSON, actor_kind=PromptLabelEventActorKind.SYSTEM_KEY),
    ):
        _apply(tpl, {str(prod.id): head_prod}, {str(prod.id): (v1, CAUSE_CHANGE)}, publish=True)

    assert len(captured) == 1
    assert captured[0].action == PromptLabelEventAction.ADD
    assert captured[0].actor is None
    assert captured[0].actor_kind == PromptLabelEventActorKind.SYSTEM_KEY


def test_record_label_changes_helper_maps_add_move_remove_and_noop():
    v1, v2 = uuid.uuid4(), uuid.uuid4()
    lbl_prod, lbl_canary, lbl_staging = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    user = _make_user()

    before = {(v1, lbl_prod), (v2, lbl_canary)}
    after = {(v2, lbl_prod), (v2, lbl_staging)}

    captured: list[PromptLabelEvent] = []
    with patch(
        "model_hub.services.prompt_label.PromptLabelEvent.objects.bulk_create",
        side_effect=lambda objs: captured.extend(objs) or captured,
    ):
        record_label_changes(before, after, user)
        # Repeat with no diff -> no additional rows.
        assert record_label_changes(after, after, user) == []

    summary = sorted(
        (e.action, e.version_id, e.label_id, e.moved_from_id, e.actor)
        for e in captured
    )
    assert summary == sorted(
        [
            (PromptLabelEventAction.ADD, v2, lbl_staging, None, user),
            (PromptLabelEventAction.MOVE, v2, lbl_prod, v1, user),
            (PromptLabelEventAction.REMOVE, v2, lbl_canary, None, user),
        ]
    )


def test_why_collector_reads_prompt_label_events():
    from tracer.services.why.collectors import prompt as why_prompt

    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=dt_timezone.utc)
    t1 = datetime(2026, 12, 10, 13, 0, tzinfo=dt_timezone.utc)
    move = SimpleNamespace(
        pk=uuid.uuid4(),
        at=t0,
        action=PromptLabelEventAction.MOVE,
        version_id=uuid.uuid4(),
        version=SimpleNamespace(template_version="v2"),
        label=SimpleNamespace(name="Production"),
    )
    remove = SimpleNamespace(
        pk=uuid.uuid4(),
        at=t0,
        action=PromptLabelEventAction.REMOVE,
        version_id=uuid.uuid4(),
        version=SimpleNamespace(template_version="v1"),
        label=SimpleNamespace(name="Staging"),
    )

    mock_qs = MagicMock()
    mock_qs.select_related.return_value = [move, remove]
    with patch.object(PromptLabelEvent.objects, "filter", return_value=mock_qs):
        events = why_prompt._label_moves({uuid.uuid4()}, t0, t1)

    assert len(events) == 2
    assert events[0]["label"] == "Production → v2"
    assert events[1]["label"] == "Staging removed from v1"


def test_label_event_actor_kind_helper():
    assert (
        label_event_actor_kind(SimpleNamespace(org_api_key=SimpleNamespace(type="system")))
        == PromptLabelEventActorKind.SYSTEM_KEY
    )
    assert (
        label_event_actor_kind(SimpleNamespace(org_api_key=SimpleNamespace(type="user")))
        == PromptLabelEventActorKind.USER
    )
    assert label_event_actor_kind(SimpleNamespace()) == PromptLabelEventActorKind.USER
