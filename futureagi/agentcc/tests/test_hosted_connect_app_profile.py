"""Hosted connect: the app profile its own client shows a vendor.

An organization's backend sets its app's website, logo and terms and privacy
pages through the hosted connect settings (``PUT
/agentcc/hosted-connect-settings/`` with ``"app"``). They are stored as one
tagged object inside the settings row's ``return_origins`` array (no
migration), so every reader of the origins still sees only strings. The app's
client metadata (``app_client_metadata``) takes ``client_uri`` from the
website only, ``tos_uri`` and ``policy_uri`` from the pages, and ``logo_uri``
from the logo, served from the callback host under a signed URL that names
the logo's digest. Nothing here reaches a network; each test is one property.
"""

import base64
import re
import struct
import zlib
from urllib.parse import urlsplit

import pytest
from django.test import Client

from accounts.models import Organization
from agentcc.models.hosted_connect import AgentccHostedConnectSettings
from agentcc.services import gateway_client, hosted_connect
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CONSOLE,
    INTERNAL_SECRET,
    seed_config,
)
from agentcc.tests.test_hosted_connect_end_users import (
    PREVIEW_ENV,
    RETURN_ORIGIN,
    _key_client,
    _minted,
    _owner_org,
    _register_return_origin,
)

pytestmark = pytest.mark.django_db

SETTINGS = "/agentcc/hosted-connect-settings/"
API = "https://api.example.test"
APP = "Acme Travel"
WEBSITE = "https://acme-travel.example"
TERMS = "https://acme-travel.example/legal/terms"
PRIVACY = "https://acme-travel.example/legal/privacy?v=2"
INVALID = "app_profile_invalid"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data))
    )


