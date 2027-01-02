"""The Topics map switch (map_gate).

The map needs Topics itself. Then a self-hosted install follows the
``TOPICS_MAP`` setting and Future AGI Cloud the ``topicsMap`` PostHog flag for
the organization's group. Anything undecidable reads as off, and a map route
answers 404 while it is off.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView

from analytics.posthog_util import posthog_tracker
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation
from tracer.services.topics.map_gate import map_enabled, map_gated

preserve_capability_service = capability_testing.preserve_capability_service


@pytest.fixture(autouse=True)
def _open_source_by_default(preserve_capability_service):
    service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=None,
        cloud_plan_resolver=None,
    )


def _organization():
    org_id = uuid.uuid4()
    return SimpleNamespace(id=org_id, pk=org_id)


def _hosted(settings):
    service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        license_resolver=None,
        cloud_plan_resolver=None,
    )
    # Future AGI Cloud ignores both settings, so they are on where they must
    # not matter.
    settings.TOPICS_TAB = True
    settings.TOPICS_MAP = True


# ─── Self-hosted & Cloud ─────────────────────────────────────────────────────
@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize(
    "topics_tab, topics_map, on",
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (False, False, False),
    ],
)
def test_every_deployment_needs_both_settings_and_never_asks_posthog(
    settings, monkeypatch, hosted, topics_tab, topics_map, on
):
    if hosted:
        _hosted(settings)
    asked = []
    monkeypatch.setattr(
        posthog_tracker,
        "is_feature_enabled",
        lambda *args, **kwargs: asked.append(args) or (not on),
    )
    settings.TOPICS_TAB = topics_tab
    settings.TOPICS_MAP = topics_map
    assert map_enabled(_organization()) is on
    assert asked == []


def test_without_the_map_setting_it_defaults_to_on(settings):
    settings.TOPICS_TAB = True
    del settings.TOPICS_MAP
    assert map_enabled(_organization()) is True


@pytest.mark.parametrize("hosted", [False, True])
def test_no_organization_is_off(settings, monkeypatch, hosted):
    if hosted:
        _hosted(settings)
    else:
        settings.TOPICS_TAB = True
        settings.TOPICS_MAP = True
    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", lambda *_, **__: True)
    assert map_enabled(None) is False


# ─── map_gated ───────────────────────────────────────────────────────────────
class _MapView(APIView):
    permission_classes = [AllowAny]
    entered: list[str] = []

    @map_gated
    def get(self, request):
        self.entered.append("get")
        return Response({"read": True})


def _call(organization):
    _MapView.entered.clear()
    request = APIRequestFactory().get("/tracer/topics/map/")
    request.organization = organization
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True, pk=1))
    return _MapView.as_view()(request)


def test_a_map_route_answers_404_while_the_map_is_off(settings):
    settings.TOPICS_TAB = True
    settings.TOPICS_MAP = False
    refused = _call(_organization())
    assert refused.status_code == status.HTTP_404_NOT_FOUND
    assert _MapView.entered == []

    settings.TOPICS_MAP = True
    served = _call(_organization())
    assert served.status_code == status.HTTP_200_OK
    assert _MapView.entered == ["get"]


def test_a_map_route_answers_404_while_topics_is_off(settings):
    settings.TOPICS_TAB = False
    settings.TOPICS_MAP = True
    assert _call(_organization()).status_code == status.HTTP_404_NOT_FOUND
    assert _MapView.entered == []
