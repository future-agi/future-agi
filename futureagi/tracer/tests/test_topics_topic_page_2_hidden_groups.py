"""A hidden topic's page breaks it down by group as it does while shown.

The split module leaves hidden topics out of a read over the whole lens
(Split view), but a read that asks for a topic by id, as the topic's own
page does, keeps it: Which groups on a hidden topic's page reads the same
cards it reads once the topic is shown again.
"""

from __future__ import annotations

import pytest
from django.core.cache import cache

from tracer.models.topics import TopicConfig, TopicConfigStatus, TopicStatus
from tracer.services.topics import split, topic_detail
from tracer.tests.test_topics_topic_page_1_detail_service import (
    add_facts,
    make_topic,
    read,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def config(observe_project):
    return TopicConfig.objects.create(
        project=observe_project, enabled=True, status=TopicConfigStatus.LIVE
    )


def seed_groups(project, topic):
    add_facts(
        project,
        topic,
        40,
        outcome="unresolved",
        attrs={"prompt_version": "v2.4", "plan_tier": "free"},
    )
    add_facts(
        project,
        topic,
        60,
        attrs={"prompt_version": "v2.3", "plan_tier": "team"},
    )


def test_a_hidden_topic_is_kept_only_where_it_is_asked_for(observe_project, config):
    refunds = make_topic(observe_project, "Refund status", status=TopicStatus.HIDDEN)
    tid = str(refunds.id)

    assert split._live_topics(observe_project, [tid]) == {}
    assert split._live_topics(observe_project, [tid], keep={tid}) == {tid: tid}


def test_a_hidden_topics_page_still_shows_which_groups(
    observe_project, config, monkeypatch
):
    refunds = make_topic(observe_project, "Refund status")
    seed_groups(observe_project, refunds)
    monkeypatch.setattr(
        topic_detail, "_optional", lambda name: split if name == "split" else None
    )
    cache.clear()
    shown = read(observe_project, refunds)
    assert shown["concentration"]

    refunds.status = TopicStatus.HIDDEN
    refunds.save(update_fields=["status"])
    cache.clear()
    hidden = read(observe_project, refunds)

    assert hidden["topic"]["hidden"] is True
    assert hidden["concentration"] == shown["concentration"]
    assert hidden["story"] == shown["story"]
