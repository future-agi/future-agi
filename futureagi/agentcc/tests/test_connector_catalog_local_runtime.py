"""A vendor_local (stdio) provider on FutureAGI's hosted deployment says it
needs a local runtime and is not available on hosted; a self-hosted
deployment keeps the wording about running it from the operator's config.
Nothing else about any other provider changes. Pure: the plans are built from
the catalogue file alone, with no database."""

import dataclasses

import pytest

from agentcc.services import connector_catalog as catalog

HOSTED_REASON = "needs a local runtime; not available on hosted"
LOCAL_RUNTIME_APPS = {"aws", "klaviyo", "microsoft-azure", "paypal"}


def _comparable(plan):
    """A plan without its parts, an object each catalogue parse makes anew."""
    if isinstance(plan, catalog.Plan):
        return dataclasses.replace(plan, parts=None)  # type: ignore[arg-type]
    return plan


def _plans(monkeypatch, hosted):
    monkeypatch.setattr(catalog, "_on_hosted", lambda: hosted)
    # The plans are built once per catalogue file: build them again.
    monkeypatch.setattr(catalog, "_cache", None)
    bundle = catalog.load_bundle()
    return {
        (app_id, provider_id): _comparable(plan)
        for app_id, entry in bundle.apps.items()
        for provider_id, plan in entry.plans.items()
    }


def _kinds():
    return {
        key: record["kind"] for key, record in catalog.load_bundle().providers.items()
    }


def test_the_hosted_reason_is_exactly_the_agreed_words(monkeypatch):
    plans = _plans(monkeypatch, hosted=True)
    for app_id in LOCAL_RUNTIME_APPS:
        plan = plans[(app_id, "local")]
        assert isinstance(plan, catalog.Unavailable), app_id
        assert plan.code == catalog.KIND_NOT_SERVED, app_id
        assert plan.message == HOSTED_REASON, app_id


def test_every_vendor_local_provider_says_it_on_hosted(monkeypatch):
    plans = _plans(monkeypatch, hosted=True)
    local = [key for key, kind in _kinds().items() if kind == "vendor_local"]
    assert {app for app, _ in local} >= LOCAL_RUNTIME_APPS
    for key in local:
        if plans[key].code == catalog.SUNSET:
            continue  # a retired app says that it is retired
        assert plans[key].message == HOSTED_REASON, key


def test_self_hosted_keeps_the_operator_config_wording(monkeypatch):
    plans = _plans(monkeypatch, hosted=False)
    for app_id in LOCAL_RUNTIME_APPS:
        plan = plans[(app_id, "local")]
        assert plan.code == catalog.KIND_NOT_SERVED
        assert plan.message == (
            "a vendor_local provider is a stdio package, which runs only on "
            "the customer's own machine or from the operator's config"
        )


def test_no_other_provider_changes_between_hosted_and_self_hosted(monkeypatch):
    hosted = _plans(monkeypatch, hosted=True)
    self_hosted = _plans(monkeypatch, hosted=False)
    kinds = _kinds()
    assert hosted.keys() == self_hosted.keys()
    changed = {key for key in hosted if hosted[key] != self_hosted[key]}
    assert changed, "the hosted wording never applied"
    assert {kinds[key] for key in changed} == {"vendor_local"}
    for key in hosted:
        if kinds[key] != "vendor_local":
            assert hosted[key] == self_hosted[key], key


def test_the_machine_code_is_unchanged_and_still_coming_soon(monkeypatch):
    # The code is what puts the app in the coming-soon set (_NOT_BUILT).
    assert catalog.KIND_NOT_SERVED == "connector_kind_not_served"
    assert catalog.KIND_NOT_SERVED in catalog._NOT_BUILT
    plans = _plans(monkeypatch, hosted=True)
    assert plans[("aws", "local")].code in catalog._NOT_BUILT


def test_the_hosted_reason_promises_no_later_date():
    assert " yet" not in catalog._LOCAL_RUNTIME_HOSTED_MESSAGE
    assert catalog._LOCAL_RUNTIME_HOSTED_MESSAGE == HOSTED_REASON


@pytest.mark.parametrize(
    "profile,cloud,expected",
    [("hosted", "", True), ("", "", False), ("self-hosted", "", False)],
)
def test_hosted_follows_the_gateway_configuration_signal(
    monkeypatch, profile, cloud, expected
):
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", profile)
    monkeypatch.setenv("CLOUD_DEPLOYMENT", cloud)
    assert catalog._on_hosted() is expected
