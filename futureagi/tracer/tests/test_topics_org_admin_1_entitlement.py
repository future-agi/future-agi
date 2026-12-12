"""Topics is entitled as part of Insights (CONTRACT Q2).

``check_ee_feature(EEFeature.TOPICS)`` passes on an Insights grant, and on a
grant that names Topics on its own. A refusal names Insights, so the upgrade
prompt offers it. A denial that only means the entitlement service couldn't
answer is raised as it is, never masked by the Topics grant. Every other
feature is checked exactly as before.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from temporalio.exceptions import ApplicationError

from tfc import ee_gating
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
from tfc.licensing.types import (
    DeploymentFlavor,
    DeploymentLocation,
    LicenseSnapshot,
    LicenseState,
    LicenseType,
)

preserve_capability_service = capability_testing.preserve_capability_service


@pytest.fixture(autouse=True)
def _restore_service(preserve_capability_service):
    yield


class _License:
    def __init__(self, features):
        self._snapshot = LicenseSnapshot(
            state=LicenseState.ACTIVE,
            license_type=LicenseType.PRODUCTION,
            license_id="lic_org_admin_1",
            band="enterprise",
            features=frozenset(features),
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )

    def get_snapshot(self):
        return self._snapshot


class _Plans:
    """A cloud plan resolver granting ``granted`` features; records asks."""

    def __init__(self, granted=(), broken=()):
        self.granted = set(granted)
        self.broken = set(broken)
        self.asked = []

    def has_feature(self, org_id, feature_id):
        self.asked.append((org_id, feature_id))
        if feature_id in self.broken:
            raise ConnectionError("plan service unreachable")
        return feature_id in self.granted

    def get_upgrade_cta(self, org_id, feature_id):
        return {"feature": feature_id}


def _licensed(*features):
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=_License(features),
        cloud_plan_resolver=None,
    )


def _hosted(plans):
    service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        license_resolver=None,
        cloud_plan_resolver=plans,
    )


def _org() -> str:
    return str(uuid.uuid4())


@pytest.mark.parametrize("activity", [False, True])
@pytest.mark.parametrize(
    "features", [("insights",), ("topics",), ("insights", "topics")]
)
def test_topics_passes_on_an_insights_or_a_topics_licence(features, activity):
    _licensed(*features)
    check_ee_feature(EEFeature.TOPICS, org_id=_org(), activity=activity)


def test_a_refusal_names_insights():
    _licensed("instant_eval")
    with pytest.raises(FeatureUnavailable) as refused:
        check_ee_feature(EEFeature.TOPICS, org_id=_org())
    assert refused.value.feature == "insights"


def test_an_activity_refusal_is_an_application_error_naming_insights():
    _licensed("instant_eval")
    with pytest.raises(ApplicationError) as refused:
        check_ee_feature(EEFeature.TOPICS, org_id=_org(), activity=True)
    details = refused.value.details or ()
    assert details and details[0]["feature_id"] == "insights"


def test_the_cloud_plan_is_asked_for_insights_first():
    org = _org()
    plans = _Plans(granted={"insights", "topics"})
    _hosted(plans)
    check_ee_feature(EEFeature.TOPICS, org_id=org)
    assert plans.asked == [(org, "insights")]


def test_a_plan_with_only_topics_still_passes_after_asking_both():
    org = _org()
    plans = _Plans(granted={"topics"})
    _hosted(plans)
    check_ee_feature(EEFeature.TOPICS, org_id=org)
    assert plans.asked == [(org, "insights"), (org, "topics")]


@pytest.mark.parametrize("activity", [False, True])
def test_a_plan_without_either_offers_the_insights_upgrade(activity):
    org = _org()
    plans = _Plans()
    _hosted(plans)
    expected = ApplicationError if activity else FeatureUnavailable
    with pytest.raises(expected) as refused:
        check_ee_feature(EEFeature.TOPICS, org_id=org, activity=activity)
    assert plans.asked == [(org, "insights"), (org, "topics")]
    if not activity:
        assert refused.value.feature == "insights"
        assert refused.value.upgrade_cta == {"feature": "insights"}


@pytest.mark.parametrize("activity", [False, True])
def test_an_unanswerable_insights_check_is_raised_and_topics_never_asked(
    monkeypatch, activity
):
    org = _org()
    plans = _Plans(granted={"topics"}, broken={"insights"})
    _hosted(plans)
    checked = []
    original = ee_gating._check_one

    def spy(feature_str, **kwargs):
        checked.append(feature_str)
        return original(feature_str, **kwargs)

    monkeypatch.setattr(ee_gating, "_check_one", spy)
    expected = ApplicationError if activity else FeatureUnavailable
    with pytest.raises(expected) as refused:
        check_ee_feature(EEFeature.TOPICS, org_id=org, activity=activity)
    assert checked == ["insights"]
    assert plans.asked == [(org, "insights")]
    assert "unavailable" in str(
        refused.value
    ).lower() or ee_gating._service_unavailable(refused.value)


@pytest.mark.parametrize("activity", [False, True])
def test_a_missing_organization_is_never_masked(activity):
    # Cloud needs the organization to read a plan: the resolver can't answer.
    _hosted(_Plans(granted={"topics"}))
    expected = ApplicationError if activity else FeatureUnavailable
    with pytest.raises(expected):
        check_ee_feature(EEFeature.TOPICS, org_id=None, activity=activity)


def test_insights_itself_is_checked_as_before():
    org = _org()
    plans = _Plans(granted={"topics"})
    _hosted(plans)
    with pytest.raises(FeatureUnavailable) as refused:
        check_ee_feature(EEFeature.INSIGHTS, org_id=org)
    assert refused.value.feature == "insights"
    assert plans.asked == [(org, "insights")]


def test_other_features_are_checked_as_before():
    org = _org()
    plans = _Plans(granted={"insights"})
    _hosted(plans)
    with pytest.raises(FeatureUnavailable) as refused:
        check_ee_feature(EEFeature.ERROR_FEED, org_id=org)
    assert refused.value.feature == "error_feed"
    assert plans.asked == [(org, "error_feed")]
    # A name outside the paid set is not gated at all.
    check_ee_feature("tracing", org_id=org)


def test_only_topics_is_granted_by_another_entitlement():
    assert ee_gating._GRANTED_BY == {"topics": "insights"}
