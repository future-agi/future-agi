"""The Topics switch and licence.

Topics answers 404 while it is off for the caller's organization: the
``TOPICS_TAB`` setting on a self-hosted install, the ``topicsTab`` PostHog flag
on Future AGI Cloud. Which of the two applies follows the deployment location
the capability service resolved, as the entitlement checks do. Anything
undecidable reads as off. Before that, every Topics view needs the topics
entitlement and answers the shared 402 without it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView

from analytics.posthog_util import posthog_tracker
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.licensing.types import (
    DeploymentFlavor,
    DeploymentLocation,
    LicenseSnapshot,
    LicenseState,
    LicenseType,
)
from tfc.settings.settings import _topics_tab
from tracer.services.topics import gate
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired

preserve_capability_service = capability_testing.preserve_capability_service


@pytest.fixture(autouse=True)
def _open_source_by_default(preserve_capability_service):
    # Each test starts on a self-hosted open-source install and sets up the
    # deployment it needs; the capability service is restored afterwards.
    _oss()


def _organization():
    org_id = uuid.uuid4()
    return SimpleNamespace(id=org_id, pk=org_id)


def _self_hosted(settings, on):
    settings.TOPICS_TAB = on


def _hosted(settings, plans=None):
    service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        license_resolver=None,
        cloud_plan_resolver=plans,
    )
    # Future AGI Cloud ignores the setting, so it is on where it must not
    # matter.
    settings.TOPICS_TAB = True


class _Plans:
    """A cloud plan resolver that records what it is asked."""

    def __init__(self, granted):
        self.granted = granted
        self.asked = []

    def has_feature(self, org_id, feature_id):
        self.asked.append((org_id, feature_id))
        return self.granted

    def get_upgrade_cta(self, org_id, feature_id):
        return None


class _PlansFor(_Plans):
    """A cloud plan resolver that grants only the listed organization ids."""

    def has_feature(self, org_id, feature_id):
        self.asked.append((org_id, feature_id))
        return org_id in self.granted


class _Log:
    def __init__(self):
        self.exceptions = []

    def exception(self, event, **fields):
        self.exceptions.append(event)


# ─── The switch ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "environ, on",
    [
        ({}, False),
        ({"TOPICS_LIVE": "off"}, False),
        ({"TOPICS_LIVE": "yes"}, False),
        ({"TOPICS_LIVE": " On "}, True),
        ({"TOPICS_LIVE": "true"}, True),
        ({"TOPICS_LIVE": "1"}, True),
    ],
)
def test_the_setting_is_off_unless_switched_on(environ, on):
    assert _topics_tab(environ) is on


def test_self_hosted_without_the_setting_is_off(settings):
    del settings.TOPICS_TAB
    assert gate.enabled_for(_organization()) is False


def test_self_hosted_follows_the_setting(settings, monkeypatch):
    asked = []
    monkeypatch.setattr(
        posthog_tracker,
        "is_feature_enabled",
        lambda *args, **kwargs: asked.append(args) or False,
    )
    _self_hosted(settings, True)
    assert gate.enabled_for(_organization()) is True
    _self_hosted(settings, False)
    assert gate.enabled_for(_organization()) is False
    assert asked == []


def test_a_self_hosted_install_named_for_a_region_follows_its_setting(
    settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = "US"
    _enterprise("topics")
    asked = []
    monkeypatch.setattr(
        posthog_tracker,
        "is_feature_enabled",
        lambda *args, **kwargs: asked.append(args) or True,
    )
    _self_hosted(settings, True)
    assert gate.enabled_for(_organization()) is True
    _self_hosted(settings, False)
    assert gate.enabled_for(_organization()) is False
    assert asked == []


def test_hosted_follows_the_flag_for_the_organization_group(settings, monkeypatch):
    _hosted(settings)
    organization = _organization()
    asked = []

    def flag(name, distinct_id, groups=None):
        asked.append((name, groups))
        return groups == {"organization": str(organization.pk)}

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    assert gate.enabled_for(organization) is True
    assert gate.enabled_for(_organization()) is False
    assert [name for name, _ in asked] == ["topicsLive", "topicsLive"]


@pytest.mark.parametrize("answer", [False, None])
def test_hosted_is_off_when_the_flag_is(settings, monkeypatch, answer):
    _hosted(settings)
    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", lambda *_, **__: answer)
    assert gate.enabled_for(_organization()) is False


def test_hosted_is_off_and_logged_when_the_flag_call_fails(settings, monkeypatch):
    _hosted(settings)

    def unreachable(*args, **kwargs):
        raise RuntimeError("flag service unreachable")

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", unreachable)
    log = _Log()
    monkeypatch.setattr(gate, "logger", log)
    assert gate.enabled_for(_organization()) is False
    assert log.exceptions == ["topics_flag_unavailable"]


def test_hosted_is_off_without_posthog(settings, monkeypatch):
    _hosted(settings)
    monkeypatch.setattr(posthog_tracker, "client", None)
    assert gate.enabled_for(_organization()) is False


@pytest.mark.parametrize("mode", ["self_hosted", "hosted"])
def test_the_switch_is_off_without_an_organization(settings, monkeypatch, mode):
    if mode == "hosted":
        _hosted(settings)
    else:
        _self_hosted(settings, True)
    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", lambda *_, **__: True)
    assert gate.enabled_for(None) is False
    request = SimpleNamespace(user=SimpleNamespace(pk=1))
    assert gate.topics_enabled(request) is False


def test_a_request_reads_its_own_organization(settings, monkeypatch):
    _hosted(settings)
    organization = _organization()
    asked = []

    def flag(name, distinct_id, groups=None):
        asked.append((distinct_id, groups))
        return True

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    request = SimpleNamespace(organization=organization, user=SimpleNamespace(pk=7))
    assert gate.topics_enabled(request) is True
    assert asked == [(7, {"organization": str(organization.pk)})]


# ─── A Topics view ───────────────────────────────────────────────────────────
class _TopicsView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    entered: list[str] = []

    @topics_gated
    def get(self, request):
        self.entered.append("get")
        return Response({"read": True})

    @topics_gated
    def post(self, request):
        self.entered.append("post")
        return Response({"wrote": True})


class _License:
    def __init__(self, features):
        self._snapshot = LicenseSnapshot(
            state=LicenseState.ACTIVE,
            license_type=LicenseType.PRODUCTION,
            license_id="lic_topics",
            band="enterprise",
            features=frozenset(features),
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )

    def get_snapshot(self):
        return self._snapshot


def _oss():
    service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=None,
        cloud_plan_resolver=None,
    )


def _enterprise(*features):
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=_License(features),
        cloud_plan_resolver=None,
    )


def _call(method, organization=None, request_organization=None):
    _TopicsView.entered.clear()
    user = SimpleNamespace(
        is_authenticated=True, organization=organization or _organization()
    )
    request = getattr(APIRequestFactory(), method)("/tracer/topics/")
    if request_organization is not None:
        # Authentication resolves the organization a request acts in, which
        # can differ from the user's default one.
        request.organization = request_organization
    force_authenticate(request, user=user)
    return _TopicsView.as_view()(request)


@pytest.mark.parametrize(
    "configure, code",
    [
        (_oss, "EE_CODE_UNAVAILABLE"),
        (lambda: _enterprise("instant_eval"), "LICENSE_FEATURE_MISSING"),
    ],
    ids=["oss", "license-without-topics"],
)
@pytest.mark.parametrize("method", ["get", "post"])
def test_a_topics_view_answers_402_without_the_feature(
    settings, configure, code, method
):
    configure()
    # The switch is on, so only the licence can refuse.
    _self_hosted(settings, True)
    response = _call(method)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.data["code"] == code
    assert response.data["error"]["detail"]["feature"] == "insights"
    assert _TopicsView.entered == []


@pytest.mark.parametrize("method", ["get", "post"])
def test_a_licensed_topics_view_answers_404_until_topics_is_on(settings, method):
    _enterprise("topics")

    _self_hosted(settings, False)
    refused = _call(method)
    assert refused.status_code == status.HTTP_404_NOT_FOUND
    assert _TopicsView.entered == []

    _self_hosted(settings, True)
    served = _call(method)
    assert served.status_code == status.HTTP_200_OK
    assert _TopicsView.entered == [method]


@pytest.mark.parametrize(
    "granted, flag_on, expected",
    [
        (False, True, status.HTTP_402_PAYMENT_REQUIRED),
        (True, False, status.HTTP_404_NOT_FOUND),
        (True, True, status.HTTP_200_OK),
    ],
    ids=["plan-without-topics", "flag-off", "plan-and-flag"],
)
@pytest.mark.parametrize("method", ["get", "post"])
def test_a_hosted_topics_view_needs_the_plan_and_the_flag(
    settings, monkeypatch, granted, flag_on, expected, method
):
    plans = _Plans(granted)
    _hosted(settings, plans)
    organization = _organization()
    flags = []

    def flag(name, distinct_id, groups=None):
        flags.append((name, groups))
        return flag_on

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    response = _call(method, organization)

    assert response.status_code == expected
    assert plans.asked == [(str(organization.id), "insights")] + (
        [] if granted else [(str(organization.id), "topics")]
    )
    if expected == status.HTTP_402_PAYMENT_REQUIRED:
        assert response.data["code"] == "PLAN_FEATURE_MISSING"
        assert response.data["error"]["detail"]["feature"] == "insights"
        # The plan check comes first, so the flag is never asked.
        assert flags == []
    else:
        assert flags == [("topicsLive", {"organization": str(organization.pk)})]
    served = expected == status.HTTP_200_OK
    assert _TopicsView.entered == ([method] if served else [])


@pytest.mark.parametrize(
    "granted_to, expected",
    [
        ("default", status.HTTP_402_PAYMENT_REQUIRED),
        ("request", status.HTTP_200_OK),
    ],
    ids=["plan-on-default-organization", "plan-on-request-organization"],
)
@pytest.mark.parametrize("method", ["get", "post"])
def test_a_hosted_topics_view_checks_the_organization_the_request_acts_in(
    settings, monkeypatch, granted_to, expected, method
):
    default, selected = _organization(), _organization()
    granted = default if granted_to == "default" else selected
    # Only one organization has Topics on its plan.
    plans = _PlansFor({str(granted.id)})
    _hosted(settings, plans)
    flags = []

    def flag(name, distinct_id, groups=None):
        flags.append((name, groups))
        # The rollout is on only for the organization the request acts in.
        return groups == {"organization": str(selected.pk)}

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    response = _call(method, default, request_organization=selected)

    assert response.status_code == expected
    # The plan is read for the request's organization, never the user's default.
    assert plans.asked == [(str(selected.id), "insights")] + (
        [] if granted == selected else [(str(selected.id), "topics")]
    )
    if expected == status.HTTP_402_PAYMENT_REQUIRED:
        assert response.data["code"] == "PLAN_FEATURE_MISSING"
        assert response.data["error"]["detail"]["feature"] == "insights"
        assert flags == []
        assert _TopicsView.entered == []
    else:
        assert flags == [("topicsLive", {"organization": str(selected.pk)})]
        assert _TopicsView.entered == [method]
