"""Test-only apps and providers are absent unless this process opts in."""

import json

import pytest

from agentcc.services import connector_catalog as catalog
from agentcc.tests import test_connector_catalog as fixtures

FLAG = "AGENTCC_ALLOW_TEST_CONNECTORS"
KEY = "staging-mock-key"
OAUTH = "staging-mock-oauth"

probe = fixtures.probe
pushes = fixtures.pushes


@pytest.fixture
def staging_bundle(tmp_path, monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    raw = json.loads(catalog.BUNDLE_PATH.read_bytes())
    apps = {app["id"]: app for app in raw["apps"]}
    providers = {(p["app"], p["id"]): p for p in raw["providers"]}
    key = providers["context7", "api-key"]
    oauth = providers["bitly", "mcp"]
    test = {"status": "test"}
    raw["apps"] = [
        apps["context7"],
        dict(apps["context7"], id=KEY, name="Mock key app (staging)", lifecycle=test),
        dict(apps["bitly"], id=OAUTH, name="Mock OAuth app (staging)", lifecycle=test),
    ]
    raw["providers"] = [
        key,
        dict(
            key,
            app=KEY,
            lifecycle=test,
            transport={
                **key["transport"],
                "url": "https://mcp.acme-docs.example.com/mcp",
            },
        ),
        dict(oauth, app=OAUTH, lifecycle=test),
        # An active provider inherits the app's test-only status, even for
        # lookups by stored catalog_ref outside the listing and add paths.
        dict(providers["clickup", "mcp"], app=OAUTH, id="discovery", version="1.0.0"),
        # An active app keeps its regular provider but not this test sibling.
        dict(key, id="test-key", lifecycle=test),
    ]
    raw["platforms"] = []
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(raw))
    monkeypatch.setattr(catalog, "BUNDLE_PATH", path)


@pytest.mark.parametrize(
    "flag", [None, "0", "true", ""], ids=["unset", "zero", "true", "empty"]
)
def test_only_exactly_one_admits_test_records(staging_bundle, user, monkeypatch, flag):
    if flag is not None:
        monkeypatch.setenv(FLAG, flag)
    bundle, cards = catalog.catalog_for_org(user.organization, user)
    assert [card["id"] for card in cards] == ["context7"]
    assert set(bundle.providers) == {("context7", "api-key")}
    assert [p["id"] for p in cards[0]["providers"]] == ["api-key"]
    with pytest.raises(catalog.ConnectorNotFound) as exc:
        catalog.app_for_org(user.organization, user, KEY)
    assert exc.value.code == catalog.APP_NOT_FOUND


def test_opt_in_lists_test_cards_and_allows_add(
    staging_bundle, user, monkeypatch, pushes
):
    monkeypatch.setenv(FLAG, "1")
    _, cards = catalog.catalog_for_org(user.organization, user)
    assert {card["id"] for card in cards} == {KEY, OAUTH, "context7"}
    for app_id in (KEY, OAUTH):
        card = catalog.app_for_org(user.organization, user, app_id)
        assert card["lifecycle"] == "test"
        assert card["default_provider"]
    added = catalog.add_connector(
        user.organization,
        KEY,
        provider_id=None,
        mode="agent",
        url_variables={},
        actor=user,
        credential=fixtures.SECRET,
    )
    assert added["server_id"] == KEY


@pytest.mark.parametrize(
    "app,provider,code",
    [
        (KEY, None, catalog.APP_NOT_FOUND),
        ("context7", "test-key", catalog.PROVIDER_NOT_FOUND),
    ],
)
def test_add_refuses_missing_app_or_provider(staging_bundle, user, app, provider, code):
    with pytest.raises(catalog.ConnectorNotFound) as exc:
        catalog.add_connector(
            user.organization,
            app,
            provider_id=provider,
            mode="agent",
            url_variables={},
            actor=user,
        )
    assert exc.value.code == code


def test_edit_refuses_test_only_app(staging_bundle, user):
    with pytest.raises(catalog.ConnectorNotFound) as exc:
        catalog.edit_part_values(user.organization, KEY, part_values={}, actor=user)
    assert exc.value.code == catalog.APP_NOT_FOUND


def test_cache_and_stored_ref_follow_the_flag_without_rewriting_bundle(
    staging_bundle, monkeypatch
):
    entry = {"catalog_ref": f"{OAUTH}/discovery@1.0.0"}
    monkeypatch.setenv(FLAG, "1")
    assert catalog.requested_scopes(entry) == ("read", "write")
    monkeypatch.delenv(FLAG)
    assert catalog.provider_record(entry) is None
    assert catalog.requested_scopes(entry) == ()
    monkeypatch.setenv(FLAG, "1")
    assert catalog.provider_record(entry)["app"] == OAUTH