def png(width=64, height=64, *, rgb=(0x5B, 0x3F, 0xD6), pad=0) -> bytes:
    """A synthetic, solid-colour RGB PNG. ``pad`` adds a text chunk of that
    many bytes, to grow the file without growing the image."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    chunks = [_chunk(b"IHDR", ihdr)]
    if pad:
        chunks.append(_chunk(b"tEXt", b"pad\x00" + b"x" * pad))
    chunks += [_chunk(b"IDAT", zlib.compress(rows)), _chunk(b"IEND", b"")]
    return hosted_connect.PNG_SIGNATURE + b"".join(chunks)


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


LOGO = png()


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch, organization):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    settings.FRONTEND_BASE_URL = "https://console.example.test"
    settings.BASE_URL = "https://backend.example.test"
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv(PREVIEW_ENV, "true")
    _register_return_origin(organization)
    Organization.objects.filter(pk=organization.pk).update(name=APP, display_name=APP)
    organization.refresh_from_db()


@pytest.fixture
def config(organization, user):
    return seed_config(organization)


@pytest.fixture
def backend(organization, user, config):
    return _key_client(organization, user)


def _full_profile():
    return {
        "website": WEBSITE,
        "logo_png": b64(LOGO),
        "terms_url": TERMS,
        "privacy_url": PRIVACY,
    }


def _raw(org):
    return AgentccHostedConnectSettings.objects.get(organization=org).return_origins


def _put(backend, body):
    return backend.put(SETTINGS, body, format="json")


# --- The app profile's URLs -------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        WEBSITE,
        TERMS,
        PRIVACY,
        "https://acme-travel.example/",
        "https://www.acme-travel.example:8443/a%20b/(c)?x=1&y=2",
        "https://xn--acm-travel-x9a.example",
    ],
)
def test_an_app_url_on_a_public_host_is_kept_as_given(url):
    assert hosted_connect.app_url_of(url) == url


def test_an_app_urls_host_is_lowercased_and_nothing_else():
    assert (
        hosted_connect.app_url_of("https://Acme-Travel.EXAMPLE/Terms?Q=A")
        == "https://acme-travel.example/Terms?Q=A"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://acme-travel.example",
        "acme-travel.example",
        "//acme-travel.example",
        "javascript:alert(1)",
        "data:text/html,hi",
        "https://user@acme-travel.example",
        "https://user:pw@acme-travel.example",
        "https://acme-travel.example/#top",
        "https://acme-travel.example/a b",
        "https://acme-travel.example/\\",
        'https://acme-travel.example/"x"',
        "https://acme-travel.example/<x>",
        "https://acmé-travel.example",
        "https://acme-travel.example/\n",
        "https://acme-travel.example:0",
        "https://acme-travel.example:0443",
        "https://acme-travel.example:",
        "https://acme-travel.example:99999",
        "https://acme-travel.example.",
        "https://" + "a" * 2040 + ".example",
        "https://acme-travel.example/" + "a" * 2048,
        "",
        None,
        42,
    ],
)
def test_an_app_url_that_is_not_an_absolute_https_url_is_refused(url):
    assert hosted_connect.app_url_of(url) is None


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST",
        "app.localhost",
        "intranet",
        "127.0.0.1",
        "10.1.2.3",
        "169.254.169.254",
        "2130706433",
        "0x7f000001",
        "0x7f.0.0.1",
        "127.1",
        "[::1]",
        "[fe80::1]",
        "1.2.3.4.5",
    ],
)
def test_an_app_url_on_localhost_or_an_ip_address_is_refused(host):
    assert hosted_connect.app_url_of(f"https://{host}/") is None


@pytest.mark.parametrize(
    "host",
    [
        "api.example.test",  # the callback's
        "app.example.test",  # the console connect URL's
        "console.example.test",  # the console's
        "backend.example.test",  # the API's
        "eu.api.example.test",  # a name under one of them
        "API.example.test",
    ],
)
def test_an_app_url_on_the_deployments_own_host_is_refused(host):
    assert hosted_connect.app_url_of(f"https://{host}/acme") is None


def test_a_sibling_of_the_deployments_host_is_not_its_own():
    assert hosted_connect.app_url_of("https://example.test/acme") is not None


# --- The app profile's logo -------------------------------------------------------


@pytest.mark.parametrize("side", [16, 64, 1024])
def test_a_png_logo_in_the_size_bounds_is_taken(side):
    raw = png(side, side)
    assert hosted_connect.logo_png_of(b64(raw)) == raw


def test_a_logo_may_come_as_a_png_data_url():
    assert hosted_connect.logo_png_of("data:image/png;base64," + b64(LOGO)) == LOGO


def test_a_logo_of_exactly_64_kib_is_taken_and_one_byte_more_is_not():
    base = len(png(16, 16, pad=0)) + 12 + len(b"pad\x00")
    exact = png(16, 16, pad=hosted_connect.MAX_LOGO_BYTES - base)
    assert len(exact) == hosted_connect.MAX_LOGO_BYTES
    assert hosted_connect.logo_png_of(b64(exact)) == exact
    over = png(16, 16, pad=hosted_connect.MAX_LOGO_BYTES - base + 1)
    assert hosted_connect.logo_png_of(b64(over)) is None


def _bad_crc(raw):
    return raw[:29] + bytes([raw[29] ^ 0xFF]) + raw[30:]


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(b64(png(15, 64)), id="too-narrow"),
        pytest.param(b64(png(64, 15)), id="too-short"),
        pytest.param(b64(png(1025, 16)), id="too-wide"),
        pytest.param(b64(png(16, 1025)), id="too-tall"),
        pytest.param(b64(b"\xff\xd8\xff\xe0" + b"\x00" * 60), id="jpeg"),
        pytest.param(b64(b"GIF89a" + b"\x00" * 60), id="gif"),
        pytest.param(b64(b'<svg xmlns="http://www.w3.org/2000/svg"/>'), id="svg"),
        pytest.param(b64(hosted_connect.PNG_SIGNATURE), id="signature-only"),
        pytest.param(b64(LOGO[:-12]), id="no-iend"),
        pytest.param(b64(LOGO + b"<script>alert(1)</script>"), id="trailing-bytes"),
        pytest.param(b64(LOGO + _chunk(b"tEXt", b"after")), id="chunk-after-iend"),
        pytest.param(b64(_bad_crc(LOGO)), id="bad-ihdr-crc"),
        pytest.param(
            b64(
                hosted_connect.PNG_SIGNATURE
                + _chunk(b"tEXt", b"first")
                + LOGO[len(hosted_connect.PNG_SIGNATURE) :]
            ),
            id="ihdr-not-first",
        ),
        pytest.param(
            b64(
                LOGO[:33]
                + _chunk(b"IHDR", struct.pack(">IIBBBBB", 2048, 2048, 8, 2, 0, 0, 0))
                + LOGO[33:]
            ),
            id="second-ihdr",
        ),
        pytest.param("not base64!", id="not-base64"),
        pytest.param(b64(LOGO)[:-3], id="truncated-base64"),
        pytest.param("data:image/svg+xml;base64," + b64(LOGO), id="svg-data-url"),
        pytest.param("", id="empty"),
        pytest.param(None, id="null"),
        pytest.param(42, id="number"),
    ],
)
def test_a_logo_that_is_not_one_whole_png_in_bounds_is_refused(value):
    assert hosted_connect.logo_png_of(value) is None


def test_an_oversized_logo_is_refused_before_it_is_decoded():
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            hosted_connect.base64,
            "b64decode",
            lambda *a, **k: pytest.fail("decoded"),
        )
        assert hosted_connect.logo_png_of("A" * (100 * 1024)) is None


# --- The settings API -------------------------------------------------------------


def test_the_settings_take_and_show_the_app_profile(organization, backend):
    response = _put(
        backend, {"return_origins": [RETURN_ORIGIN], "app": _full_profile()}
    )

    assert response.status_code == 200, response.content
    expected = {
        "return_origins": [RETURN_ORIGIN],
        "app": {
            "website": WEBSITE,
            "terms_url": TERMS,
            "privacy_url": PRIVACY,
            "has_logo": True,
        },
    }
    assert response.json()["result"] == expected
    read = backend.get(SETTINGS)
    assert read.status_code == 200
    assert read.json()["result"] == expected
    assert read["Cache-Control"] == "no-store"
    assert b64(LOGO) not in read.content.decode()
    assert hosted_connect.app_profile(organization) == {
        "website": WEBSITE,
        "terms_url": TERMS,
        "privacy_url": PRIVACY,
        "logo_png": LOGO,
    }


def test_settings_with_no_profile_show_an_empty_app(organization, backend):
    read = backend.get(SETTINGS).json()["result"]
    assert read == {
        "return_origins": [RETURN_ORIGIN],
        "app": {
            "website": None,
            "terms_url": None,
            "privacy_url": None,
            "has_logo": False,
        },
    }


def test_the_profile_is_one_tagged_object_beside_the_origins(organization, backend):
    _put(backend, {"return_origins": [RETURN_ORIGIN], "app": _full_profile()})

    raw = _raw(organization)
    assert raw[0] == RETURN_ORIGIN
    (profile,) = [e for e in raw if not isinstance(e, str)]
    assert profile["kind"] == "app_profile"
    assert profile["website"] == WEBSITE
    assert base64.b64decode(profile["logo_png"]) == LOGO
    assert hosted_connect.return_origins(organization) == [RETURN_ORIGIN]
    assert hosted_connect.return_origins(organization.pk) == [RETURN_ORIGIN]


def test_every_app_key_is_optional(organization, backend):
    response = _put(
        backend, {"return_origins": [RETURN_ORIGIN], "app": {"website": WEBSITE}}
    )

    assert response.status_code == 200, response.content
    assert response.json()["result"]["app"] == {
        "website": WEBSITE,
        "terms_url": None,
        "privacy_url": None,
        "has_logo": False,
    }


def test_a_put_with_no_app_keeps_the_stored_profile(organization, backend):
    _put(backend, {"return_origins": [RETURN_ORIGIN], "app": _full_profile()})

    response = _put(backend, {"return_origins": ["https://other.customer.example"]})

    assert response.status_code == 200
    assert response.json()["result"]["app"]["website"] == WEBSITE
    assert response.json()["result"]["app"]["has_logo"] is True
    assert hosted_connect.return_origins(organization) == [
        "https://other.customer.example"
    ]


@pytest.mark.parametrize("cleared", [None, {}])
def test_a_null_or_empty_app_clears_the_profile(organization, backend, cleared):
    _put(backend, {"return_origins": [RETURN_ORIGIN], "app": _full_profile()})

    response = _put(backend, {"return_origins": [RETURN_ORIGIN], "app": cleared})

    assert response.status_code == 200
    assert response.json()["result"]["app"]["has_logo"] is False
    assert response.json()["result"]["app"]["website"] is None
    assert _raw(organization) == [RETURN_ORIGIN]
    assert hosted_connect.app_profile(organization) == {}


def test_an_app_replaces_the_whole_stored_profile(organization, backend):
    _put(backend, {"return_origins": [RETURN_ORIGIN], "app": _full_profile()})

    _put(backend, {"return_origins": [RETURN_ORIGIN], "app": {"terms_url": TERMS}})

    assert hosted_connect.app_profile(organization) == {"terms_url": TERMS}


def test_a_null_or_empty_key_is_not_set(organization, backend):
    response = _put(
        backend,
        {
            "return_origins": [RETURN_ORIGIN],
            "app": {"website": WEBSITE, "terms_url": None, "logo_png": ""},
        },
    )
    assert response.status_code == 200, response.content
    assert hosted_connect.app_profile(organization) == {"website": WEBSITE}


def test_a_data_url_logo_is_stored_as_plain_base64(organization, backend):
    response = _put(
        backend,
        {
            "return_origins": [RETURN_ORIGIN],
            "app": {"logo_png": "data:image/png;base64," + b64(LOGO)},
        },
    )
    assert response.status_code == 200, response.content
    (profile,) = [e for e in _raw(organization) if isinstance(e, dict)]
    assert profile["logo_png"] == b64(LOGO)


@pytest.mark.parametrize(
    "app",
    [
        {"website": "http://acme-travel.example"},
        {"website": "https://localhost"},
        {"website": "https://127.0.0.1"},
        {"website": "https://api.example.test"},
        {"website": "https://app.example.test"},
        {"website": "https://acme-travel.example/#x"},
        {"terms_url": "https://user@acme-travel.example/terms"},
        {"privacy_url": "https://acme-travel.example/" + "p" * 2048},
        {"logo_png": b64(png(8, 8))},
        {"logo_png": b64(png(16, 16, pad=70 * 1024))},
        {"logo_png": "bm90IGEgcG5n"},
    ],
)
def test_an_invalid_profile_is_refused_and_nothing_is_stored(
    organization, backend, app
):
    _put(backend, {"return_origins": [RETURN_ORIGIN], "app": _full_profile()})
    before = _raw(organization)

    response = _put(
        backend, {"return_origins": ["https://other.customer.example"], "app": app}
    )

    assert response.status_code == 400, response.content
    assert response.json()["code"] == INVALID
    assert _raw(organization) == before


def test_an_unknown_app_key_is_refused(organization, backend):
    response = _put(
        backend,
        {"return_origins": [RETURN_ORIGIN], "app": {"website": WEBSITE, "x": 1}},
    )
    assert response.status_code == 400
    assert "Unknown field" in response.content.decode()
    assert _raw(organization) == [RETURN_ORIGIN]


def test_an_unknown_top_level_key_is_still_refused(organization, backend):
    response = _put(
        backend,
        {"return_origins": [RETURN_ORIGIN], "website": WEBSITE},
    )
    assert response.status_code == 400
    assert "Unknown field" in response.content.decode()
    assert _raw(organization) == [RETURN_ORIGIN]


@pytest.mark.parametrize(
    "app",
    ["https://acme-travel.example", ["x"], 1, {"website": 1}, {"logo_png": [1]}],
)
def test_an_app_that_is_not_an_object_of_strings_is_refused(organization, backend, app):
    response = _put(backend, {"return_origins": [RETURN_ORIGIN], "app": app})
    assert response.status_code == 400
    assert _raw(organization) == [RETURN_ORIGIN]


def test_a_bad_origin_stores_no_profile_either(organization, backend):
    response = _put(
        backend, {"return_origins": ["http://a.example"], "app": _full_profile()}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "return_origin_invalid"
    assert _raw(organization) == [RETURN_ORIGIN]


def test_the_profile_is_the_keys_orgs_only(organization, backend):
    other, _ = _owner_org()
    _put(backend, {"return_origins": [RETURN_ORIGIN], "app": _full_profile()})
    assert hosted_connect.app_profile(other) == {}


def test_the_settings_route_with_an_app_does_not_exist_with_the_preview_off(
    organization, backend, monkeypatch
):
    monkeypatch.setenv(PREVIEW_ENV, "false")
    response = _put(backend, {"return_origins": [], "app": _full_profile()})
    assert response.status_code == 404
    assert _raw(organization) == [RETURN_ORIGIN]


# --- Origins and profile keep each other -----------------------------------------


def test_setting_the_origins_keeps_the_profile(organization):
    hosted_connect.set_app_profile(organization, _full_profile())

    hosted_connect.set_return_origins(
        organization, ["https://a.example", "https://b.example"]
    )

    assert hosted_connect.return_origins(organization) == [
        "https://a.example",
        "https://b.example",
    ]
    assert hosted_connect.app_profile(organization)["website"] == WEBSITE
    assert hosted_connect.app_profile(organization)["logo_png"] == LOGO


def test_setting_the_profile_keeps_the_origins(organization):
    hosted_connect.set_return_origins(organization, ["https://a.example"])

    hosted_connect.set_app_profile(organization, {"website": WEBSITE})
    hosted_connect.set_app_profile(organization, {"privacy_url": PRIVACY})

    assert hosted_connect.return_origins(organization) == ["https://a.example"]
    assert hosted_connect.app_profile(organization) == {"privacy_url": PRIVACY}
    assert len([e for e in _raw(organization) if isinstance(e, dict)]) == 1


def test_clearing_the_origins_keeps_the_profile(organization):
    hosted_connect.set_app_profile(organization, {"website": WEBSITE})
    hosted_connect.set_return_origins(organization, [])
    assert hosted_connect.return_origins(organization) == []
    assert hosted_connect.app_profile(organization) == {"website": WEBSITE}


def test_a_profile_can_be_set_before_any_settings_row(organization):
    AgentccHostedConnectSettings.objects.filter(organization=organization).delete()
    hosted_connect.set_app_profile(organization, {"website": WEBSITE})
    assert hosted_connect.return_origins(organization) == []
    assert hosted_connect.app_profile(organization) == {"website": WEBSITE}


def test_the_return_origins_read_only_strings(organization):
    _register_return_origin(
        organization,
        origins=(RETURN_ORIGIN, {"kind": "app_profile", "website": WEBSITE}, 7),
    )
    assert hosted_connect.return_origins(organization) == [RETURN_ORIGIN]


def test_a_link_still_mints_and_returns_with_a_profile_stored(organization, backend):
    hosted_connect.set_app_profile(organization, _full_profile())
    minted = _minted(backend)
    assert minted["url"].startswith(API + "/agentcc/hosted-connect/")


def test_a_stored_url_that_no_longer_passes_is_dropped_on_read(organization):
    _register_return_origin(
        organization,
        origins=(
            RETURN_ORIGIN,
            {
                "kind": "app_profile",
                "website": "https://api.example.test",
                "terms_url": "http://acme-travel.example/terms",
                "privacy_url": PRIVACY,
                "logo_png": "garbage",
            },
        ),
    )
    assert hosted_connect.app_profile(organization) == {"privacy_url": PRIVACY}


# --- The app's client metadata ----------------------------------------------------


def test_the_metadata_names_the_apps_website_logo_terms_and_privacy(organization):
    hosted_connect.set_app_profile(organization, _full_profile())

    metadata = connect.app_client_metadata(organization, ("mcp",))

    assert metadata["client_uri"] == WEBSITE
    assert metadata["tos_uri"] == TERMS
    assert metadata["policy_uri"] == PRIVACY
    assert metadata["logo_uri"] == connect.app_logo_url(organization)
    assert re.fullmatch(
        re.escape(API) + r"/connect/app-logo/[^/]+\.png", metadata["logo_uri"]
    )


def test_with_no_website_there_is_no_client_uri_even_with_return_origins(
    organization,
):
    hosted_connect.set_return_origins(
        organization, [RETURN_ORIGIN, "https://b.customer.example"]
    )
    hosted_connect.set_app_profile(organization, {"terms_url": TERMS})

    metadata = connect.app_client_metadata(organization, ("mcp",))

    assert "client_uri" not in metadata
    assert "policy_uri" not in metadata
    assert metadata["tos_uri"] == TERMS


def test_with_no_profile_the_metadata_has_the_mark_and_no_uris(organization):
    metadata = connect.app_client_metadata(organization)
    assert metadata["logo_uri"] == connect.app_mark_url(organization)
    assert re.fullmatch(
        re.escape(API) + r"/connect/app-mark/[^/]+\.svg", metadata["logo_uri"]
    )
    for key in ("client_uri", "tos_uri", "policy_uri"):
        assert key not in metadata
    assert connect.app_logo_url(organization) is None


def test_no_metadata_uri_is_ever_on_localhost_or_our_own_host(organization):
    _register_return_origin(
        organization,
        origins=(
            RETURN_ORIGIN,
            {
                "kind": "app_profile",
                "website": "https://api.example.test",
                "terms_url": "https://localhost/terms",
                "privacy_url": "https://127.0.0.1/privacy",
            },
        ),
    )

    metadata = connect.app_client_metadata(organization)

    for key in ("client_uri", "tos_uri", "policy_uri"):
        assert key not in metadata
    own = {"api.example.test", "app.example.test", "localhost", "127.0.0.1"}
    for key, value in metadata.items():
        if key.endswith("_uri") and key != "logo_uri":
            assert urlsplit(value).hostname not in own


def test_the_published_document_carries_the_profile(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    url = connect.app_client_metadata_url(organization, ("mcp",))

    document = Client().get(urlsplit(url).path).json()

    assert document["client_id"] == url
    assert document["client_uri"] == WEBSITE
    assert document["tos_uri"] == TERMS
    assert document["policy_uri"] == PRIVACY
    assert document["logo_uri"] == connect.app_logo_url(organization)


def _digest(org):
    return connect._ClientSpec(
        connect.hosted_callback_url(), connect.app_client_metadata(org, ("mcp",)), org
    ).digest


@pytest.mark.parametrize(
    "change",
    [
        {"website": "https://acme-trips.example"},
        {"terms_url": TERMS + "-v2"},
        {"privacy_url": PRIVACY + "3"},
        {"logo_png": b64(png(rgb=(1, 2, 3)))},
        {"logo_png": None},
    ],
)
def test_any_profile_change_changes_the_metadata_digest(organization, change):
    hosted_connect.set_app_profile(organization, _full_profile())
    before = _digest(organization)

    hosted_connect.set_app_profile(organization, {**_full_profile(), **change})

    assert _digest(organization) != before


def test_the_same_profile_saved_again_keeps_the_digest_and_urls(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    before = (_digest(organization), connect.app_logo_url(organization))

    hosted_connect.set_app_profile(
        organization,
        {**_full_profile(), "logo_png": "data:image/png;base64," + b64(LOGO)},
    )
    hosted_connect.set_return_origins(organization, ["https://z.customer.example"])

    assert (_digest(organization), connect.app_logo_url(organization)) == before


# --- The logo route ---------------------------------------------------------------


def _logo_path(org):
    return urlsplit(connect.app_logo_url(org)).path


def test_the_logo_is_served_as_a_png_with_the_marks_caching(organization):
    hosted_connect.set_app_profile(organization, _full_profile())

    response = Client().get(_logo_path(organization))

    assert response.status_code == 200
    assert response.content == LOGO
    assert response["Content-Type"] == "image/png"
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert response["Cache-Control"] == "public, max-age=3600"
    assert "Set-Cookie" not in response


def test_a_new_logo_gets_a_new_url_and_the_old_one_answers_404(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    old = _logo_path(organization)

    other = png(rgb=(0x0F, 0x76, 0x6E))
    hosted_connect.set_app_profile(organization, {"logo_png": b64(other)})
    new = _logo_path(organization)

    assert new != old
    assert Client().get(old).status_code == 404
    assert Client().get(new).content == other


def test_a_removed_logo_answers_404(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    path = _logo_path(organization)
    hosted_connect.set_app_profile(organization, {"website": WEBSITE})
    assert Client().get(path).status_code == 404


@pytest.mark.parametrize("signed", ["nope", "abc:def", "e30:xyz", "x" * 2000])
def test_a_logo_url_we_did_not_sign_answers_404(organization, signed):
    hosted_connect.set_app_profile(organization, _full_profile())
    response = Client().get(f"/connect/app-logo/{signed}.png")
    assert response.status_code == 404
    assert response["X-Content-Type-Options"] == "nosniff"


def test_a_logo_url_naming_another_digest_answers_404(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    forged = connect._signed(
        {"o": str(organization.pk), "d": "0" * 16}, "agentcc.hosted-connect.app-mark"
    )
    assert Client().get(f"/connect/app-logo/{forged}.png").status_code == 404
    other_digest = connect._signed(
        {"o": str(organization.pk), "d": "0" * 16}, connect._APP_LOGO_SALT
    )
    assert Client().get(f"/connect/app-logo/{other_digest}.png").status_code == 404


def test_a_mark_url_is_not_a_logo_url(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    signed = (
        urlsplit(connect.app_mark_url(organization))
        .path.split("/")[-1]
        .removesuffix(".svg")
    )
    assert Client().get(f"/connect/app-logo/{signed}.png").status_code == 404


def test_a_logo_url_is_not_a_mark_or_document_url(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    signed = _logo_path(organization).split("/")[-1].removesuffix(".png")
    assert Client().get(f"/connect/app-mark/{signed}.svg").status_code == 404
    assert Client().get(f"/connect/clients/{signed}.json").status_code == 404


def test_another_orgs_logo_url_serves_only_its_logo(organization):
    other, _ = _owner_org()
    theirs = png(rgb=(0xBE, 0x18, 0x5D))
    hosted_connect.set_app_profile(organization, _full_profile())
    hosted_connect.set_app_profile(other, {"logo_png": b64(theirs)})

    assert Client().get(_logo_path(other)).content == theirs
    assert Client().get(_logo_path(organization)).content == LOGO


def test_a_logo_for_a_deleted_organization_answers_404(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    path = _logo_path(organization)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(connect, "_organization", lambda _org_id: None)
        assert Client().get(path).status_code == 404


def test_the_logo_route_answers_only_get(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    assert Client().post(_logo_path(organization)).status_code == 405


def test_the_logo_url_is_stable_and_short(organization):
    hosted_connect.set_app_profile(organization, _full_profile())
    url = connect.app_logo_url(organization)
    assert connect.app_logo_url(organization) == url
    assert len(url) < 300
