"""FutureAGI's platform client is admitted only for the Google pilot records.

A record that declares the platform source without being one of them, the
Microsoft pilots included, is not admitted a platform client: its grants stay
the organization's own. Synthetic records only; no client, secret or provider
is read.
"""

import copy

import pytest

from agentcc.services import connector_catalog as catalog
from agentcc.services import connector_k2 as k2

GOOGLE_APPS = (
    "gmail",
    "google-calendar",
    "google-docs",
    "google-drive",
    "google-sheets",
    "google-slides",
)
HELD_APPS = ("microsoft-outlook", "microsoft-teams")


def _entry(app_id, sources, monkeypatch):
    record = copy.deepcopy(catalog.load_bundle().providers[(app_id, k2.PROVIDER_ID)])
    record["auth"]["oauth2"]["clientSources"] = list(sources)
    monkeypatch.setattr(catalog, "provider_record", lambda entry: record)
    return {"catalog_ref": f"{app_id}/{k2.PROVIDER_ID}@{record['version']}"}


@pytest.mark.parametrize("app_id", HELD_APPS)
@pytest.mark.parametrize("sources", [["platform"], ["org", "platform"]])
def test_a_held_record_declaring_platform_is_not_admitted_a_platform_client(
    app_id, sources, monkeypatch
):
    assert not k2.admits_platform(_entry(app_id, sources, monkeypatch))


@pytest.mark.parametrize("app_id", GOOGLE_APPS)
@pytest.mark.parametrize("sources", [["platform"], ["org", "platform"]])
def test_a_google_pilot_record_declaring_platform_is_admitted_a_platform_client(
    app_id, sources, monkeypatch
):
    assert k2.admits_platform(_entry(app_id, sources, monkeypatch))


@pytest.mark.parametrize("app_id", GOOGLE_APPS)
def test_a_google_pilot_record_declaring_only_org_is_not_admitted_a_platform_client(
    app_id, monkeypatch
):
    assert not k2.admits_platform(_entry(app_id, ["org"], monkeypatch))