@pytest.mark.parametrize(
    "path",
    [catalog.BUNDLE_PATH, fixtures.SCHEMA_DIR.parent / "dist" / "catalog.json"],
    ids=["django", "gateway"],
)
def test_shipped_bundle_contains_no_test_records(path):
    raw = json.loads(path.read_bytes())
    for records in (raw["apps"], raw["providers"]):
        assert not [r["id"] for r in records if r["lifecycle"]["status"] == "test"]


def test_a_repeated_provider_is_malformed_even_when_one_copy_is_hidden():
    raw = json.loads(catalog.BUNDLE_PATH.read_bytes())
    key = next(
        p for p in raw["providers"] if p["app"] == "context7" and p["id"] == "api-key"
    )
    raw["providers"] = [p for p in raw["providers"] if p["app"] == "context7"] + [
        dict(key, lifecycle={"status": "test"})
    ]
    raw["apps"] = [a for a in raw["apps"] if a["id"] == "context7"]
    raw["platforms"] = []
    for allow in (False, True):
        with pytest.raises(catalog.CatalogUnavailable):
            catalog._parse_bundle(raw, allow_test=allow)


# --- servers already saved from a test-only app, with the flag off -----------


def _saved(app, provider):
    return {
        "url": f"https://mcp.example.test/{app}",
        "catalog_ref": f"{app}/{provider}@1.0.0",
    }


def test_is_test_only_ref_follows_the_flag(staging_bundle, monkeypatch):
    refs = [
        _saved(KEY, "api-key"),
        _saved(OAUTH, "mcp"),
        _saved("context7", "test-key"),
    ]
    assert all(catalog.is_test_only_ref(ref) for ref in refs)
    assert not catalog.is_test_only_ref(_saved("context7", "api-key"))
    assert not catalog.is_test_only_ref({"url": "https://mcp.example.test/plain"})
    monkeypatch.setenv(FLAG, "1")
    assert not any(catalog.is_test_only_ref(ref) for ref in refs)


def test_a_saved_test_only_server_is_not_visible_with_the_flag_off(
    staging_bundle, settings, monkeypatch
):
    from agentcc import mcp_features

    settings.AGENTCC_MCP_CATALOG_ENABLED = True
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    for entry in (_saved(KEY, "api-key"), _saved(OAUTH, "mcp")):
        assert mcp_features.server_visible(entry) is False
    assert mcp_features.server_visible(_saved("context7", "api-key")) is True
    monkeypatch.setenv(FLAG, "1")
    for entry in (
        _saved(KEY, "api-key"),
        _saved(OAUTH, "mcp"),
        _saved("context7", "api-key"),
    ):
        assert mcp_features.server_visible(entry) is True


def _push_payload(monkeypatch, mcp):
    from types import SimpleNamespace

    from agentcc.services import config_push, mcp_credentials

    monkeypatch.setattr(
        mcp_credentials, "with_current_lifetimes", lambda org_id, section: section
    )
    monkeypatch.setattr(config_push, "_assemble_mcp_credentials", lambda org_id: {})
    return config_push._mcp_payload("org", SimpleNamespace(mcp=mcp))


def _saved_mcp():
    return {
        "enabled": True,
        "servers": {
            "context7": _saved("context7", "api-key"),
            KEY: _saved(KEY, "api-key"),
            OAUTH: _saved(OAUTH, "mcp"),
        },
        "virtual_servers": {
            KEY: {"members": [KEY]},
            OAUTH: {"members": [OAUTH]},
            "mixed": {"members": ["context7", KEY]},
            "live": {"members": ["context7"]},
        },
    }


def test_a_config_push_leaves_out_saved_test_only_servers_with_the_flag_off(
    staging_bundle, monkeypatch
):
    stored = _saved_mcp()
    payload = _push_payload(monkeypatch, stored)
    assert list(payload["servers"]) == ["context7"]
    assert payload["virtual_servers"] == {
        "mixed": {"members": ["context7"]},
        "live": {"members": ["context7"]},
    }
    assert stored == _saved_mcp(), "the stored section is never changed"


def test_a_config_push_is_unchanged_with_the_flag_on(staging_bundle, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    assert _push_payload(monkeypatch, _saved_mcp()) == _saved_mcp()
