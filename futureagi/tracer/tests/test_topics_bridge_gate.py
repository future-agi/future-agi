"""The server switch for the Topics explore reads: the self-hosted setting, the
hosted PostHog flag on the organization group, the cases that fail closed, and
the decorator that answers 404 while the switch is off.

PostHog is stubbed; nothing here reads the database.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status

from analytics.posthog_util import posthog_tracker
from tfc.utils.general_methods import GeneralMethods
from tracer.services.topics_bridge import gate
from tracer.services.topics_bridge.gate import topics_explore_gated


def _organization():
    return SimpleNamespace(pk=uuid.uuid4())


def _request(organization):
    return SimpleNamespace(organization=organization, user=None)


@pytest.fixture
def self_hosted(settings):
    settings.CLOUD_DEPLOYMENT = ""
    return settings


@pytest.fixture
def hosted(settings):
    settings.CLOUD_DEPLOYMENT = "DEV"
    # A hosted deployment ignores the setting, so it is on where it must not
    # matter.
    settings.TOPICS_EXPLORE = True
    return settings


@pytest.fixture
def asked(monkeypatch):
    """Records each flag call; answers with ``asked.answer``."""
    calls = SimpleNamespace(calls=[], answer=False)

    def flag(name, distinct_id, groups=None):
        calls.calls.append((name, groups))
        return calls.answer

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    return calls


class _View:
    """A stand-in for a bridge view: what the decorator needs and no more."""

    def __init__(self):
        self._gm = GeneralMethods()
        self.handled = []

    @topics_explore_gated
    def get(self, request, *args, **kwargs):
        self.handled.append(request)
        return "handled"


# ─── Self-hosted ─────────────────────────────────────────────────────────────
def test_the_setting_is_off_by_default(self_hosted, asked):
    asked.answer = True
    assert self_hosted.TOPICS_EXPLORE is False
    assert not gate.enabled_for(_organization())
    assert asked.calls == []


def test_self_hosted_follows_the_setting_and_never_asks_posthog(self_hosted, asked):
    asked.answer = True
    self_hosted.TOPICS_EXPLORE = False
    assert not gate.enabled_for(_organization())
    self_hosted.TOPICS_EXPLORE = True
    assert gate.enabled_for(_organization())
    assert asked.calls == []


def test_setting_off_answers_404_and_skips_the_handler(self_hosted, asked):
    self_hosted.TOPICS_EXPLORE = False
    view = _View()
    response = view.get(_request(_organization()))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert view.handled == []


def test_setting_on_lets_the_request_through(self_hosted):
    self_hosted.TOPICS_EXPLORE = True
    view = _View()
    request = _request(_organization())
    assert view.get(request) == "handled"
    assert view.handled == [request]


def test_a_view_without_its_own_helper_still_answers_404(self_hosted):
    self_hosted.TOPICS_EXPLORE = False

    class Bare:
        @topics_explore_gated
        def get(self, request):
            return "handled"

    response = Bare().get(_request(_organization()))
    assert response.status_code == status.HTTP_404_NOT_FOUND


# ─── Hosted ──────────────────────────────────────────────────────────────────
def test_hosted_reads_the_flag_on_the_organization_group(hosted, asked):
    organization = _organization()
    asked.answer = True
    assert gate.enabled_for(organization)
    assert asked.calls == [("topicsExplore", {"organization": str(organization.pk)})]


def test_hosted_on_lets_the_request_through(hosted, asked):
    asked.answer = True
    view = _View()
    assert view.get(_request(_organization())) == "handled"


@pytest.mark.parametrize("answer", [False, None], ids=["flag_off", "flag_missing"])
def test_hosted_with_the_flag_off_or_missing_fails_closed(hosted, asked, answer):
    asked.answer = answer
    view = _View()
    response = view.get(_request(_organization()))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert view.handled == []
    assert asked.calls


def test_hosted_fails_closed_when_posthog_raises(hosted, monkeypatch):
    raised = []

    def unreachable(*args, **kwargs):
        raised.append(True)
        raise RuntimeError("flag service unreachable")

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", unreachable)
    view = _View()
    response = view.get(_request(_organization()))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert view.handled == []
    # The setting is on, so only the failed flag check can explain the 404.
    assert raised == [True]


def test_hosted_fails_closed_without_a_posthog_client(hosted, monkeypatch):
    monkeypatch.setattr(posthog_tracker, "client", None)
    assert not gate.enabled_for(_organization())


# ─── No organization ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("deployment", ["", "DEV"], ids=["self_hosted", "hosted"])
def test_no_organization_fails_closed(settings, asked, deployment):
    settings.CLOUD_DEPLOYMENT = deployment
    settings.TOPICS_EXPLORE = True
    asked.answer = True
    assert not gate.enabled_for(None)
    view = _View()
    response = view.get(SimpleNamespace(user=None))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert view.handled == []
    assert asked.calls == []
