"""The catalog's app card names how it signs in (``auth_kind``), whether this
org can use it now (``availability``), and carries its inline mark."""

import copy

import pytest

from agentcc.services import connector_catalog as catalog

AUTH_KINDS = {"api_key", "oauth_dcr", "oauth_client_needed", "none", None}
AVAILABILITY = {"connected", "available", "needs_setup", "coming_soon"}

MARK = (
    '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
    '<path fill="#5E6AD2" d="M1 1h22v22H1z"/></svg>'
)
SOURCE = {
    "url": "https://simpleicons.org/?q=linear",
    "license": "CC0-1.0",
    "version": "16.38.1",
    "fetchedAt": "2026-11-22",
}


def _expected_auth_kind(provider):
    """The card's rule, written out from the raw provider record."""
    auth = provider.get("auth") or {}
    kind = auth.get("kind")
    if kind in ("api_key", "basic", "service_account"):
        return "api_key"
    if kind == "mcp_oauth":
        return "oauth_dcr"
    if kind == "oauth2":
        registration = set((auth.get("oauth2") or {}).get("registration") or [])
        return "oauth_dcr" if registration & {"dcr", "cimd"} else "oauth_client_needed"
    if kind == "none":
        return "none"
    return None


def _records():
    bundle = catalog.load_bundle()
    for app_id, entry in bundle.apps.items():
        record = catalog._app_record(entry, [], org=None)
        if record is not None:
            yield bundle, app_id, entry, record


def test_every_listed_app_names_its_auth_kind_and_availability():
    seen = 0
    for _bundle, app_id, _entry, record in _records():
        assert record["auth_kind"] in AUTH_KINDS, app_id
        assert record["availability"] in AVAILABILITY, app_id
        seen += 1
    assert seen > 200


def test_the_auth_kind_follows_the_default_providers_record():
    bundle = catalog.load_bundle()
    counts = {}
    for _b, app_id, entry, record in _records():
        provider = bundle.providers.get((app_id, entry.default_provider))
        want = _expected_auth_kind(provider) if provider else None
        assert record["auth_kind"] == want, (app_id, entry.default_provider)
        counts[want] = counts.get(want, 0) + 1
    # The real catalog has every kind a key, a sign-in with registration and a
    # sign-in that needs a client of its own.
    assert {"api_key", "oauth_dcr", "oauth_client_needed"} <= set(counts)


@pytest.mark.parametrize(
    "app_id, kind",
    [
        ("bannerbear", "api_key"),
        ("linear", "oauth_dcr"),
        ("ahrefs", "oauth_dcr"),
        ("amplitude", "oauth_dcr"),
        ("asana", "oauth_client_needed"),
    ],
)
def test_known_apps_sign_in_as_their_record_says(app_id, kind):
    entry = catalog.load_bundle().apps[app_id]
    assert catalog._app_record(entry, [], org=None)["auth_kind"] == kind


def test_a_connected_app_is_connected_and_the_rest_are_available():
    bundle = catalog.load_bundle()
    entry = bundle.apps["bannerbear"]
    record = catalog._app_record(entry, [], org=None)
    assert record["availability"] == "available"
    server = {
        "server_id": "bannerbear",
        "catalog_ref": "bannerbear/api-key@1.1.0",
        "provider": "api-key",
        "version": "1.1.0",
        "credential_mode": "shared",
        "enabled": True,
        "connected": True,
        "virtual_server": None,
    }
    assert catalog._app_record(entry, [server], org=None)["availability"] == "connected"


def test_an_app_not_served_yet_is_coming_soon():
    soon = [r for _b, _a, _e, r in _records() if r.get("status") == "coming_soon"]
    assert soon
    assert {r["availability"] for r in soon} == {"coming_soon"}
    assert all(
        r["availability"] != "coming_soon"
        for _b, _a, _e, r in _records()
        if r.get("status") != "coming_soon"
    )


def _entry_with_icon(icon):
    bundle = catalog.load_bundle()
    entry = bundle.apps["linear"]
    record = copy.deepcopy(
        next(
            r
            for r in __import__("json").loads(catalog.BUNDLE_PATH.read_text())["apps"]
            if r["id"] == "linear"
        )
    )
    record["icon"] = icon
    return catalog._app_entry(record, entry.plans)


def test_an_inline_mark_reaches_the_card_with_its_source():
    entry = _entry_with_icon({"light": MARK, "color": "#5e6ad2", "source": SOURCE})
    assert entry.card["icon"] == {
        "light": MARK,
        "dark": MARK,
        "color": "#5e6ad2",
        "source": {
            "url": SOURCE["url"],
            "license": "CC0-1.0",
            "version": "16.38.1",
            "fetched_at": "2026-11-22",
        },
    }


def test_a_dark_mark_is_kept_and_a_missing_colour_is_null():
    dark = MARK.replace("#5E6AD2", "#FFFFFF")
    card = _entry_with_icon({"light": MARK, "dark": dark, "source": SOURCE}).card
    assert card["icon"]["dark"] == dark and card["icon"]["color"] is None


@pytest.mark.parametrize(
    "bad",
    [
        "https://cdn.example.com/linear.svg",
        MARK.replace("<path", "<script>alert(1)</script><path"),
        MARK.replace('d="M1', 'onload="x" d="M1'),
        MARK.replace("#5E6AD2", "url(#a)"),
        MARK.replace("<path", '<use href="#a"/><path'),
        MARK.replace(' viewBox="0 0 24 24"', ""),
        MARK.replace("<path", "<!-- x --><path"),
        MARK.replace("<path", "<foreignObject/><path"),
        MARK + MARK,
        "<svg " + "x" * 9000 + "</svg>",
        "",
    ],
)
def test_a_mark_that_is_not_plain_shapes_is_refused(bad):
    # Refused as the bundle is read: the app entry raises, the loader answers
    # the one "catalog unavailable".
    with pytest.raises(TypeError):
        _entry_with_icon({"light": bad, "source": SOURCE})


def test_a_bundle_with_such_a_mark_is_unavailable_as_a_whole():
    raw = __import__("json").loads(catalog.BUNDLE_PATH.read_text())
    for app in raw["apps"]:
        if app["id"] == "linear":
            app["icon"] = {"light": "https://x.example/a.svg", "source": SOURCE}
    with pytest.raises(catalog.CatalogUnavailable):
        catalog._parse_bundle(raw)


def test_a_dark_mark_is_judged_like_the_light_one():
    with pytest.raises(TypeError):
        _entry_with_icon(
            {
                "light": MARK,
                "dark": MARK.replace("<path", "<script/><path"),
                "source": SOURCE,
            }
        )
